"""Inspect untrusted outputs once. Only the resulting bytes are downloadable."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import posixpath
import re
import stat
import xml.etree.ElementTree as ET
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

from PIL import Image

from gunther.actions_store import canonical_digest
from gunther.schemas import ToolDeliverableOut
from gunther.tools.staging import SNAPSHOT_BYTES, put, safe_name, tree_files, verified_bytes

# Bound the inspection working set, including expansion of compressed data.
MAX_TOTAL = 4 * SNAPSHOT_BYTES
MAX_OUTPUTS = 64
PREVIEW_BYTES = 1200  # A three-row tool observation, separate from the desktop file inspector.
FORMULA_NOTICE = "Formulas are saved; values recalculate when opened in Excel."
_TEXT = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".py": "text/x-python",
    ".json": "application/json",
}
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _image(data):
    with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
        if image.width * image.height * 4 > MAX_TOTAL or getattr(image, "n_frames", 1) != 1:
            raise ValueError("Expected one image within the decoded pixel limit")
        rgba = image.convert("RGBA").tobytes()
        output = io.BytesIO()
        Image.frombytes("RGBA", image.size, rgba).save(output, format="PNG")
        return output.getvalue(), {
            "width": image.width,
            "height": image.height,
            "raw_rgba_sha256": hashlib.sha256(rgba).hexdigest(),
        }


def _inert(value: str) -> str:
    stripped = value.lstrip()
    if value.startswith(("\t", "\r", "\n")):
        return "'" + value
    if stripped.startswith(("+", "-")):
        try:
            if math.isfinite(float(value)):
                return value
        except ValueError:
            pass
    if stripped.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _preview_text(value: str, limit: int) -> str:
    """Keep a clipped display field from turning part of a number into a proof."""
    if len(value) <= limit:
        return value
    # Drop a trailing numeric run, including grouping, signs and incomplete exponents.
    # The display and the verified preview always refer to the same inspected prefix.
    return re.sub(r"[+−-]?\d[\d, .]*(?:[Ee][+−-]?\d*)?\Z", "", value[:limit])


def _delimited(data, delimiter):
    rows = []
    digest = hashlib.sha256()
    export = io.StringIO(newline="")
    writer = csv.writer(export, delimiter=delimiter)
    count = columns = 0
    for row in csv.reader(
        io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True
    ):
        clean = [_inert(value) for value in row]
        writer.writerow(clean)
        if export.tell() > SNAPSHOT_BYTES:
            raise ValueError("Sanitized file exceeds byte limit")
        digest.update(canonical_digest(clean).encode())
        columns = max(columns, len(clean))
        if count < 25:
            rows.append([_preview_text(value, 256) for value in clean[:20]])
        count += 1
    return export.getvalue().encode(), {
        "rows": rows,
        "row_count": count,
        "column_count": columns,
        "canonical_sha256": digest.hexdigest(),
    }


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _xml(archive, key):
    data = archive.read(key)
    if b"\0" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("Unsafe workbook XML")
    # Refuse oversized XML object trees before constructing the full tree.
    if data.count(b"<") > 1_000_000:
        raise ValueError("Too many workbook elements")
    return ET.fromstring(data.decode("utf-8-sig"))


# Excel can prefix newer functions with a namespace such as _xlfn.
_EXTERNAL_CALL = re.compile(
    r"\b(?:IMAGE|WEBSERVICE|HYPERLINK|IMPORTDATA|FILTERXML|RTD|CALL|EXEC|REGISTER\.ID)\s*\(",
    re.IGNORECASE,
)


def _check_formula(formula):
    if "|" in formula or _EXTERNAL_CALL.search(formula) or re.search(r"\[[^]]+\][^!]*!", formula):
        raise ValueError("External or DDE formulas are not allowed")


def _audit_archive(archive):
    names = set()
    remaining = MAX_TOTAL
    for entry in archive.infolist():
        key = entry.filename
        normalized = key.casefold()
        remaining -= entry.file_size
        if (
            len(names) >= 2048
            or remaining < 0
            or entry.file_size > SNAPSHOT_BYTES
            or entry.file_size > max(1, entry.compress_size) * 200
            or PurePosixPath(key).is_absolute()
            or ".." in key.split("/")
            or "\\" in key
            or ":" in key
            or normalized in names
            or entry.flag_bits & 1
            or stat.S_ISLNK(entry.external_attr >> 16)
        ):
            raise ValueError("Unsafe workbook ZIP entry or expansion limit exceeded")
        names.add(normalized)
        if "vbaproject" in normalized or normalized.startswith(
            (
                "xl/externallinks/",
                "xl/macrosheets/",
                "xl/embeddings/",
                "xl/activex/",
                "xl/connections.",
                "xl/querytables/",
            )
        ):
            raise ValueError("Macros and external content are not allowed")
        if not normalized.endswith((".xml", ".rels")):
            continue
        root = _xml(archive, key)
        for element in root.iter():
            tag = _local(element.tag)
            if tag == "Relationship":
                target = element.get("Target", "")
                if (
                    element.get("TargetMode", "").casefold() == "external"
                    or ":" in target
                    or target.startswith(("//", "\\"))
                ):
                    raise ValueError("External relationships are not allowed")
            content_type = element.get("ContentType", "").casefold()
            if "macroenabled" in content_type or "vbaproject" in content_type:
                raise ValueError("Macro-enabled workbooks are not allowed")
            if tag in {"ddeLink", "oleLink", "externalReference", "oleObject"}:
                raise ValueError("External and DDE links are not allowed")
            if tag in {
                "f", "definedName", "formula", "formula1", "formula2",
                "calculatedColumnFormula", "totalsRowFormula",
            }:
                _check_formula(element.text or "")


def _text_nodes(node):
    return "".join(child.text or "" for child in node.iter() if _local(child.tag) == "t")


def _sheet(archive, key, shared):
    cells = {}
    rows = {}
    row_count = column_count = 0
    formulas = 0
    remaining = MAX_TOTAL
    for row_no, row in enumerate(_xml(archive, key).findall(".//{*}row"), 1):
        for col_no, cell in enumerate(row.findall("{*}c"), 1):
            ref = cell.get("r")
            r, c = int(row.get("r", row_no)), col_no
            if ref:
                match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", ref)
                if not match:
                    raise ValueError("Invalid cell reference")
                r, c = int(match[2]), 0
                for letter in match[1]:
                    c = c * 26 + ord(letter) - ord("A") + 1
            if not (1 <= r <= 1048576 and 1 <= c <= 16384) or (r, c) in cells:
                raise ValueError("Invalid or duplicate cell")
            value = cell.findtext("{*}v", "")
            typ = cell.get("t", "n")
            if typ == "s":
                if not value.isdigit():
                    raise ValueError("Invalid shared string")
                value, typ = shared[int(value)], "str"
            if typ == "inlineStr":
                value, typ = _text_nodes(cell), "str"
            f = cell.find("{*}f")
            formula = None
            if f is not None:
                formulas += 1
                formula = (f.text or "", f.attrib)
            # Repeated shared strings can expand far beyond the XML byte count.
            remaining -= len(value.encode())
            if remaining < 0:
                raise ValueError("Expanded cell contents exceed the inspection limit")
            cells[r, c] = (typ, value, formula)
            row_count = max(row_count, r)
            column_count = max(column_count, c)
            if r <= 25 and c <= 20:
                values = rows.setdefault(r, [])
                values.extend([""] * (c - len(values)))
                shown = ("=" + formula[0]) if formula else value
                values[c - 1] = _preview_text(shown, 256)
    digest = canonical_digest([(k, cells[k]) for k in sorted(cells)])
    preview = {
        "rows": [rows.get(i, []) for i in range(1, max(rows, default=0) + 1)],
        "row_count": row_count,
        "column_count": column_count,
    }
    return preview, formulas, digest


def _workbook(data):
    with ZipFile(io.BytesIO(data)) as archive:
        _audit_archive(archive)
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = [_text_nodes(x) for x in _xml(archive, "xl/sharedStrings.xml")]
        relations = {}
        rel_path = "xl/_rels/workbook.xml.rels"
        if rel_path in archive.namelist():
            for node in _xml(archive, rel_path):
                relations[node.get("Id")] = posixpath.normpath(
                    posixpath.join("xl", node.attrib["Target"])
                ).lstrip("/")
        names, previews, hashes = [], [], []
        formulas = 0
        workbook = _xml(archive, "xl/workbook.xml")
        # A formula can change value when only a named range or calculation
        # setting changes. Keep those dependencies in the comparison digest.
        dependencies = [
            (_local(node.tag), node.attrib, node.text)
            for node in workbook.iter()
            if _local(node.tag) in {"definedName", "calcPr", "workbookPr"}
        ]
        for n, sheet in enumerate(workbook.findall(".//{*}sheet"), 1):
            name = sheet.attrib["name"]
            relation = next((v for k, v in sheet.attrib.items() if _local(k) == "id"), None)
            key = relations[relation] if relations else f"xl/worksheets/sheet{n}.xml"
            if not key.startswith("xl/worksheets/") or name in names or n > 256:
                raise ValueError("Invalid or excessive worksheets")
            preview, count, digest = _sheet(archive, key, shared)
            names.append(name)
            if n <= 5:
                previews.append({"name": name, **preview})
            formulas += count
            hashes.append((name, digest))
        if not names:
            raise ValueError("The workbook contains no worksheets")
        return {
            "sheets": names,
            "worksheets": previews,
            "formula_count": formulas,
            "formula_notice": FORMULA_NOTICE if formulas else None,
            "canonical_sha256": canonical_digest([hashes, dependencies]),
        }


def _preview_grid(suffix: str, inspected: dict[str, Any]) -> dict[str, Any]:
    """Use the already inspected cells. The first spreadsheet row names its columns."""
    if suffix == ".xlsx":
        inspected = inspected["worksheets"][0]
    rows = inspected["rows"]
    return {
        "columns": rows[0] if rows else [],
        "sampleRows": rows[1:4],
        "rowCount": max(0, inspected["row_count"] - 1),
    }


def _preview_json(value: Any, limit: int = PREVIEW_BYTES) -> dict[str, Any]:
    records = value if isinstance(value, list) else [value]
    sample = records[:3]
    if all(isinstance(item, dict) for item in sample):
        keys = dict.fromkeys(islice((key for row in sample for key in row), limit))
        headers = list(keys)
        rows = [[row.get(key) for key in headers] for row in sample]
    elif all(isinstance(item, list) for item in sample):
        width = min(limit, max(map(len, sample), default=0))
        headers = [str(index) for index in range(width)]
        rows = sample
    else:
        headers = ["value"]
        rows = [[item] for item in sample]
    return {"columns": headers, "sampleRows": rows, "rowCount": len(records)}


def _bounded_preview(grid: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Keep valid JSON and aligned rows even when escaped Unicode exceeds the budget."""
    if max_bytes < 2:
        raise ValueError("The preview budget must fit a JSON object")
    rows = grid["sampleRows"]
    headers = grid["columns"]
    # Every column consumes at least a byte in the encoded header.
    width = min(len(headers), max_bytes)
    while width:
        result = {
            "columns": headers[:width],
            "sampleRows": [row[:width] for row in rows],
            "rowCount": grid["rowCount"],
        }
        if len(json.dumps(result, allow_nan=False)) <= max_bytes:
            return result
        if width == 1:
            # Keep the first three examples usable even for a single long text column.
            samples = [result["columns"], *result["sampleRows"]]
            for row in samples:
                if row and isinstance(row[0], str):
                    row[0] = _preview_text(row[0], max_bytes)
            while len(json.dumps(result, allow_nan=False)) > max_bytes:
                strings = [row for row in samples if row and isinstance(row[0], str) and row[0]]
                if not strings:
                    break
                longest = max(strings, key=lambda row: len(row[0]))
                longest[0] = _preview_text(longest[0], len(longest[0]) // 2)
            if len(json.dumps(result, allow_nan=False)) <= max_bytes:
                return result
        width //= 2
    result = {"columns": [], "sampleRows": [], "rowCount": grid["rowCount"]}
    return result if len(json.dumps(result)) <= max_bytes else {}


def artifact_preview(path: Path, max_bytes: int = PREVIEW_BYTES) -> dict[str, Any]:
    """Read a bounded sample of the inert file. Never execute formulas or deserialize binaries."""
    suffix = path.suffix.lower()
    if suffix not in {".csv", ".tsv", ".xlsx", ".json"}:
        raise ValueError("Tabular previews support CSV, TSV, XLSX and JSON files only")
    data = verified_bytes(path)
    if suffix == ".json":
        grid = _preview_json(json.loads(data.decode("utf-8-sig")), max_bytes)
    elif suffix == ".xlsx":
        grid = _preview_grid(suffix, _workbook(data))
    else:
        _, preview = _delimited(data, "," if suffix == ".csv" else "\t")
        grid = _preview_grid(suffix, preview)
    return _bounded_preview(grid, max_bytes)


def inspect_deliverable(path: Path, *, export_dir: Path, run_id: str) -> dict:
    name = safe_name(path.name)
    suffix = path.suffix.lower()
    data = verified_bytes(path)
    grid = None
    try:
        if suffix in {".png", ".jpg", ".jpeg", ".webp"}:
            data, preview = _image(data)
            name, media = safe_name(path.with_suffix(".png").name), "image/png"
        elif suffix == ".xlsx":
            preview, media = _workbook(data), _XLSX
        elif suffix in {".csv", ".tsv"}:
            data, preview = _delimited(data, "," if suffix == ".csv" else "\t")
            media = "text/csv" if suffix == ".csv" else "text/tab-separated-values"
        elif suffix in _TEXT:
            media = _TEXT[suffix]
            text = data.decode("utf-8-sig")
            preview = {"text": "\n".join(text[:32000].splitlines()[:80])}
            if suffix == ".json":
                value = json.loads(text)
                preview["canonical_sha256"] = canonical_digest(value)
                grid = _preview_json(value)
        else:
            raise ValueError("Unsupported or active output type. Use an inert text file instead.")
    except (
        BadZipFile,
        csv.Error,
        ET.ParseError,
        Image.DecompressionBombError,
        KeyError,
        IndexError,
        RecursionError,
        NotImplementedError,
    ) as exc:
        raise ValueError("Malformed or unsafe output file") from exc
    if len(data) > SNAPSHOT_BYTES:
        raise ValueError("Clean output exceeds byte limit")
    digest = put(export_dir / name, data)
    card = ToolDeliverableOut(
        run_id=run_id,
        name=name,
        media_type=media,
        size_bytes=len(data),
        sha256=digest,
        download_url=f"/api/tools/runs/{run_id}/files/{quote(name)}",
        preview=preview,
    ).model_dump(mode="json", by_alias=True)
    if suffix in {".csv", ".tsv", ".xlsx"}:
        grid = _preview_grid(suffix, preview)
    if grid is not None:
        card["artifactPreview"] = _bounded_preview(grid, PREVIEW_BYTES)
    return card


def inspect_outputs(work_root: Path, *, export_dir: Path, run_id: str) -> list[dict]:
    root = work_root / "outputs"
    files = sorted(tree_files(root))
    if len(files) > MAX_OUTPUTS or any(len(f.parts) != 1 for f in files):
        raise ValueError("Write at most 64 regular files directly under outputs/")
    cards = []
    remaining = MAX_TOTAL
    for file in files:
        card = inspect_deliverable(root / file, export_dir=export_dir, run_id=run_id)
        remaining -= card["sizeBytes"]
        if remaining < 0:
            raise ValueError("Combined outputs exceed byte limit")
        cards.append(card)
    return cards


def output_card(run, name):
    safe_name(name)
    for card in json.loads(run.output_manifest_json):
        if card["name"] == name and card["runId"] == run.id:
            return card
    raise ValueError("No such inspected output")


def read_output(run, runs_dir, name):
    card = output_card(run, name)
    return verified_bytes(runs_dir / safe_name(run.id) / "outputs" / name, expected=card["sha256"])


def compare_outputs(before, after):
    def values(run):
        stdout = json.loads(run.receipt_json).get("stdout_sha256")
        results = {"stdout": stdout or run.stdout_excerpt}
        for file in json.loads(run.output_manifest_json):
            preview = file["preview"] or {}
            if "raw_rgba_sha256" in preview:
                results[file["name"]] = [
                    preview["width"],
                    preview["height"],
                    preview["raw_rgba_sha256"],
                ]
            else:
                results[file["name"]] = preview.get("canonical_sha256") or file["sha256"]
        return results

    old, new = values(before), values(after)
    return [
        {"name": key, "before": old.get(key), "after": new.get(key)}
        for key in sorted(old.keys() | new.keys())
        if old.get(key) != new.get(key)
    ]
