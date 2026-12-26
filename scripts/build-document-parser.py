"""Run with: uv run --frozen --project tools/document-parser scripts/build-document-parser.py

Build on the target OS/architecture. Models are downloaded by the release builder;
the installed helper is offline. The manifest records all bytes and package versions.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from importlib.metadata import distributions
from pathlib import Path

MODEL_PROFILE = {
    "layout": "docling-project/docling-layout-heron",
    "layoutEngine": "transformers",
    "table": "accurate",
    "ocrEngine": "onnxruntime",
}


def trim_model_variants(models: Path) -> None:
    """Keep the model variants selected by the pinned offline pipeline.

    Docling's downloader fetches every layout engine and both table modes.
    Removing alternatives does not change the retained weights or precision.
    """
    required = (
        models / "docling-project--docling-layout-heron" / "model.safetensors",
        models
        / "docling-project--docling-models"
        / "model_artifacts"
        / "tableformer"
        / "accurate"
        / "tableformer_accurate.safetensors",
    )
    if not all(path.is_file() for path in required) or not any(
        (models / "RapidOcr").glob("*.onnx")
    ):
        raise ValueError(
            "The active layout, accurate table and ONNX OCR models are required"
        )
    for directory in (
        models / "docling-project--docling-layout-heron-onnx",
        models
        / "docling-project--docling-models"
        / "model_artifacts"
        / "tableformer"
        / "fast",
    ):
        if directory.exists():
            shutil.rmtree(directory)
    for path in (models / "RapidOcr").glob("*.pth"):
        path.unlink()
    # huggingface_hub writes download-resume metadata under .cache/, which is unused
    # offline and pushes Windows installer source paths past MAX_PATH (260 chars).
    for cache in sorted(
        (path for path in models.rglob(".cache") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        if cache.exists():
            shutil.rmtree(cache)


def trim_runtime_build_files(runtime: Path) -> None:
    """Drop C/C++ build headers and flatten deep dist-info license trees."""
    internal = runtime / "_internal"
    for directory in (
        internal / "torch" / "include",
        internal / "torch" / "share" / "cmake",
    ):
        if directory.exists():
            shutil.rmtree(directory)
    # Deeply nested wheel license trees (e.g. third_party/.../license.rst) push
    # Windows installer paths past MAX_PATH (260 chars). Preserve every license text
    # in one flat file per package.
    if internal.is_dir():
        for licenses_dir in sorted(internal.glob("*.dist-info/licenses")):
            if not licenses_dir.is_dir():
                continue
            files = sorted(path for path in licenses_dir.rglob("*") if path.is_file())
            if files:
                sections = [
                    f"=== {path.relative_to(licenses_dir).as_posix()} ===\n"
                    f"{path.read_bytes().decode('utf-8', errors='replace').rstrip()}\n"
                    for path in files
                ]
                (licenses_dir.parent / "THIRD_PARTY_LICENSES.txt").write_text(
                    "\n".join(sections), encoding="utf-8"
                )
            shutil.rmtree(licenses_dir)


def copy_runtime(source: Path, destination: Path) -> None:
    # PyInstaller uses relative links for native libraries. Dereferencing them
    # duplicates hundreds of MB and changes no functionality.
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination, symlinks=True)


def sha256_file(path: Path) -> str:
    with path.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


def parser_input_hashes(root: Path) -> dict[str, str | dict[str, str]]:
    spec = json.loads(
        (root / "tools/document-parser/manifest-inputs.json").read_text(encoding="utf-8")
    )
    return {
        "lockHash": sha256_file(root / spec["lockfile"]),
        "sourceHashes": {name: sha256_file(root / name) for name in spec["sources"]},
    }


def build() -> None:
    root = Path(__file__).resolve().parents[1]
    project = root / "tools" / "document-parser"
    directory = project / ".build"
    bundle = directory / "bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    models = bundle / "models"
    from docling.utils.model_downloader import download_models

    if "--offline" not in sys.argv:
        download_models(
            output_dir=models,
            with_layout=True,
            with_tableformer=True,
            with_rapidocr=True,
            rapidocr_models=["onnxruntime:ch"],
            with_easyocr=False,
            with_code_formula=False,
            with_picture_classifier=False,
        )
    elif not models.is_dir():
        raise SystemExit("Offline builds require previously fetched parser models.")
    trim_model_variants(models)
    if "--models-only" in sys.argv:
        print(f"Fetched offline parser models: {models}")
        return
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        "gunther-docling",
        "--paths",
        str(root / "apps" / "backend"),
        "--distpath",
        str(directory / "dist"),
        "--workpath",
        str(directory / "work"),
        "--specpath",
        str(directory),
        "--collect-all",
        "docling",
        "--copy-metadata",
        "docling-slim",
        "--collect-all",
        "docling_core",
        "--collect-all",
        "docling_ibm_models",
        "--collect-all",
        "docling_parse",
        "--collect-all",
        "pypdfium2",
        "--collect-all",
        "rapidocr",
        "--collect-all",
        "onnxruntime",
        "--collect-all",
        "torch",
        "--collect-all",
        "torchvision",
        "--collect-all",
        "rtree",
        "--collect-all",
        "PIL",
    ]
    identity = os.environ.get("APPLE_SIGNING_IDENTITY", "").strip()
    if sys.platform == "darwin" and identity:
        command += [
            "--codesign-identity",
            identity,
            "--osx-entitlements-file",
            str(root / "apps" / "desktop" / "src-tauri" / "HelperEntitlements.plist"),
        ]
    subprocess.run(
        [*command, str(project / "helper.py")],
        check=True,
        cwd=root,
        env={**os.environ, "PYINSTALLER_CONFIG_DIR": str(directory / "cache")},
    )
    runtime = bundle / "runtime"
    copy_runtime(directory / "dist" / "gunther-docling", runtime)
    trim_runtime_build_files(runtime)
    for scratch in (directory / "work", directory / "dist"):
        if scratch.exists():
            shutil.rmtree(scratch)
    files = {}
    for path in sorted(bundle.rglob("*")):
        if not path.is_file() or path.name == "manifest.json":
            continue
        files[path.relative_to(bundle).as_posix()] = sha256_file(path)
    manifest = {
        "schema": 1,
        "platform": sys.platform,
        "architecture": platform.machine(),
        "device": "cpu",
        "modelProfile": MODEL_PROFILE,
        "python": platform.python_version(),
        "files": files,
        **parser_input_hashes(root),
        "packages": {
            dist.metadata["Name"]: dist.version
            for dist in distributions()
            if dist.metadata.get("Name")
        },
    }
    (bundle / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2), encoding="utf-8"
    )
    print(f"Built CPU parser: {bundle}")


if __name__ == "__main__":
    build()
