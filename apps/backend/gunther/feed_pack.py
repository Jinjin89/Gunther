"""Portable Gunther Feeds Pack (v1 JSON) and OPML codec, projection, and secret filtering."""

from __future__ import annotations

import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from html import unescape
from typing import Any, Literal, get_args
from urllib.parse import unquote, unquote_plus, urlsplit

from gunther import feed_adapters
from gunther.schemas import FeedCategory, FeedDomain, FeedReaderPolicy

PACK_FORMAT = "gunther.feeds.pack"
PACK_SCHEMA_VERSION = 1
MAX_PACK_BYTES = 2 * 1024 * 1024
MAX_PACK_GROUPS = 100
MAX_PACK_SUBSCRIPTIONS = 200
MAX_OPML_SUBSCRIPTIONS = 200
MAX_OPML_DEPTH = 8
DEFAULT_PACK_REFRESH_MINUTES = 240
MAX_REFRESH_MINUTES = (1 << 53) - 1
MAX_GROUP_NAME_CHARS = 80
MAX_GROUP_FOCUS_CHARS = 500
MAX_TITLE_CHARS = 500
MAX_CATALOG_ID_CHARS = 120
MAX_JSON_DEPTH = 64
MAX_JSON_MEMBERS = 50_000

CONCRETE_ADAPTERS: frozenset[str] = frozenset(
    {
        "rss_atom",
        "page_links",
        "sitemap",
        "rsshub",
        "arxiv",
        "pubmed",
        "web_watch",
        "europe_pmc",
        "openalex",
        "sec_edgar",
        "google_news",
        "trending",
    }
)
VALID_CATEGORIES: frozenset[str] = frozenset(get_args(FeedCategory))
VALID_DOMAINS: frozenset[str] = frozenset(get_args(FeedDomain))
VALID_READER_POLICIES: frozenset[str] = frozenset(get_args(FeedReaderPolicy))

_ALIAS_PAIRS: tuple[tuple[str, str], ...] = (
    ("maxResults", "max_results"),
    ("openAccessOnly", "open_access_only"),
    ("sortBy", "sort_by"),
)
_URL_START_RE = re.compile(r"https?://", re.IGNORECASE)
_URL_STOP_RE = re.compile(r"[\s<>\"'。，；：、！？）】》」』]")
_TRAILING_PROSE_CHARS = ",.;:)]}\"'。，；：、！？）】》」』"
_XML_DISALLOWED_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]"
)


class PackTooLargeError(ValueError):
    """Raised when a pack or OPML payload exceeds size or structural limits."""


class PackFormatError(ValueError):
    """Raised when a pack or OPML envelope cannot be safely decoded."""


@dataclass(frozen=True, slots=True)
class PackGroupDraft:
    name: str
    focus: str | None = None


@dataclass(slots=True)
class PackEntryDraft:
    index: int
    adapter: str
    title: str
    config: dict[str, Any]
    group: str | None = None
    category: str | None = None
    domain: str | None = None
    catalog_id: str | None = None
    reader_policy: str = "manual"
    refresh_interval_minutes: int | None = None
    enabled: bool = True
    parse_error: str | None = None


@dataclass(slots=True)
class PackDraft:
    format: Literal["gunther.feeds.pack", "opml"]
    groups: list[PackGroupDraft] = field(default_factory=list)
    entries: list[PackEntryDraft] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PackExportResult:
    payload: dict[str, Any]
    omitted_count: int = 0
    redacted_count: int = 0


@dataclass(frozen=True, slots=True)
class OpmlExportResult:
    xml: str
    omitted_count: int = 0
    redacted_count: int = 0


def group_name_key(name: str) -> str:
    """Canonical group-matching key matching ``feeds._group_name_key``."""

    return unicodedata.normalize("NFKC", name.strip()).casefold()


def project_portable_config(adapter: str, raw_config: Mapping[str, Any]) -> dict[str, Any]:
    """Return the validated, portable adapter config with all runtime/internal keys stripped."""

    if adapter == "auto" or adapter not in CONCRETE_ADAPTERS:
        raise ValueError("Unsupported feed adapter.")
    if not isinstance(raw_config, Mapping):
        raise ValueError("Subscription config must be an object.")

    cleaned: dict[str, Any] = {}
    for key, value in raw_config.items():
        if not isinstance(key, str):
            raise ValueError("Config keys must be strings.")
        if key.startswith("_") or key == "bridgeOrigin":
            continue
        cleaned[key] = value

    for camel, snake in _ALIAS_PAIRS:
        if camel in cleaned and snake in cleaned and cleaned[camel] != cleaned[snake]:
            raise ValueError(f"Conflicting config fields '{camel}' and '{snake}'.")

    if adapter == "rsshub":
        route = cleaned.get("route")
        if not isinstance(route, str) or not route.strip():
            raise ValueError("RSSHub subscriptions must specify a relative 'route'.")
        cleaned = {"route": route}

    normalized = feed_adapters.ADAPTERS[adapter].normalize(cleaned)
    result = {
        key: value
        for key, value in normalized.items()
        if isinstance(key, str) and not key.startswith("_") and key != "bridgeOrigin"
    }
    if adapter == "rsshub":
        return {"route": result["route"]}
    return result


def _canonical_endpoint(raw_url: str) -> tuple[str, str, int, str] | None:
    """Return ``(scheme, host, effective_port, case_sensitive_decoded_path)`` or None."""

    text = raw_url.strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        return None
    host = parts.hostname.lower().rstrip(".")
    effective_port = port if port is not None else (80 if scheme == "http" else 443)
    path = unquote(parts.path).rstrip("/")
    return scheme, host, effective_port, path


def _string_variants(value: str) -> list[str]:
    variants = [value]
    current = value
    for _ in range(2):
        if "%" not in current and "+" not in current:
            break
        decoded_plus = unquote_plus(current)
        if decoded_plus not in variants:
            variants.append(decoded_plus)
        decoded = unquote(current)
        if decoded not in variants:
            variants.append(decoded)
        current = decoded
    if "&" in value:
        html_decoded = unescape(value)
        if html_decoded != value and html_decoded not in variants:
            variants.append(html_decoded)
            for _ in range(2):
                if "%" not in html_decoded and "+" not in html_decoded:
                    break
                decoded = unquote_plus(html_decoded)
                if decoded not in variants:
                    variants.append(decoded)
                html_decoded = unquote(html_decoded)
    return variants


def _endpoint_matches(
    candidate: tuple[str, str, int, str], blocked: tuple[str, str, int, str]
) -> bool:
    c_scheme, c_host, c_port, c_path = candidate
    b_scheme, b_host, b_port, b_path = blocked
    if c_scheme != b_scheme or c_host != b_host or c_port != b_port:
        return False
    if not b_path:
        return True
    return c_path == b_path or c_path.startswith(f"{b_path}/")


def _strip_trailing_prose(candidate: str) -> str:
    """Strip trailing prose punctuation while preserving balanced IPv6 authority brackets."""

    while candidate and candidate[-1] in _TRAILING_PROSE_CHARS:
        if candidate[-1] == "]":
            scheme_sep = candidate.find("://")
            authority = candidate[scheme_sep + 3 :] if scheme_sep != -1 else candidate
            slash = authority.find("/")
            if (
                "[" in authority
                and authority.count("[") >= authority.count("]")
                and (slash == -1 or authority.rfind("]") < slash)
            ):
                break
        candidate = candidate[:-1]
    return candidate


def _iter_url_candidates(text: str) -> Iterable[str]:
    """Yield every ``https?://`` candidate in ``text``, including nested query URLs."""

    for match in _URL_START_RE.finditer(text):
        start = match.start()
        stop = _URL_STOP_RE.search(text, start)
        raw = text[start : stop.start()] if stop is not None else text[start:]
        if not raw:
            continue
        yield raw
        trimmed = _strip_trailing_prose(raw)
        if trimmed != raw:
            yield trimmed
        if "&" in raw:
            before_amp = _strip_trailing_prose(raw.split("&", 1)[0])
            if before_amp and before_amp not in (raw, trimmed):
                yield before_amp


def _text_reflects_bridge(text: str, blocked_urls: Sequence[str]) -> bool:
    parsed_blocked: list[tuple[str, str, int, str]] = []
    raw_fallback: list[str] = []
    for raw in blocked_urls:
        canonical = _canonical_endpoint(raw)
        if canonical is not None:
            parsed_blocked.append(canonical)
        elif raw.strip():
            raw_fallback.append(raw.strip().rstrip("/").casefold())

    for variant in _string_variants(text):
        if parsed_blocked:
            for candidate_raw in _iter_url_candidates(variant):
                candidate = _canonical_endpoint(candidate_raw)
                if candidate is not None and any(
                    _endpoint_matches(candidate, blocked) for blocked in parsed_blocked
                ):
                    return True
        if raw_fallback:
            lower = variant.casefold()
            if any(needle in lower for needle in raw_fallback):
                return True
    return False


def _merge_bridge_urls(
    blocked_bridge_urls: Sequence[str], blocked_bridge_url: str
) -> tuple[str, ...]:
    merged: list[str] = []
    seen: set[str] = set()
    for raw in (*blocked_bridge_urls, blocked_bridge_url):
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                merged.append(cleaned)
    return tuple(merged)


def contains_blocked_secret(
    value: Any,
    *,
    blocked_keys: Sequence[str] = (),
    blocked_bridge_urls: Sequence[str] = (),
    blocked_bridge_url: str = "",
) -> bool:
    """Return True if ``value`` contains any blocked secret key or bridge URL/descendant."""

    keys = tuple(k for k in blocked_keys if isinstance(k, str) and k)
    bridges = _merge_bridge_urls(blocked_bridge_urls, blocked_bridge_url)
    if not keys and not bridges:
        return False

    def walk(item: Any) -> bool:
        if isinstance(item, Mapping):
            return any(walk(part) for part in item.values())
        if isinstance(item, (list, tuple)):
            return any(walk(part) for part in item)
        if not isinstance(item, str) or not item:
            return False
        if any(feed_adapters._reflects_key(item, key) for key in keys):
            return True
        return bool(bridges) and _text_reflects_bridge(item, bridges)

    return walk(value)


def _sanitize_xml_text(value: str) -> tuple[str, bool]:
    cleaned = _XML_DISALLOWED_RE.sub("\ufffd", value)
    return cleaned, cleaned != value


def _config_from_row(sub: Any) -> dict[str, Any]:
    raw = getattr(sub, "config", None)
    if isinstance(raw, Mapping):
        return dict(raw)
    raw_json = getattr(sub, "config_json", None)
    if isinstance(raw_json, str):
        parsed = json.loads(raw_json)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("Subscription config is missing.")


def _group_metadata(
    groups: Iterable | None,
) -> tuple[
    dict[str, tuple[str, str | None, str, str | None]],
    dict[str, tuple[str, str | None, str, str | None]],
]:
    by_id: dict[str, tuple[str, str | None, str, str | None]] = {}
    by_key: dict[str, tuple[str, str | None, str, str | None]] = {}
    if groups is None:
        return by_id, by_key
    for group in groups:
        gid = getattr(group, "id", None)
        raw_name = getattr(group, "name", None)
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        full_name = raw_name.strip()
        name = full_name[:MAX_GROUP_NAME_CHARS]
        raw_focus = getattr(group, "focus", None)
        full_focus = (
            raw_focus.strip() if isinstance(raw_focus, str) and raw_focus.strip() else None
        )
        focus = full_focus[:MAX_GROUP_FOCUS_CHARS] if full_focus else None
        info = (name, focus, full_name, full_focus)
        if isinstance(gid, str) and gid:
            by_id[gid] = info
        by_key.setdefault(group_name_key(name), info)
    return by_id, by_key


def _group_name_for_sub(
    sub: Any, by_id: dict[str, tuple[str, str | None, str, str | None]]
) -> tuple[str | None, str | None]:
    raw_name = getattr(sub, "group_name", None)
    if isinstance(raw_name, str) and raw_name.strip():
        full_name = raw_name.strip()
        return full_name[:MAX_GROUP_NAME_CHARS], full_name
    gid = getattr(sub, "group_id", None)
    if isinstance(gid, str) and gid in by_id:
        return by_id[gid][0], by_id[gid][2]
    return None, None


def _is_strict_int(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_REFRESH_MINUTES


def _check_json_limits(root: Any, *, error_cls: type[ValueError] = PackFormatError) -> None:
    stack: list[tuple[Any, int]] = [(root, 1)]
    members = 0
    while stack:
        node, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise error_cls(f"Pack JSON exceeds maximum nesting depth ({MAX_JSON_DEPTH}).")
        if isinstance(node, dict):
            members += len(node)
            if members > MAX_JSON_MEMBERS:
                raise error_cls("Pack JSON has too many members.")
            for val in node.values():
                if isinstance(val, (dict, list)):
                    stack.append((val, depth + 1))
        elif isinstance(node, list):
            members += len(node)
            if members > MAX_JSON_MEMBERS:
                raise error_cls("Pack JSON has too many members.")
            for val in node:
                if isinstance(val, (dict, list)):
                    stack.append((val, depth + 1))


def build_pack_export(
    subscriptions: Iterable,
    groups: Iterable | None = None,
    *,
    blocked_keys: Sequence[str] = (),
    blocked_bridge_urls: Sequence[str] = (),
    blocked_bridge_url: str = "",
    warnings: list[str] | None = None,
) -> PackExportResult:
    """Serialize an allowlisted, secret-free Gunther Feeds Pack v1 with omission counts."""

    bridges = _merge_bridge_urls(blocked_bridge_urls, blocked_bridge_url)
    by_id, by_key = _group_metadata(groups)
    exported_subs: list[dict[str, Any]] = []
    exported_groups: dict[str, dict[str, Any]] = {}
    notes = warnings if warnings is not None else []
    omitted_count = 0
    redacted_count = 0

    for idx, sub in enumerate(subscriptions):
        adapter = getattr(sub, "adapter", None)
        if not isinstance(adapter, str) or adapter not in CONCRETE_ADAPTERS:
            omitted_count += 1
            notes.append(f"Omitted source #{idx + 1}: unsupported adapter.")
            continue
        raw_refresh = getattr(sub, "refresh_interval_minutes", DEFAULT_PACK_REFRESH_MINUTES)
        if not _is_strict_int(raw_refresh):
            omitted_count += 1
            notes.append(f"Omitted source #{idx + 1}: refresh interval is not portable.")
            continue
        try:
            config = project_portable_config(adapter, _config_from_row(sub))
        except (ValueError, TypeError):
            omitted_count += 1
            notes.append(f"Omitted source #{idx + 1}: configuration is not portable.")
            continue

        raw_title = getattr(sub, "title", None)
        full_title = raw_title.strip() if isinstance(raw_title, str) else ""
        title = full_title[:MAX_TITLE_CHARS]
        group_name, full_group_name = _group_name_for_sub(sub, by_id)
        category = getattr(sub, "category", None)
        if category not in VALID_CATEGORIES:
            category = None
        domain = getattr(sub, "domain", None)
        if domain not in VALID_DOMAINS:
            domain = None
        raw_catalog = getattr(sub, "catalog_id", None)
        full_catalog = (
            raw_catalog.strip()
            if isinstance(raw_catalog, str) and raw_catalog.strip()
            else None
        )
        catalog_id = full_catalog[:MAX_CATALOG_ID_CHARS] if full_catalog else None
        reader_policy = getattr(sub, "reader_policy", "manual")
        if reader_policy not in VALID_READER_POLICIES:
            reader_policy = "manual"
        enabled = bool(getattr(sub, "enabled", True))

        if contains_blocked_secret(
            {"title": full_title, "config": config, "catalogId": full_catalog},
            blocked_keys=blocked_keys,
            blocked_bridge_urls=bridges,
        ) or contains_blocked_secret(
            {"title": title, "config": config, "catalogId": catalog_id},
            blocked_keys=blocked_keys,
            blocked_bridge_urls=bridges,
        ):
            omitted_count += 1
            notes.append(f"Omitted source #{idx + 1}: references local secret or bridge address.")
            continue

        safe_group: str | None = None
        if group_name:
            if contains_blocked_secret(
                full_group_name or group_name,
                blocked_keys=blocked_keys,
                blocked_bridge_urls=bridges,
            ) or contains_blocked_secret(
                group_name, blocked_keys=blocked_keys, blocked_bridge_urls=bridges
            ):
                redacted_count += 1
                notes.append(f"Cleared group name on source #{idx + 1}: references local secret.")
            else:
                gkey = group_name_key(group_name)
                info = by_key.get(gkey)
                safe_group = info[0] if info is not None else group_name
                if gkey not in exported_groups:
                    focus = info[1] if info is not None else None
                    full_focus = info[3] if info is not None else None
                    if (full_focus or focus) and (
                        contains_blocked_secret(
                            full_focus or focus,
                            blocked_keys=blocked_keys,
                            blocked_bridge_urls=bridges,
                        )
                        or (
                            focus
                            and contains_blocked_secret(
                                focus,
                                blocked_keys=blocked_keys,
                                blocked_bridge_urls=bridges,
                            )
                        )
                    ):
                        focus = None
                        redacted_count += 1
                        notes.append(
                            f"Cleared focus on group '{safe_group}': references local secret."
                        )
                    exported_groups[gkey] = {"name": safe_group, "focus": focus}

        exported_subs.append(
            {
                "adapter": adapter,
                "title": title,
                "group": safe_group,
                "category": category,
                "domain": domain,
                "catalogId": catalog_id,
                "readerPolicy": reader_policy,
                "refreshIntervalMinutes": raw_refresh,
                "enabled": enabled,
                "config": config,
            }
        )

    # Preserve declared group order when groups were provided.
    ordered_groups: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for gkey in by_key:
        if gkey in exported_groups:
            ordered_groups.append(exported_groups[gkey])
            seen_keys.add(gkey)
    for gkey, entry in exported_groups.items():
        if gkey not in seen_keys:
            ordered_groups.append(entry)

    if len(ordered_groups) > MAX_PACK_GROUPS:
        raise PackTooLargeError(
            f"This export has {len(ordered_groups)} groups (limit {MAX_PACK_GROUPS}). "
            "Export one group at a time instead."
        )
    if len(exported_subs) > MAX_PACK_SUBSCRIPTIONS:
        raise PackTooLargeError(
            f"This export has {len(exported_subs)} subscriptions "
            f"(limit {MAX_PACK_SUBSCRIPTIONS}). Export one group at a time instead."
        )

    payload: dict[str, Any] = {
        "format": PACK_FORMAT,
        "schemaVersion": PACK_SCHEMA_VERSION,
        "groups": ordered_groups,
        "subscriptions": exported_subs,
    }
    _check_json_limits(payload, error_cls=PackTooLargeError)
    encoded_size = len(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    if encoded_size > MAX_PACK_BYTES:
        raise PackTooLargeError("This export exceeds 2 MiB. Export one group at a time instead.")
    return PackExportResult(
        payload=payload, omitted_count=omitted_count, redacted_count=redacted_count
    )


def build_pack_payload(
    subscriptions: Iterable,
    groups: Iterable | None = None,
    *,
    blocked_keys: Sequence[str] = (),
    blocked_bridge_urls: Sequence[str] = (),
    blocked_bridge_url: str = "",
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Return just the portable Gunther Feeds Pack v1 dictionary."""

    return build_pack_export(
        subscriptions,
        groups,
        blocked_keys=blocked_keys,
        blocked_bridge_urls=blocked_bridge_urls,
        blocked_bridge_url=blocked_bridge_url,
        warnings=warnings,
    ).payload


def parse_opml(xml: str) -> list[dict[str, str]]:
    """Parse an OPML document into flat ``{title, url, group_name?}`` entries."""

    data = xml.encode("utf-8")
    if len(data) > MAX_PACK_BYTES:
        raise PackTooLargeError("OPML files must be at most 2 MiB.")
    root = feed_adapters._xml(data)
    if root.tag != "opml" or (body := root.find("body")) is None:
        raise ValueError("Expected an OPML document with a body.")
    subscriptions: list[dict[str, str]] = []

    def walk(parent: ET.Element, group_name: str | None, depth: int) -> None:
        if depth > MAX_OPML_DEPTH:
            raise ValueError(f"OPML folders must be nested at most {MAX_OPML_DEPTH} levels deep.")
        for node in parent:
            if node.tag != "outline":
                continue
            label = feed_adapters._squash(node.get("title") or node.get("text"), 160)
            xml_url = node.get("xmlUrl")
            if xml_url is None and len(node):
                next_group = label[:MAX_GROUP_NAME_CHARS].strip() if label else group_name
                walk(node, next_group or None, depth + 1)
                continue
            if xml_url is None:
                continue
            if len(subscriptions) >= MAX_OPML_SUBSCRIPTIONS:
                raise ValueError(
                    f"Import at most {MAX_OPML_SUBSCRIPTIONS} subscriptions at a time."
                )
            entry: dict[str, str] = {"title": label, "url": xml_url}
            if group_name:
                entry["group_name"] = group_name
            subscriptions.append(entry)

    walk(body, None, 0)
    return subscriptions


def build_opml_export(
    subscriptions: Iterable,
    groups: Iterable | None = None,
    *,
    blocked_keys: Sequence[str] = (),
    blocked_bridge_urls: Sequence[str] = (),
    blocked_bridge_url: str = "",
) -> OpmlExportResult:
    """Export portable RSS/Atom feed endpoints as OPML 2.0 with limits and sanitization."""

    bridges = _merge_bridge_urls(blocked_bridge_urls, blocked_bridge_url)
    root = ET.Element("opml", version="2.0")
    ET.SubElement(ET.SubElement(root, "head"), "title").text = "Gunther feeds"
    body = ET.SubElement(root, "body")
    by_id, _by_key = _group_metadata(groups)
    grouped: dict[str, list[tuple[str, str]]] = {info[0]: [] for info in by_id.values()}
    ungrouped: list[tuple[str, str]] = []
    omitted_count = 0
    redacted_count = 0
    emitted_feeds = 0

    for sub in subscriptions:
        if getattr(sub, "adapter", None) != "rss_atom":
            continue
        try:
            config = _config_from_row(sub)
        except (ValueError, TypeError):
            omitted_count += 1
            continue
        url = config.get("url")
        if not isinstance(url, str) or not url.strip():
            omitted_count += 1
            continue
        title = getattr(sub, "title", "")
        if not isinstance(title, str):
            title = ""
        if contains_blocked_secret(
            {"title": title, "url": url},
            blocked_keys=blocked_keys,
            blocked_bridge_urls=bridges,
        ):
            omitted_count += 1
            continue
        name, full_name = _group_name_for_sub(sub, by_id)
        if name and (
            contains_blocked_secret(
                full_name or name, blocked_keys=blocked_keys, blocked_bridge_urls=bridges
            )
            or contains_blocked_secret(name, blocked_keys=blocked_keys, blocked_bridge_urls=bridges)
        ):
            redacted_count += 1
            name = None
        safe_title, title_changed = _sanitize_xml_text(title)
        safe_url, url_changed = _sanitize_xml_text(url)
        if title_changed:
            redacted_count += 1
        if url_changed:
            redacted_count += 1
        if name:
            safe_name, name_changed = _sanitize_xml_text(name)
            if name_changed:
                redacted_count += 1
            grouped.setdefault(safe_name, []).append((safe_title, safe_url))
        else:
            ungrouped.append((safe_title, safe_url))
        emitted_feeds += 1

    non_empty_folders = [(name, members) for name, members in grouped.items() if members]
    if len(non_empty_folders) > MAX_PACK_GROUPS:
        raise PackTooLargeError(
            f"This OPML export has {len(non_empty_folders)} folders (limit {MAX_PACK_GROUPS}). "
            "Export one group at a time instead."
        )
    if emitted_feeds > MAX_OPML_SUBSCRIPTIONS:
        raise PackTooLargeError(
            f"This OPML export has {emitted_feeds} subscriptions "
            f"(limit {MAX_OPML_SUBSCRIPTIONS}). Export one group at a time instead."
        )

    for name, members in non_empty_folders:
        folder = ET.SubElement(body, "outline", text=name, title=name)
        for title, url in members:
            ET.SubElement(folder, "outline", text=title, title=title, type="rss", xmlUrl=url)
    for title, url in ungrouped:
        ET.SubElement(body, "outline", text=title, title=title, type="rss", xmlUrl=url)

    xml = ET.tostring(root, encoding="unicode", xml_declaration=True)
    if len(xml.encode("utf-8")) > MAX_PACK_BYTES:
        raise PackTooLargeError(
            "This OPML export exceeds 2 MiB. Export one group at a time instead."
        )
    return OpmlExportResult(xml=xml, omitted_count=omitted_count, redacted_count=redacted_count)


def export_opml(
    subscriptions: Iterable,
    groups: Iterable | None = None,
    *,
    blocked_keys: Sequence[str] = (),
    blocked_bridge_urls: Sequence[str] = (),
    blocked_bridge_url: str = "",
) -> str:
    """Export portable RSS/Atom feed endpoints as OPML 2.0, blocking known secrets."""

    return build_opml_export(
        subscriptions,
        groups,
        blocked_keys=blocked_keys,
        blocked_bridge_urls=blocked_bridge_urls,
        blocked_bridge_url=blocked_bridge_url,
    ).xml


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise PackFormatError("Pack JSON contains duplicate object keys.")
        obj[key] = value
    return obj


def _reject_nonfinite(token: str) -> Any:
    raise PackFormatError(f"Pack JSON contains non-finite number '{token}'.")


def _strict_json_loads(raw: str) -> Any:
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonfinite,
        )
    except PackFormatError:
        raise
    except (ValueError, RecursionError) as exc:
        raise PackFormatError("The file is not valid Gunther Feeds Pack JSON.") from exc
    _check_json_limits(parsed, error_cls=PackFormatError)
    return parsed


def _parse_pack_groups(raw_groups: Any) -> list[PackGroupDraft]:
    if raw_groups is None:
        return []
    if not isinstance(raw_groups, list):
        raise PackFormatError("Pack 'groups' must be a list.")
    if len(raw_groups) > MAX_PACK_GROUPS:
        raise PackFormatError(f"Pack defines at most {MAX_PACK_GROUPS} groups.")

    merged: dict[str, PackGroupDraft] = {}
    for item in raw_groups:
        if not isinstance(item, dict):
            raise PackFormatError("Each pack group entry must be an object.")
        raw_name = item.get("name")
        if not isinstance(raw_name, str):
            raise PackFormatError("Group 'name' must be a string.")
        name = raw_name.strip()
        if not (1 <= len(name) <= MAX_GROUP_NAME_CHARS):
            raise PackFormatError(f"Group names must be 1–{MAX_GROUP_NAME_CHARS} characters.")
        raw_focus = item.get("focus")
        if raw_focus is None:
            focus = None
        elif isinstance(raw_focus, str):
            stripped = raw_focus.strip()
            if len(stripped) > MAX_GROUP_FOCUS_CHARS:
                raise PackFormatError(
                    f"Group focus must be at most {MAX_GROUP_FOCUS_CHARS} characters."
                )
            focus = stripped or None
        else:
            raise PackFormatError("Group 'focus' must be a string or null.")

        key = group_name_key(name)
        existing = merged.get(key)
        if existing is not None:
            if existing.focus and focus and existing.focus != focus:
                raise PackFormatError(f"Conflicting focus declarations for group '{name}'.")
            if not existing.focus and focus:
                merged[key] = PackGroupDraft(name=existing.name, focus=focus)
        else:
            merged[key] = PackGroupDraft(name=name, focus=focus)
    return list(merged.values())


def _safe_title(raw: Any) -> tuple[str, str | None]:
    if raw is None:
        return "", None
    if not isinstance(raw, str):
        return "", "Title must be a string."
    title = raw.strip()
    if len(title) > MAX_TITLE_CHARS:
        return title[:MAX_TITLE_CHARS], f"Title must be at most {MAX_TITLE_CHARS} characters."
    return title, None


def _parse_pack_entry(index: int, raw: Any) -> PackEntryDraft:
    if not isinstance(raw, dict):
        return PackEntryDraft(
            index=index, adapter="", title="", config={}, parse_error="Entry must be an object."
        )

    raw_adapter = raw.get("adapter")
    adapter = raw_adapter.strip() if isinstance(raw_adapter, str) else ""
    title, title_err = _safe_title(raw.get("title"))

    raw_group = raw.get("group")
    group: str | None = None
    group_err: str | None = None
    if raw_group is not None:
        if not isinstance(raw_group, str):
            group_err = "Group must be a string or null."
        else:
            stripped_group = raw_group.strip()
            if len(stripped_group) > MAX_GROUP_NAME_CHARS:
                group_err = f"Group name must be at most {MAX_GROUP_NAME_CHARS} characters."
            else:
                group = stripped_group or None

    if title_err:
        return PackEntryDraft(
            index=index, adapter=adapter, title=title, config={}, group=group, parse_error=title_err
        )
    if group_err:
        return PackEntryDraft(
            index=index, adapter=adapter, title=title, config={}, parse_error=group_err
        )
    if adapter == "auto" or adapter not in CONCRETE_ADAPTERS:
        return PackEntryDraft(
            index=index,
            adapter=adapter,
            title=title,
            config={},
            group=group,
            parse_error="Unsupported or missing feed adapter.",
        )

    raw_config = raw.get("config")
    if not isinstance(raw_config, Mapping):
        return PackEntryDraft(
            index=index,
            adapter=adapter,
            title=title,
            config={},
            group=group,
            parse_error="Config must be an object.",
        )
    try:
        config = project_portable_config(adapter, raw_config)
    except (ValueError, TypeError) as exc:
        return PackEntryDraft(
            index=index,
            adapter=adapter,
            title=title,
            config={},
            group=group,
            parse_error=str(exc) or "Invalid adapter configuration.",
        )

    raw_category = raw.get("category")
    category: str | None = None
    if raw_category is not None:
        if not isinstance(raw_category, str) or raw_category not in VALID_CATEGORIES:
            return PackEntryDraft(
                index=index,
                adapter=adapter,
                title=title,
                config=config,
                group=group,
                parse_error="Invalid category.",
            )
        category = raw_category

    raw_domain = raw.get("domain")
    domain: str | None = None
    if raw_domain is not None:
        if not isinstance(raw_domain, str) or raw_domain not in VALID_DOMAINS:
            return PackEntryDraft(
                index=index,
                adapter=adapter,
                title=title,
                config=config,
                group=group,
                parse_error="Invalid domain.",
            )
        domain = raw_domain

    raw_catalog = raw.get("catalogId")
    catalog_id: str | None = None
    if raw_catalog is not None:
        if not isinstance(raw_catalog, str):
            return PackEntryDraft(
                index=index,
                adapter=adapter,
                title=title,
                config=config,
                group=group,
                parse_error="catalogId must be a string or null.",
            )
        stripped_cat = raw_catalog.strip()
        if len(stripped_cat) > MAX_CATALOG_ID_CHARS:
            return PackEntryDraft(
                index=index,
                adapter=adapter,
                title=title,
                config=config,
                group=group,
                parse_error=f"catalogId must be at most {MAX_CATALOG_ID_CHARS} characters.",
            )
        catalog_id = stripped_cat or None

    raw_policy = raw.get("readerPolicy")
    if raw_policy is None:
        reader_policy = "manual"
    elif isinstance(raw_policy, str) and raw_policy in VALID_READER_POLICIES:
        reader_policy = raw_policy
    else:
        return PackEntryDraft(
            index=index,
            adapter=adapter,
            title=title,
            config=config,
            group=group,
            parse_error="Invalid readerPolicy.",
        )

    if "refreshIntervalMinutes" not in raw:
        refresh_minutes = DEFAULT_PACK_REFRESH_MINUTES
    elif _is_strict_int(raw["refreshIntervalMinutes"]):
        refresh_minutes = raw["refreshIntervalMinutes"]
    else:
        return PackEntryDraft(
            index=index,
            adapter=adapter,
            title=title,
            config=config,
            group=group,
            parse_error="refreshIntervalMinutes must be a non-negative integer.",
        )

    if "enabled" not in raw:
        enabled = True
    elif type(raw["enabled"]) is bool:
        enabled = raw["enabled"]
    else:
        return PackEntryDraft(
            index=index,
            adapter=adapter,
            title=title,
            config=config,
            group=group,
            parse_error="enabled must be a boolean.",
        )

    return PackEntryDraft(
        index=index,
        adapter=adapter,
        title=title,
        config=config,
        group=group,
        category=category,
        domain=domain,
        catalog_id=catalog_id,
        reader_policy=reader_policy,
        refresh_interval_minutes=refresh_minutes,
        enabled=enabled,
    )


def draft_from_opml_outlines(
    outlines: list[dict[str, str]],
    *,
    default_refresh_minutes: int = 0,
) -> PackDraft:
    """Convert parsed OPML outlines into a neutral ``PackDraft``."""

    if len(outlines) > MAX_PACK_SUBSCRIPTIONS:
        raise PackFormatError(f"Import at most {MAX_PACK_SUBSCRIPTIONS} subscriptions at a time.")
    groups: dict[str, PackGroupDraft] = {}
    entries: list[PackEntryDraft] = []
    for index, outline in enumerate(outlines):
        raw_title = outline.get("title") or ""
        title = raw_title.strip()[:MAX_TITLE_CHARS]
        raw_group = outline.get("group_name")
        group: str | None = None
        if isinstance(raw_group, str) and raw_group.strip():
            group = raw_group.strip()[:MAX_GROUP_NAME_CHARS]
            gkey = group_name_key(group)
            if gkey not in groups:
                if len(groups) >= MAX_PACK_GROUPS:
                    raise PackFormatError(f"Import defines at most {MAX_PACK_GROUPS} groups.")
                groups[gkey] = PackGroupDraft(name=group, focus=None)
        raw_url = outline.get("url") or ""
        try:
            config = project_portable_config("rss_atom", {"url": raw_url})
            parse_error = None
        except (ValueError, TypeError) as exc:
            config = {}
            parse_error = str(exc) or "Invalid feed URL."
        entries.append(
            PackEntryDraft(
                index=index,
                adapter="rss_atom",
                title=title,
                config=config,
                group=group,
                reader_policy="manual",
                refresh_interval_minutes=default_refresh_minutes,
                enabled=True,
                parse_error=parse_error,
            )
        )
    return PackDraft(format="opml", groups=list(groups.values()), entries=entries)


def decode_import_content(
    content: str,
    *,
    force_format: Literal["gunther.feeds.pack", "opml"] | None = None,
    default_refresh_minutes: int | None = None,
) -> PackDraft:
    """Decode either a Gunther Feeds Pack JSON string or OPML XML into a ``PackDraft``."""

    if not isinstance(content, str):
        raise PackFormatError("Import content must be text.")
    try:
        byte_len = len(content.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise PackFormatError("The file is not valid UTF-8 text.") from exc
    if byte_len > MAX_PACK_BYTES:
        raise PackTooLargeError("Import files must be at most 2 MiB.")

    trimmed = content.removeprefix("\ufeff").lstrip()
    if not trimmed:
        raise PackFormatError("The import file is empty.")

    is_json = force_format == "gunther.feeds.pack" or (
        force_format is None and trimmed.startswith("{")
    )
    if not is_json:
        try:
            outlines = parse_opml(trimmed)
        except PackTooLargeError:
            raise
        except ValueError as exc:
            raise PackFormatError(str(exc)) from exc
        opml_default = 0 if default_refresh_minutes is None else default_refresh_minutes
        return draft_from_opml_outlines(outlines, default_refresh_minutes=opml_default)

    root = _strict_json_loads(trimmed)
    if not isinstance(root, dict):
        raise PackFormatError("Pack JSON root must be an object.")
    if root.get("format") != PACK_FORMAT:
        raise PackFormatError(f"Expected pack format '{PACK_FORMAT}'.")
    version = root.get("schemaVersion")
    if type(version) is not int or version != PACK_SCHEMA_VERSION:
        raise PackFormatError(f"Unsupported pack schemaVersion; expected {PACK_SCHEMA_VERSION}.")

    groups = _parse_pack_groups(root.get("groups"))
    raw_subs = root.get("subscriptions")
    if not isinstance(raw_subs, list):
        raise PackFormatError("Pack 'subscriptions' must be a list.")
    if len(raw_subs) > MAX_PACK_SUBSCRIPTIONS:
        raise PackFormatError(f"Import at most {MAX_PACK_SUBSCRIPTIONS} subscriptions at a time.")

    entries = [_parse_pack_entry(idx, raw) for idx, raw in enumerate(raw_subs)]
    all_group_keys = {group_name_key(group.name) for group in groups}
    for entry in entries:
        if entry.group:
            all_group_keys.add(group_name_key(entry.group))
    if len(all_group_keys) > MAX_PACK_GROUPS:
        raise PackFormatError(f"Pack defines at most {MAX_PACK_GROUPS} groups.")

    return PackDraft(format="gunther.feeds.pack", groups=groups, entries=entries)
