"""Bounded feed discovery and reading. Only fetch media on explicit request."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from functools import partial
from hashlib import sha256
from html import escape, unescape
from html.parser import HTMLParser
from io import BytesIO
from ipaddress import ip_address
from itertools import chain, islice
from threading import BoundedSemaphore, Event, Lock, RLock
from typing import Protocol
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote,
    unquote,
    unquote_plus,
    urlencode,
    urljoin,
    urlsplit,
)
from uuid import uuid4
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as safe_xml
from defusedxml.common import DefusedXmlException

from gunther.asset_service import _decode_text
from gunther.library_lookup import PUBMED_HOST, normalize_feed_identifiers
from gunther.online_search import OnlineSearchProvider
from gunther.schemas import WebSearchOut, WebSearchSourceOut
from gunther.service_settings import _LOCAL_BRIDGE_NETWORKS, normalize_feed_bridge_url
from gunther.web_capture import (
    MAX_WEB_URL_LENGTH,
    REDIRECT_STATUSES,
    TOTAL_TIMEOUT_SECONDS,
    PinnedHttpFetcher,
    PublicWebUrlPolicy,
    ResolvedWebTarget,
    SystemWebResolver,
    WebCaptureConflictError,
    WebCaptureError,
    WebCaptureFetchError,
    WebCaptureTimeoutError,
    WebCaptureTooLargeError,
    WebCaptureValidationError,
    WebFetcher,
    WebFetchResponse,
    _feed_fetches,
    _public_address,
    feed_validators,
    fetch_feed_url,
    normalize_web_url,
    public_feed_urls,
)

ACCEPT = (
    "application/feed+json, application/atom+xml, application/rss+xml, "
    "application/xml, text/xml;q=0.9, text/html;q=0.5"
)
FEED_TYPES = {"application/feed+json", "application/atom+xml", "application/rss+xml"}
ATOM = "{http://www.w3.org/2005/Atom}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
ARXIV = "{http://arxiv.org/schemas/atom}"
DC = "{http://purl.org/dc/elements/1.1/}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
MEDIA = "{http://search.yahoo.com/mrss/}"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
MAX_ENTRIES = 500
MAX_SUMMARY = 4000
MAX_TITLE = 500
MAX_CONTENT = 32_000
MAX_BLOCKS = 120
MAX_TOTAL_LINKS = 40
MAX_IMAGES = MAX_LINKS = 8
# Keep enclosure and discovery menus as small as the inline link set.
MAX_MEDIA = MAX_CANDIDATES = 8
MAX_DOCUMENT = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_RSSHUB_ROUTE = 300
# Bound parser allocations independently of the transport's byte limit.
MAX_DEPTH = 64
MAX_MEMBERS = 50_000
# Expanded namespace names can occupy far more space than the wire document.
MAX_NAMESPACE_BYTES = 2048
MAX_XML_NAME_BYTES = 256 * 1024
MAX_OPML_SUBSCRIPTIONS = 200
# One poll per host at a time, at the most restrictive preset's 3-second cadence.
HOST_INTERVAL = 3.0
_network_slots = BoundedSemaphore(2)
_hosts_lock = Lock()


@dataclass(frozen=True, slots=True)
class FeedEntry:
    guid: str
    url: str
    title: str
    summary: str = ""
    authors: tuple[str, ...] = ()
    identifiers: tuple[str, ...] = ()
    venue: str | None = None
    pdf_url: str | None = None
    published_at: datetime | None = None
    published_text: str | None = None
    extra: dict = field(default_factory=dict)
    blocks: tuple[dict, ...] = ()
    images: tuple[dict, ...] = ()
    media: tuple[dict, ...] = ()
    reading_minutes: int | None = None


@dataclass(frozen=True, slots=True)
class FetchResult:
    title: str = ""
    entries: tuple[FeedEntry, ...] = ()
    site_url: str | None = None
    final_url: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    skipped_count: int = 0
    discovered_feeds: tuple[dict[str, str], ...] = ()
    not_modified: bool = False
    adapter: str = ""
    resolved_config: dict | None = None
    suggested_category: str = "articles"
    discovery_method: str | None = None
    warning: str | None = None
    incomplete: bool = False


@dataclass(frozen=True, slots=True)
class FeedBridgeConfig:
    url: str
    access_key: str | None = field(default=None, repr=False)
    radar_enabled: bool = False


class FeedRateLimitError(ValueError):
    def __init__(self, message: str, retry_after_seconds: float) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


@dataclass
class _Host:
    lock: Lock = field(default_factory=Lock)
    users: int = 0
    next_start: float = 0
    retry_at: float = 0
    preview: object | None = None

    def expired(self, now: float) -> bool:
        return self.users == 0 and self.next_start <= now and self.retry_at <= now


_hosts: dict[str, _Host] = {}
_next_host_sweep = 0.0


def _prune_hosts(now: float) -> None:
    """Under _hosts_lock, sweep idle hosts at most once per polling interval."""
    global _next_host_sweep
    if _hosts and now < _next_host_sweep:
        return
    for name in [name for name, slot in _hosts.items() if slot.expired(now)]:
        del _hosts[name]
    _next_host_sweep = now + HOST_INTERVAL


def _retry_seconds(value) -> float:
    if not value:
        return 0
    try:
        return max(0, float(int(value)))
    except (ValueError, TypeError, OverflowError):
        try:
            return max(0, parsedate_to_datetime(str(value)).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            return 0


def _publisher_delay(exc: WebCaptureFetchError) -> float:
    if exc.status in {429, 503} or exc.retry_after:
        # Match the service's one-minute minimum when no usable header was supplied.
        return _retry_seconds(exc.retry_after) or 60.0
    return 0.0


@contextmanager
def _network_slot(timeout: float) -> Iterator[None]:
    if not _network_slots.acquire(timeout=timeout):
        raise WebCaptureTimeoutError("Timed out waiting for a feed request slot.")
    try:
        yield
    finally:
        _network_slots.release()


@contextmanager
def _host_slot(host: str, deadline: float, *, preview: object | None = None) -> Iterator[None]:
    with _hosts_lock:
        _prune_hosts(time.monotonic())
        slot = _hosts.get(host)
        if slot is None:
            slot = _hosts[host] = _Host()
        # Count waiters before releasing the registry lock so they share the same lock.
        slot.users += 1
    acquired = False
    try:
        acquired = slot.lock.acquire(timeout=max(0, deadline - time.monotonic()))
        if not acquired:
            raise WebCaptureTimeoutError("Timed out waiting for the publisher.")
        now = time.monotonic()
        if slot.retry_at > now:
            raise WebCaptureFetchError(
                "The publisher asked us to wait. Try refreshing later.",
                retry_after=str(int(slot.retry_at - now) + 1),
            )
        # Consecutive probes to this host in one bounded preview share the
        # shorter interval. Switching previews or polling restores the full gap.
        start = slot.next_start
        if preview is not None and preview is slot.preview:
            start -= max(0, HOST_INTERVAL - 0.4)
        if start >= deadline:
            raise WebCaptureTimeoutError("Timed out waiting for the publisher.")
        if start > now:
            time.sleep(start - now)
        with _network_slot(max(0, deadline - time.monotonic())):
            slot.next_start = time.monotonic() + HOST_INTERVAL
            slot.preview = preview
            try:
                yield
            except WebCaptureFetchError as exc:
                delay = _publisher_delay(exc)
                if delay:
                    slot.retry_at = time.monotonic() + min(delay, 86_400)
                raise
    finally:
        if acquired:
            slot.lock.release()
        with _hosts_lock:
            slot.users -= 1
            if slot.expired(time.monotonic()):
                del _hosts[host]


def _raise_rate_limit(exc: WebCaptureFetchError) -> None:
    if delay := _publisher_delay(exc):
        raise FeedRateLimitError(
            "The publisher asked us to wait. Try refreshing later.", delay,
        ) from None


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.netloc


class _SameOrigin(PublicWebUrlPolicy):
    """Constrain every hop of a same-origin probe before DNS and connection."""

    def __init__(self, policy: PublicWebUrlPolicy, url: str):
        self.policy = policy
        self.origin = _origin(url)

    def resolve(self, raw_url: str) -> ResolvedWebTarget:
        if _origin(normalize_web_url(raw_url).url) != self.origin:
            raise WebCaptureValidationError("The feed probe left the original website.")
        return self.policy.resolve(raw_url)


@dataclass(frozen=True, slots=True)
class FeedHttp:
    policy: PublicWebUrlPolicy
    fetcher: WebFetcher
    search: OnlineSearchProvider | None = None
    ncbi_api_key: str | None = None
    final_url: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    bridge: FeedBridgeConfig | None = None
    # Standalone clients without a workspace get an isolated cache scope, kept on replace().
    workspace_key: str = field(default_factory=lambda: uuid4().hex, repr=False, compare=False)
    _preview: object | None = field(default=None, repr=False, compare=False)

    def get(
        self, url: str, accept: str = ACCEPT, *, deadline: float | None = None,
        same_origin: bool = False, max_bytes: int = 2 * MAX_DOCUMENT,
        max_wire_bytes: int = MAX_DOCUMENT,
    ) -> tuple[WebFetchResponse | None, str]:
        conditional = url == self.final_url
        policy = _SameOrigin(self.policy, url) if same_origin else self.policy
        try:
            response, chain = fetch_feed_url(
                url, policy, self.fetcher, accept=accept, deadline=deadline,
                etag=self.etag if conditional else None,
                last_modified=self.last_modified if conditional else None,
                request_slot=partial(_host_slot, preview=self._preview),
                max_response_bytes=max_bytes, max_wire_bytes=max_wire_bytes,
            )
        except WebCaptureFetchError as exc:
            _raise_rate_limit(exc)
            raise
        return response, chain[-1]


class FeedAdapter(Protocol):
    def normalize(self, config: dict) -> dict: ...

    def fetch(self, config: dict, http: FeedHttp, *, discover: bool = False) -> FetchResult: ...


def _url(value, base: str = "") -> str | None:
    """Validate link syntax and literal IPs without resolving every article in a poll."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    # Resolving a fragment alone would copy the entire base, including a private query.
    if not value or value.startswith("#") or "\\" in value:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        target = normalize_web_url(urljoin(base, value))
        try:
            address = ip_address(target.host)
        except ValueError:
            return target.url
        _public_address(str(address))
        return target.url
    except (ValueError, WebCaptureValidationError):
        return None


def _squash(value, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", "").split())[:limit]
    return text.encode("utf-8", "replace").decode()


class _Text(HTMLParser):
    """An inert tokenizer. Never copy attributes, hidden subtrees or media."""

    hidden = {
        "script", "style", "iframe", "svg", "form", "template", "noscript", "head",
        "nav", "header", "footer", "aside", "object", "title",
    }
    blocks = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "section", "tr"}

    def __init__(self):
        super().__init__()
        self.skip = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        # An embed is a void element, even when it has no closing slash.
        if tag == "embed":
            return
        if tag in self.hidden:
            self.skip.append(tag)
        elif not self.skip and tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.skip and self.skip[-1] == tag:
            self.skip.pop()
        elif not self.skip and tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _plain(value, limit: int = MAX_SUMMARY) -> str:
    if not isinstance(value, str):
        return ""
    parser = _Text()
    # Keep a bounded markup allowance even for a single multi-megabyte field.
    try:
        parser.feed(value[:limit * 8])
        parser.close()
    except (AssertionError, ValueError):
        return ""
    lines = (_squash(line, limit) for line in "".join(parser.parts).splitlines())
    return "\n".join(filter(None, lines))[:limit]


# Count consecutive East Asian script characters separately from space-delimited words.
_CJK = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
    r"\U00020000-\U0002fa1f\U00030000-\U000323af]"
)


def _reading_minutes(text: str) -> int | None:
    if len(text) < 80:
        return None
    rest, cjk = _CJK.subn(" ", text)
    words = len(re.findall(r"\w+", rest))
    return max(1, round((words + cjk / 2) / 220))


def _image(images: list[dict], attrs: dict, base_url: str) -> dict | None:
    for dimension in ("width", "height"):
        size = str(attrs.get(dimension) or "").strip().lower().removesuffix("px").strip()
        if re.fullmatch(r"0*[01](?:\.0+)?", size):
            return None
    url = _url(attrs.get("src"), base_url)
    if url and not any(image["url"] == url for image in images):
        return {"kind": "image", "url": url, "alt": _squash(attrs.get("alt"), MAX_TITLE)}
    return None


def _encoded_size(value) -> int:
    """Use the same compact UTF-8 representation as persisted feed data."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


class _ReadingScope(_Text):
    """Locate the largest visible article or main without copying each candidate's HTML."""

    # Reuse the plain text tokenizer's hidden subtrees, without collecting line breaks.
    blocks = frozenset()

    def __init__(self, html: str):
        super().__init__()
        self.html = html
        self.line = 1
        self.line_start = 0
        self.visible = 0
        self.depth = {"article": 0, "main": 0}
        self.starts: dict[str, tuple[int, int]] = {}
        self.best: dict[str, tuple[int, int, int]] = {}

    def _offset(self) -> int:
        # Parser positions advance monotonically. Keep just the current line offset.
        line, column = self.getpos()
        while self.line < line:
            self.line_start = self.html.index("\n", self.line_start) + 1
            self.line += 1
        return self.line_start + column

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if not self.skip and tag in self.depth:
            # The outermost subtree includes all nested text of the same kind.
            if not self.depth[tag]:
                self.starts[tag] = self._offset() + len(self.get_starttag_text()), self.visible
            self.depth[tag] += 1

    def handle_data(self, data):
        if self.starts and not self.skip:
            self.visible += len("".join(data.split()))

    def _finish(self, tag: str, end: int):
        start, before = self.starts.pop(tag)
        score = self.visible - before
        if score and (tag not in self.best or score > self.best[tag][0]):
            self.best[tag] = score, start, end

    def handle_endtag(self, tag):
        if not self.skip and self.depth.get(tag):
            self.depth[tag] -= 1
            if not self.depth[tag]:
                self._finish(tag, self._offset())
        super().handle_endtag(tag)

    def selected(self) -> str:
        for tag in tuple(self.starts):
            self._finish(tag, len(self.html))
        match = self.best.get("article") or self.best.get("main")
        if not match:
            return self.html
        _, start, end = match
        return self.html[start:end]


class _Blocks(HTMLParser):
    """Produce typed text and opt-in URLs only. Never retain a tag or an attribute map."""

    headings = {"h1": 2, "h2": 2, "h3": 3, "h4": 4}
    boundaries = _Text.blocks | {"article", "main", "figure", "figcaption", "hr"}
    containers = {"blockquote": "quote", "code": "code", "pre": "code", "ol": "list", "ul": "list"}

    def __init__(self, base: str, limit: int):
        super().__init__()
        self.base = base
        # The caller may request a shorter reading. Also bound the complete stored
        # [blocks, images] payload, including JSON escaping and expanded links.
        self.remaining = limit
        self.storage = MAX_CONTENT - len(b"[[],[]]")
        self.truncated = False
        self.link_count = 0
        self.blocks: list[dict] = []
        self.images: list[dict] = []
        self.text: list[str] = []
        self.skip: list[str] = []
        self.container = ""
        self.parts: list[str] = []
        self.links: list[dict] = []
        self.anchor: tuple[str, int] | None = None
        self.items: list[str] = []
        self.in_item = False

    def _end_link(self):
        if self.anchor:
            url, start = self.anchor
            text = _squash("".join(self.parts[start:]), MAX_TITLE + 1)
            if text and (
                len(text) > MAX_TITLE or len(self.links) >= MAX_LINKS
                or self.link_count + len(self.links) >= MAX_TOTAL_LINKS
            ):
                self.truncated = True
            elif text:
                self.links.append({"text": text, "url": url})
            self.anchor = None

    def _end_item(self):
        self._end_link()
        if self.in_item:
            item = " ".join("".join(self.parts).split())
            if item and len(self.items) >= 30:
                self.truncated = True
            elif item:
                self.items.append(item)
        self.parts.clear()
        self.in_item = False

    def _reserve(self, size: int) -> bool:
        if size > self.remaining or size > self.storage:
            self.truncated = True
            return False
        self.remaining -= size
        self.storage -= size
        return True

    def add_image(self, attrs: dict):
        image = _image(self.images, attrs, self.base)
        if image and len(self.images) >= MAX_IMAGES:
            self.truncated = True
        elif image and self._reserve(_encoded_size(image) + int(bool(self.images))):
            self.images.append(image)

    def reading(self) -> tuple[tuple[dict, ...], tuple[dict, ...], str, int | None, bool]:
        text = "\n".join(self.text)
        return tuple(self.blocks), tuple(self.images), text, _reading_minutes(text), self.truncated

    def _add_block(self, kind: str, value: str):
        if len(self.blocks) >= MAX_BLOCKS:
            self.truncated = True
            return

        def make_block(text):
            if kind == "list":
                return {"kind": kind, "items": text.splitlines()}
            if kind == "heading":
                return {"kind": kind, "text": text, "level": self.headings[self.container]}
            return {"kind": kind, "text": text}

        # A block separator is one newline in the reading and one comma in JSON.
        separator = int(bool(self.blocks))
        available = max(0, self.remaining - separator)
        raw = value.encode()
        if len(raw) > available:
            self.truncated = True
            value = raw[:available].decode(errors="ignore").rstrip()
        block = make_block(value)
        size = _encoded_size(block) + separator
        if size > self.storage:
            # Only the final oversized block needs a search. Cut at a Unicode
            # character boundary while accounting for list syntax and escaping.
            self.truncated = True
            low, high = 0, len(value)
            while low < high:
                middle = (low + high + 1) // 2
                if _encoded_size(make_block(value[:middle])) + separator <= self.storage:
                    low = middle
                else:
                    high = middle - 1
            value = value[:low].rstrip()
            block = make_block(value)
            size = _encoded_size(block) + separator
        if not value:
            self.remaining = 0
            return
        self.remaining -= len(value.encode()) + separator
        self.storage -= size
        for link in self.links:
            # Keep visible text even if there is no room for the expanded URL.
            overhead = 1 if "links" in block else len(b',"links":[]')
            if link["text"] in value and self._reserve(_encoded_size(link) + overhead):
                block.setdefault("links", []).append(link)
                self.link_count += 1
        self.blocks.append(block)
        self.text.append(value)

    def _flush(self):
        self._end_link()
        tag = self.container
        kind = "heading" if tag in self.headings else self.containers.get(tag, "paragraph")
        if kind == "list":
            self._end_item()
            value = "\n".join(self.items)
        elif kind == "code":
            value = "".join(self.parts).strip("\n")
        else:
            value = " ".join("".join(self.parts).split())
        if value := value.rstrip():
            self._add_block(kind, value)
        self.parts.clear()
        self.items.clear()
        self.links.clear()
        self.container = ""

    def handle_starttag(self, tag, attrs):
        if tag == "embed":
            return
        if tag in _Text.hidden:
            self.skip.append(tag)
            return
        if self.skip:
            return
        if tag == "img":
            self.add_image(dict(attrs))
            return
        if self.container in {"pre", "code"}:
            if tag == "br":
                self.parts.append("\n")
            return
        if tag == "a" and (not self.container or self.container == "blockquote" or self.in_item):
            self._end_link()
            if url := _url(dict(attrs).get("href"), self.base):
                self.anchor = (url, len(self.parts))
        elif self.container in {"ul", "ol"}:
            if tag == "li":
                self._end_item()
                self.in_item = True
            elif tag in self.boundaries:
                self.parts.append(" ")
        elif self.container == "blockquote":
            if tag in self.boundaries:
                self.parts.append(" ")
        elif tag in self.headings or tag in self.containers:
            self._flush()
            self.container = tag
        elif tag in self.boundaries:
            self._flush()

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
        elif tag == "a":
            self._end_link()
        elif tag == "li" and self.container in {"ul", "ol"}:
            self._end_item()
        elif tag == self.container or (not self.container and tag in self.boundaries):
            self._flush()

    def handle_data(self, data):
        if self.skip:
            return
        if not self.remaining or len(self.blocks) == MAX_BLOCKS:
            if data.strip():
                self.truncated = True
        else:
            self.parts.append(data.replace("\x00", "").encode("utf-8", "replace").decode())


def extract_structured_blocks(
    html: str, base_url: str, *, max_chars: int = MAX_CONTENT,
) -> tuple[tuple[dict, ...], tuple[dict, ...], str, int | None]:
    """Return blocks, opt-in images, their plain reading text and estimated minutes."""
    return extract_structured_blocks_ex(html, base_url, max_chars=max_chars)[:4]


def extract_structured_blocks_ex(
    html: str, base_url: str, *, max_chars: int = MAX_CONTENT,
) -> tuple[tuple[dict, ...], tuple[dict, ...], str, int | None, bool]:
    """Include whether markup, prose or metadata was omitted by a parser limit."""
    return _parse_blocks(html, base_url, max_chars).reading()


def _parse_blocks(html: str, base_url: str, max_chars: int = MAX_CONTENT) -> _Blocks:
    limit = max(0, min(MAX_CONTENT, max_chars))
    parser = _Blocks(base_url, limit)
    # Find the reading within the public fetch limit before applying its markup
    # allowance. Ordinary feed fragments skip this extra tokenization pass.
    scan_limit = 2 * MAX_DOCUMENT
    parser.truncated = len(html) > scan_limit
    html = html[:scan_limit]
    if re.search(r"<(?:article|main)[\s/>]", html, re.IGNORECASE):
        scope = _ReadingScope(html)
        try:
            scope.feed(html)
            scope.close()
        except (ValueError, AssertionError):
            parser.truncated = True
        html = scope.selected()
    parser.truncated |= len(html) > limit * 8
    try:
        parser.feed(html[:limit * 8])
        parser.close()
    except (ValueError, AssertionError):
        # Preserve earlier readable blocks even if a later declaration is malformed.
        parser.truncated = True
    parser._flush()
    return parser


def _date(value: str) -> datetime | None:
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        try:
            result = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    try:
        return result.astimezone(UTC).replace(tzinfo=None) if result.tzinfo else result
    except (OverflowError, ValueError):
        return None


def _duration(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    parts = str(value).strip().split(":")
    if not 1 <= len(parts) <= 3 or not re.fullmatch(r"\d{1,10}(?:\.\d+)?", parts[-1]):
        return None
    if any(not re.fullmatch(r"\d{1,10}", part) for part in parts[:-1]):
        return None
    units = [int(part.partition(".")[0]) for part in parts]
    if any(unit >= 60 for unit in units[1:]):
        return None
    return sum(unit * 60**i for i, unit in enumerate(reversed(units)))


def _metadata_text(value, limit: int, access_key: str | None) -> str:
    """Check the complete field, including text joined across markup, before clipping."""
    if access_key:
        value = _bridge_text(value, access_key)
    return _squash(_plain(value, limit), limit)


def _attachments(attachments, reading: _Blocks, access_key: str | None):
    media: dict[str, dict] = {}
    for item in attachments:
        if not isinstance(item, dict) or not (url := _url(item.get("url"), reading.base)):
            continue
        mime = _squash(item.get("mime_type"), 128).partition(";")[0].lower().strip()
        if not re.fullmatch(r"[a-z]+/[\w.+-]+", mime):
            mime = mimetypes.guess_type(urlsplit(url).path)[0] or ""
        kind = mime.partition("/")[0] or item.get("medium")
        title = _metadata_text(item.get("title"), MAX_TITLE, access_key)
        if kind == "image":
            reading.add_image({**item, "src": url, "alt": title})
        elif kind in ("audio", "video") and len(media) < MAX_MEDIA and url not in media:
            media[url] = {
                "kind": kind, "url": url, "mime_type": mime or None,
                "duration_seconds": _duration(item.get("duration_in_seconds")),
                "title": title or None,
            }
    return tuple(media.values())


def _xml_attachments(item, base):
    duration = _text(item, ITUNES + "duration")
    image_tags = {MEDIA + "thumbnail", ITUNES + "image"}
    attachment_tags = {"enclosure", MEDIA + "content", *image_tags}
    for node in item.iter():
        enclosure = node.tag == ATOM + "link" and node.get("rel") == "enclosure"
        if not enclosure and node.tag not in attachment_tags:
            continue
        yield {
            "url": _url(node.get("href") or node.get("url"), _base(base, node)),
            "mime_type": node.get("type"),
            "medium": "image" if node.tag in image_tags else node.get("medium"),
            "duration_in_seconds": node.get("duration") or duration,
            "title": node.get("title") or _text(node, MEDIA + "title"),
            "width": node.get("width"), "height": node.get("height"),
        }


def _entry(
    url, *, title, guid="", summary="", authors=(), date="", identifiers=(),
    venue=None, pdf_url=None, categories=(), content="", base="", attachments=(), access_key=None,
) -> FeedEntry | None:
    if not url:
        return None
    raw_date = _squash(date, 160)
    names = tuple(filter(None, (_metadata_text(a, 240, access_key) for a in authors)))
    tags = list(dict.fromkeys(filter(None, (_squash(c, 160) for c in categories))))
    keys = normalize_feed_identifiers(
        [url, pdf_url] if pdf_url else [url],
        [v.strip() for v in identifiers if isinstance(v, str) and 0 < len(v) <= 4096],
    )
    local_id = guid.strip() if isinstance(guid, str) else ""
    body = content if isinstance(content, str) and content else escape(summary)
    reading = _parse_blocks(body, base or url)
    media = _attachments(attachments, reading, access_key)
    blocks, images, text, minutes, truncated = reading.reading()
    extra = {"categories": tags} if tags else {}
    if truncated:
        extra["truncated"] = True
    return FeedEntry(
        guid=local_id or url,
        url=url, pdf_url=pdf_url, title=_squash(_plain(title, MAX_TITLE), MAX_TITLE) or url,
        summary=(summary or text)[:MAX_SUMMARY], authors=names,
        identifiers=tuple(key for key in keys if not key.startswith("url:")),
        venue=_metadata_text(venue, MAX_TITLE, access_key) or None,
        published_at=_date(raw_date) if raw_date else None, published_text=raw_date or None,
        extra=extra,
        blocks=blocks, images=images, media=media, reading_minutes=minutes,
    )


_XML_PREAMBLE = rb"(?:\xef\xbb\xbf)?\s*(?:<\?xml[ \t\r\n][^?]*\?>\s*)?"
_EXTERNAL_ID = rb'''(?:"[^"<>\[\]]*"|'[^'<>\[\]]*')'''
_XML_NAME_ERROR = "The XML document exceeds name limits."


def _check_namespace(prefix, uri):
    if uri and len(uri.encode()) > MAX_NAMESPACE_BYTES:
        raise ValueError(_XML_NAME_ERROR)


def _xml(body: bytes | str, *, allow_external_doctype_root: str | None = None) -> ET.Element:
    if isinstance(body, str):
        body = body.encode()
    if allow_external_doctype_root and b"<!DOCTYPE" in body:
        # EFetch declares an external DTD. Discard only a complete declaration in
        # the prolog, with no internal subset. No parser ever sees the system ID.
        declaration = re.match(
            _XML_PREAMBLE + rb"(<!DOCTYPE\s+" + re.escape(allow_external_doctype_root.encode())
            + rb"\s+(?:PUBLIC\s+" + _EXTERNAL_ID + rb"\s+|SYSTEM\s+)" + _EXTERNAL_ID + rb"\s*>)",
            body,
        )
        if not declaration or b"<!ENTITY" in body:
            raise ValueError("The XML document contains unsafe declarations.")
        body = body[:declaration.start(1)] + body[declaration.end():]

    depth = elements = attributes = name_bytes = 0
    try:
        parser = safe_xml.XMLParser(
            target=ET.TreeBuilder(), forbid_dtd=True, forbid_entities=True, forbid_external=True,
        )
        parser.parser.StartNamespaceDeclHandler = _check_namespace
        events = safe_xml.iterparse(BytesIO(body), events=("start", "end"), parser=parser)
        # iterparse installs the event callback. Check Expat's ordered name/value
        # pairs before that callback interns expanded names or queues a tree node.
        start = parser.parser.StartElementHandler

        def checked_start(tag, attrs):
            nonlocal name_bytes
            for name in chain((tag,), islice(attrs, 0, None, 2)):
                # Expat gives us URI}local. ElementTree adds the opening brace.
                name_bytes += len(name.encode()) + int("}" in name)
                if name_bytes > MAX_XML_NAME_BYTES:
                    raise ValueError(_XML_NAME_ERROR)
            start(tag, attrs)

        parser.parser.StartElementHandler = checked_start
        for event, node in events:
            if event == "end":
                depth -= 1
                continue
            depth += 1
            elements += 1
            attributes += len(node.attrib)
            if depth > MAX_DEPTH or elements > MAX_MEMBERS or attributes > MAX_MEMBERS:
                raise ValueError("The XML document is too large or deeply nested.")
    except (DefusedXmlException, ET.ParseError, LookupError) as exc:
        raise ValueError("The XML document is malformed or contains unsafe declarations.") from exc
    return events.root


def _check_json_depth(body: bytes, limit: int = MAX_DEPTH) -> None:
    depth = members = 0
    in_string = False
    escaped = False
    for byte in body:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 92:  # '\\'
                escaped = True
            elif byte == 34:  # '"'
                in_string = False
        elif byte == 34:
            in_string = True
        elif byte in (91, 123):  # '[' or '{'
            depth += 1
            if depth > limit:
                raise ValueError("The JSON document is too deeply nested.")
            # Each container reserves its first member. Every subsequent member
            # requires a comma outside a string, including scalar array values.
            members += 1
        elif byte == 44:
            members += 1
        elif byte in (93, 125):  # ']' or '}'
            depth = max(0, depth - 1)
        if members > MAX_MEMBERS:
            raise ValueError("The JSON document has too many members.")


def _json(body: bytes, *, allow_array: bool = False) -> dict | list:
    _check_json_depth(body)
    try:
        value = json.loads(body.decode("utf-8-sig"))
    except (RecursionError, ValueError) as exc:
        raise ValueError("The publisher returned malformed JSON.") from exc
    if not isinstance(value, dict) and not (allow_array and isinstance(value, list)):
        raise ValueError("Expected a JSON object.")
    return value


def _text(node: ET.Element, path: str) -> str:
    found = node.find(path)
    if found is None:
        return ""
    return "".join(found.itertext()).strip()


def _content(node: ET.Element, path: str, *, access_key=None) -> str:
    found = node.find(path)
    if found is None:
        return ""
    if not len(found):
        return _plain(found.text)
    # Preserve block separation and suppress active elements in inline XHTML too.
    def visible(part):
        tag = part.tag.rpartition("}")[2].casefold()
        if part is not found and tag in _Text.hidden:
            return
        if tag in _Text.blocks:
            yield "\n"
        yield part.text or ""
        for child in part:
            yield from visible(child)
            yield child.tail or ""
        if tag in _Text.blocks:
            yield "\n"

    # A credential may span several inline XML nodes. Check the complete visible
    # field before _plain applies the summary limit.
    text = "".join(visible(found))
    return _plain(_bridge_text(text, access_key) if access_key else text)


def _markup(item, base, *paths, access_key=None):
    """Use rich content when present, preserving the separate publisher summary."""
    def xhtml(node):
        tag = node.tag.rpartition("}")[2]
        attrs = "".join(
            f' {key}="{escape(value)}"'
            for key, value in node.attrib.items()
            if key in {"href", "src", "alt", "width", "height"}
        )
        yield f"<{tag}{attrs}>"
        yield escape(node.text or "")
        for child in node:
            yield from xhtml(child)
            yield escape(child.tail or "")
        yield f"</{tag}>"

    for path in paths:
        node = item.find(path)
        if node is None:
            continue
        text = "".join(xhtml(node)) if len(node) else node.text or ""
        if access_key and len(node):
            text = _bridge_text(text, access_key) or ""
        if text.strip():
            return text, _base(base, node)
    return "", base


def _entries(items, decode, **metadata) -> FetchResult:
    entries = []
    skipped = 0
    incomplete = False
    # Look one item ahead without decoding it. A full last page is still complete.
    for index, item in enumerate(items):
        if index == MAX_ENTRIES:
            incomplete = True
            break
        entry = decode(item)
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(
        entries=tuple(entries), skipped_count=skipped, incomplete=incomplete, **metadata,
    )


@dataclass(frozen=True, slots=True)
class _Route:
    host: str
    path: str
    target: str
    title: str
    category: str
    media_type: str = "application/rss+xml"
    parameter: str = ""


_REPOSITORY = r"/(?P<owner>[\w-]+)/(?P<repo>[\w.-]+)"
_ATOM_TYPE = "application/atom+xml"
OFFICIAL_FEED_ROUTES = (
    # Repositories publish separate release and commit Atom histories.
    _Route(
        r"(?:www\.)?github\.com", _REPOSITORY + r"(?:/releases(?:\.atom)?)?",
        "https://github.com/{owner}/{repo}/releases.atom", "Releases", "releases", _ATOM_TYPE,
    ),
    # An explicit commits URL narrows the repository choice to commits.
    _Route(
        r"(?:www\.)?github\.com", _REPOSITORY + r"(?:/commits(?:\.atom)?)?",
        "https://github.com/{owner}/{repo}/commits.atom", "Commits", "releases", _ATOM_TYPE,
    ),
    # Channel IDs have a stable Atom endpoint independent of the channel name.
    _Route(
        r"(?:(?:www|m)\.)?youtube\.com", r"/channel/(?P<channel>UC[\w-]+)",
        "https://www.youtube.com/feeds/videos.xml?channel_id={channel}",
        "Channel videos", "media", _ATOM_TYPE,
    ),
    # The playlist feed takes the list identifier, never the other page parameters.
    _Route(
        r"(?:(?:www|m)\.)?youtube\.com", r"/playlist",
        "https://www.youtube.com/feeds/videos.xml?playlist_id={list}",
        "Playlist videos", "media", _ATOM_TYPE, "list",
    ),
    # Each subreddit exposes its own syndication endpoint.
    _Route(
        r"(?:www\.)?reddit\.com", r"/r/(?P<sub>\w+)",
        "https://www.reddit.com/r/{sub}/.rss", "Community posts", "discussions",
    ),
    # Newsletter publication subdomains expose a root feed.
    _Route(
        r"(?P<sub>[\w-]+)\.substack\.com", r"/",
        "https://{sub}.substack.com/feed", "Publication posts", "articles",
    ),
    # Public profiles publish a standard RSS representation of the handle.
    _Route(
        r"bsky\.app", r"/profile/(?P<handle>[\w.-]+)",
        "https://bsky.app/profile/{handle}/rss", "Profile posts", "discussions",
    ),
    # Federated profiles share this convention. Only a decoded feed confirms it.
    _Route(
        r"[^/]+", r"/@(?P<user>[\w-]+)",
        "https://{host}/@{user}.rss", "Profile posts", "discussions",
    ),
)

_ACADEMIC = ("doi:", "arxiv:", "pmid:")


def infer_category(
    adapter: str, *, url: str = "", media: Sequence[dict] = (),
    identifiers: Sequence[str] = (), route: str = "",
) -> str:
    """Use structured feed data. Keep URL and route arguments for existing callers."""
    if adapter in {"arxiv", "pubmed"}:
        return "papers"
    if adapter == "web_watch":
        return "news"
    if media:
        return "media"
    if sum(key.casefold().startswith(_ACADEMIC) for key in identifiers) * 2 > len(identifiers):
        return "papers"
    return "articles"


def _filter_resources(entry: FeedEntry, keep) -> FeedEntry:
    """Remove private targets while preserving the surrounding text and safe links."""
    blocks = tuple(
        {**block, "links": list(filter(keep, block["links"]))} if block.get("links") else block
        for block in entry.blocks
    )
    images = tuple(filter(keep, entry.images))
    media = tuple(filter(keep, entry.media))
    pdf_url = entry.pdf_url if entry.pdf_url and keep({"url": entry.pdf_url}) else None
    if (blocks, images, media, pdf_url) == (entry.blocks, entry.images, entry.media, entry.pdf_url):
        return entry
    return replace(entry, blocks=blocks, images=images, media=media, pdf_url=pdf_url)


def _resolved(result, adapter, config, method, *, category=None):
    # Both the original endpoint and a transient redirect can carry private tokens.
    # Resources and endpoints go through _url, which normalizes away fragments.
    endpoints = {_url(config.get("url")), _url(result.final_url)} - {None}
    if endpoints:
        def keep(resource):
            return resource["url"] not in endpoints

        entries = tuple(
            _filter_resources(entry, keep) for entry in result.entries if entry.url not in endpoints
        )
        result = replace(
            result, entries=entries,
            skipped_count=result.skipped_count + len(result.entries) - len(entries),
        )
    # A paper carrying several identifiers still contributes just one vote.
    identifiers = [
        next((key for key in entry.identifiers if key.startswith(_ACADEMIC)), "")
        for entry in result.entries
    ]
    media = next((entry.media for entry in result.entries if entry.media), ())
    suggested = category or infer_category(adapter, media=media, identifiers=identifiers)
    return replace(
        result, adapter=adapter, resolved_config=config, discovery_method=method,
        suggested_category=suggested,
    )


def _candidate(url, title, media_type, method, *, adapter="rss_atom", category=None, note=""):
    return {
        "url": url, "title": _squash(_plain(title, 160), 160) or url,
        "media_type": media_type, "adapter": adapter, "method": method,
        "category": category or infer_category(adapter), "note": note,
    }


def _official(url: str) -> list[dict[str, str]]:
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/") or "/"
    choices = []
    for route in OFFICIAL_FEED_ROUTES:
        host = re.fullmatch(route.host, parsed.hostname or "", re.ASCII)
        match = re.fullmatch(route.path, path, re.ASCII)
        if not host or not match:
            continue
        fields = {"host": parsed.netloc, **host.groupdict(), **match.groupdict()}
        if route.parameter:
            values = parse_qs(parsed.query).get(route.parameter, [])
            if len(values) != 1 or not re.fullmatch(r"[\w-]+", values[0], re.ASCII):
                continue
            fields[route.parameter] = values[0]
        if any(value in {".", ".."} for value in fields.values()):
            continue
        if target := _url(route.target.format(**fields)):
            choices.append(_candidate(
                target, route.title, route.media_type, "official_route", category=route.category,
            ))
    return choices


def _local_link(raw, base):
    url = _url(raw, base)
    return url if url and _origin(url) == _origin(base) else None


def _schema_items(value, *, listed=False):
    """Follow only Schema.org collection edges, never a context or external reference."""
    if isinstance(value, list):
        for child in value:
            yield from _schema_items(child, listed=listed)
    elif isinstance(value, dict):
        types = value.get("@type", [])
        if not isinstance(types, list):
            types = [types]
        kinds = {kind.rsplit("/", 1)[-1] for kind in types if isinstance(kind, str)}
        collection = kinds & {"ItemList", "Blog", "CollectionPage"}
        if (listed and not collection) or kinds & {"BlogPosting", "NewsArticle", "Article"}:
            yield value
        if "@graph" in value:
            yield from _schema_items(value["@graph"])
        if collection or "ListItem" in kinds or listed:
            for key in ("itemListElement", "item", "blogPost", "hasPart", "mainEntity"):
                if key in value:
                    yield from _schema_items(value[key], listed=True)


def _schema_entries(body: str, base: str):
    try:
        value = _json(body.encode(), allow_array=True)
    except ValueError:
        return
    for item in _schema_items(value):
        # ListItem may supply the title next to a plain URL or an item reference.
        if isinstance(item.get("item"), dict):
            item = {**item, **item["item"]}
        target = (
            item.get("url") or item.get("mainEntityOfPage") or item.get("item") or item.get("@id")
        )
        if isinstance(target, dict):
            target = target.get("@id") or target.get("url")
        url = _local_link(target, base)
        title = _plain(item.get("headline") or item.get("name"), MAX_TITLE)
        if url and url != base and title:
            yield _entry(
                url, title=title, summary=_plain(item.get("description")),
                date=item.get("datePublished"), content=item.get("articleBody"),
            )


class _Discovery(HTMLParser):
    """One pass over the page supplies both feed choices and a feedless preview."""

    def __init__(self, base: str):
        super().__init__()
        self.base = base
        self.links: dict[str, dict] = {}
        self.structured: dict[str, FeedEntry] = {}
        self.articles: dict[str, FeedEntry] = {}
        self.title_parts: list[str] = []
        self.script: list[str] | None = None
        self.skip: list[str] = []
        self.context: list[str] = []
        self.anchor = ""
        self.label: list[str] = []
        self.heading_link = False

    def _feed_link(self, tag, fields):
        if tag not in {"link", "a"} or len(self.links) >= MAX_CANDIDATES:
            return
        url = _url(fields.get("href"), self.base)
        if not url or url == self.base or url in self.links:
            return
        media = fields.get("type", "").partition(";")[0].strip().lower()
        rel = fields.get("rel", "").lower().split()
        path = urlsplit(url).path.lower().rstrip("/")
        hint = path.endswith(("/feed", "/rss", ".rss", ".xml", "/feed.json"))
        if tag == "a" and _origin(url) != _origin(self.base):
            return
        if "feed" in rel or ("alternate" in rel and media in FEED_TYPES):
            method = "alternate"
        elif tag == "a" and hint:
            method = "feed_link"
        else:
            return
        if media not in FEED_TYPES:
            media = "application/feed+json" if path.endswith(".json") else "application/xml"
        self.links[url] = _candidate(url, fields.get("title"), media, method)

    def handle_starttag(self, tag, attrs):
        fields = {key: value or "" for key, value in attrs}
        if (
            tag == "script" and not self.skip and len(self.structured) < MAX_ENTRIES
            and fields.get("type", "").lower().partition(";")[0].strip() == "application/ld+json"
        ):
            self.script = []
            return
        if tag in {"script", "template", "noscript", "iframe", "object", "svg", "style", "form"}:
            self.skip.append(tag)
        if self.skip:
            return
        self._feed_link(tag, fields)
        if tag in {"title", "main", "article", "h2", "h3", "nav", "header", "footer", "aside"}:
            self.context.append(tag)
            if len(self.context) > MAX_DEPTH:
                raise ValueError("The page is too deeply nested.")
        if tag == "a":
            self.anchor = _local_link(fields.get("href"), self.base) or ""
            self.label.clear()
        if self.anchor and tag in {"a", "h2", "h3"}:
            self.heading_link = (
                "article" in self.context
                or ("main" in self.context and ("h2" in self.context or "h3" in self.context))
            ) and not any(t in self.context for t in ("nav", "header", "footer", "aside"))

    def handle_data(self, data):
        if self.skip:
            return
        if self.script is not None:
            self.script.append(data)
        elif "title" in self.context:
            self.title_parts.append(data)
        elif self.anchor:
            self.label.append(data)

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if tag == "script" and self.script is not None:
            for entry in _schema_entries("".join(self.script), self.base):
                self.structured.setdefault(entry.url, entry)
                if len(self.structured) >= MAX_ENTRIES:
                    break
            self.script = None
        elif tag == "a":
            label = _squash("".join(self.label), MAX_TITLE)
            if (
                self.heading_link and self.anchor and self.anchor != self.base
                and self.anchor not in self.links and len(self.articles) < MAX_ENTRIES
                and len(label) >= 12
            ):
                self.articles.setdefault(self.anchor, _entry(self.anchor, title=label))
            self.anchor = ""
            self.label.clear()
        elif self.context and tag == self.context[-1]:
            self.context.pop()

    @property
    def title(self):
        return _squash("".join(self.title_parts), 160) or urlsplit(self.base).hostname

    @property
    def entries(self):
        if self.structured:
            return tuple(self.structured.values())
        return tuple(self.articles.values()) if len(self.articles) >= 2 else ()


def _content_charset(value: str | None) -> str | None:
    headers = Message()
    headers["Content-Type"] = value or ""
    return headers.get_content_charset()


class _MetaCharset(HTMLParser):
    """Read HTML encoding declarations without interpreting comments or script text."""

    charset: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag != "meta" or self.charset:
            return
        attributes = dict(attrs)
        self.charset = attributes.get("charset")
        if not self.charset and (attributes.get("http-equiv") or "").lower() == "content-type":
            self.charset = _content_charset(attributes.get("content"))


def _website(response: WebFetchResponse, final: str):
    body = response.body[:512 * 1024]
    parser = _Discovery(final)
    try:
        charset = _content_charset(response.header("Content-Type"))
        if not charset:
            # HTML declarations belong in the first 1024 bytes. Latin-1 preserves
            # byte positions while the tokenizer reads the ASCII tag attributes.
            meta = _MetaCharset()
            meta.feed(body[:1024].decode("latin-1"))
            charset = meta.charset
        html, _ = _decode_text(body, declared_encoding=charset)
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError) as exc:
        raise ValueError("The website could not be read.") from exc
    return parser


def _base(parent: str, node: ET.Element) -> str:
    if value := node.get(XML_BASE):
        return _url(value, parent) or ""
    return parent


def _atom_link(node, base, *, pdf=False):
    for link in node.findall(ATOM + "link"):
        media = link.get("type", "").partition(";")[0].lower()
        is_pdf = media == "application/pdf" or link.get("title", "").lower() == "pdf"
        if pdf != is_pdf or (not pdf and link.get("rel", "alternate") != "alternate"):
            continue
        if url := _url(link.get("href"), _base(base, link)):
            return url
    return None


def _explicit(node):
    """Only identifier elements, never a pattern search across the article text."""
    for child in node:
        name = child.tag.rpartition("}")[2]
        if name in {"identifier", "doi", "pmid"} or child.tag == ARXIV + "id":
            value = (child.text or "").strip()
            if name == "pmid" and value.isascii() and value.isdigit():
                yield "pmid:" + value
            elif value:
                yield value


def _atom(root, final, access_key=None):
    base = _base(final, root)
    read = partial(_content, access_key=access_key)

    def decode(item):
        guid = _text(item, ATOM + "id")
        entry_base = _base(base, item)
        url = _atom_link(item, entry_base) or _url(guid)
        content, source = _markup(
            item, entry_base, ATOM + "content", ATOM + "summary", access_key=access_key,
        )
        return _entry(
            url, guid=guid, title=read(item, ATOM + "title"), access_key=access_key,
            summary=read(item, ATOM + "summary") or read(item, ATOM + "content"),
            content=content, base=source, attachments=_xml_attachments(item, entry_base),
            date=_text(item, ATOM + "published") or _text(item, ATOM + "updated"),
            authors=(_text(a, ATOM + "name") for a in item.findall(ATOM + "author")),
            venue=_text(item, ARXIV + "journal_ref") or _text(item, DC + "publisher"),
            categories=(c.get("term") for c in item.findall(ATOM + "category")),
            pdf_url=_atom_link(item, entry_base, pdf=True),
            identifiers=chain((guid,), _explicit(item)),
        )

    return _entries(
        root.iterfind(ATOM + "entry"), decode,
        title=_squash(read(root, ATOM + "title"), 160),
        site_url=_atom_link(root, base),
    )


def _rss(root, channel, final, access_key=None):
    base = _base(_base(final, root), channel)
    read = partial(_content, access_key=access_key)

    def decode(item):
        permalink = item.find("guid")
        guid = _text(item, "guid")
        entry_base = _base(base, item)
        url = _url(_text(item, "link"), entry_base)
        if not url and permalink is not None and permalink.get("isPermaLink", "true") == "true":
            url = _url(guid)
        content, source = _markup(item, entry_base, CONTENT, "description", access_key=access_key)
        return _entry(
            url, guid=guid, title=read(item, "title"), access_key=access_key,
            summary=read(item, "description") or read(item, CONTENT),
            content=content, base=source, attachments=_xml_attachments(item, entry_base),
            date=_text(item, "pubDate") or _text(item, DC + "date"),
            authors=("".join(a.itertext()) for a in item if a.tag in {"author", DC + "creator"}),
            categories=(c.text for c in item.findall("category")),
            venue=_text(item, DC + "publisher") or _text(item, "{*}publicationName"),
            identifiers=_explicit(item),
        )

    return _entries(
        channel.iterfind("item"), decode, title=_squash(read(channel, "title"), 160),
        site_url=_url(_text(channel, "link"), base),
    )


def _json_feed(body, final, *, bridge=False, access_key=None):
    data = _json(body)
    version = data.get("version")
    raw_title = data.get("title")
    home = data.get("home_page_url") or (data.get("link") if bridge else None)
    if access_key:
        raw_title = _bridge_text(raw_title, access_key)
        if _reflects_key(home, access_key):
            home = None
    title = _squash(_plain(raw_title, 160), 160)
    items = data.get("items", data.get("item") if bridge else None)
    versioned = isinstance(version, str) and version.startswith("https://jsonfeed.org/version/")
    withheld = access_key and raw_title is None and isinstance(data.get("title"), str)
    if not isinstance(items, list) or not (
        versioned or ((title or withheld) and all(isinstance(item, dict) for item in items))
    ):
        raise ValueError("Expected a JSON Feed with a version or title and a list of items.")

    def decode(item):
        if not isinstance(item, dict):
            return None
        # RSSHub also exposes RSS-shaped JSON. Convert just those fields and
        # use the same URL checks and structured content path as JSON Feed.
        if bridge and not versioned and item.get("link"):
            item = {
                **item, "url": item["link"], "id": item.get("guid") or item["link"],
                "content_html": item.get("description"), "date_published": item.get("pubDate"),
            }
        authors = item.get("authors")
        guid = item.get("id")
        if not isinstance(guid, str) or not guid.strip():
            return None
        raw_url, external = item.get("url"), item.get("external_url")
        raw_title = item.get("title")
        raw_text = item.get("content_text") or item.get("summary")
        html = item.get("content_html")
        if access_key:
            # Check the full decoded values before URL normalization, _plain or
            # the reading budget can leave only a prefix of a credential.
            if _reflects_key((raw_url, external, item.get("date_published")), access_key):
                return None
            raw_title = _bridge_text(raw_title, access_key)
            if item.get("title") and raw_title is None:
                return None
            raw_text = _bridge_text(raw_text, access_key)
            html = _bridge_text(html, access_key)
        url = _url(raw_url, final) or _url(external, final)
        if access_key and _reflects_key(guid, access_key):
            guid = url
        pictures = ({"url": item.get(key), "medium": "image"} for key in ("image", "banner_image"))
        attachments = item.get("attachments")
        resources = chain(pictures, attachments if isinstance(attachments, list) else ())
        plain = _plain(raw_text, MAX_CONTENT)
        return _entry(
            url, guid=guid, title=raw_title, access_key=access_key,
            summary=plain or _plain(html), content=html or escape(plain), base=url,
            attachments=(
                resource for resource in resources
                if not access_key or not _reflects_key(resource, access_key)
            ),
            authors=(a.get("name") for a in authors if isinstance(a, dict))
            if isinstance(authors, list) else (),
            date=item.get("date_published"), identifiers=[guid],
        )

    return _entries(items, decode, title=title, site_url=_url(home, final))


_HTML_ROOT = re.compile(
    _XML_PREAMBLE + rb"(?:<!--(?>.*?-->)\s*)*(?:<!doctype\s+html[\s>]"
    rb"|<(?:html|head|body|title|meta|link|main|article|script|div|section|header|nav|a)[\s/>])",
    re.IGNORECASE | re.DOTALL,
)


def _validated(result: FetchResult, response: WebFetchResponse, final: str) -> FetchResult:
    etag, modified = feed_validators(response.header("ETag"), response.header("Last-Modified"))
    return replace(
        result, title=result.title or urlsplit(final).hostname or final, final_url=final,
        etag=etag, last_modified=modified,
    )


def _decode_feed(body: bytes, final: str, *, bridge=False, access_key=None) -> FetchResult:
    # The decoder, not a publisher's possibly incorrect Content-Type, owns the format.
    if re.match(rb"(?:\xef\xbb\xbf)?\s*\{", body):
        return _json_feed(body, final, bridge=bridge, access_key=access_key)
    if _HTML_ROOT.match(body):
        raise ValueError("The publisher returned a website instead of a feed.")
    root = _xml(body)
    if access_key:
        # ElementTree has resolved XML character references. Guard text and
        # attributes before the RSS and Atom readers shorten fields or join URLs.
        for node in root.iter():
            node.text = _bridge_text(node.text, access_key)
            node.tail = _bridge_text(node.tail, access_key)
            for name, value in tuple(node.attrib.items()):
                if _reflects_key(value, access_key):
                    del node.attrib[name]
    if root.tag == ATOM + "feed":
        return _atom(root, final, access_key)
    if root.tag == "rss" and (channel := root.find("channel")) is not None:
        return _rss(root, channel, final, access_key)
    raise ValueError("Expected RSS 2.0, Atom 1.0 or a JSON Feed.")


def _syndication(response, final, requested, *, method="direct", category=None):
    decoded = _decode_feed(response.body, final)
    return _resolved(
        _validated(decoded, response, final), "rss_atom", {"url": requested}, method,
        category=category,
    )


def _poll(url, http, decode):
    """Use validators only on their original endpoint. Retry an expired redirect once."""
    deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS
    effective = http.final_url
    if url.startswith("https:") and effective and not effective.startswith("https:"):
        effective = None
    for target in dict.fromkeys((effective or url, url)):
        try:
            response, final = http.get(target, deadline=deadline)
            if response is None:
                return FetchResult(final_url=final, not_modified=True)
            return decode(response, final, url)
        except FeedRateLimitError:
            raise
        except (WebCaptureError, ValueError):
            if target == url or time.monotonic() >= deadline:
                raise


def _fetch_feed(url: str, http: FeedHttp, *, discover: bool = False) -> FetchResult:
    if discover:
        return discover_and_preview(url, http)
    return _poll(url, http, _syndication)


_PAGE_WARNING = "Monitors new links listed on this page only."


def _page_result(response, final, requested, *, page=None):
    page = page or _website(response, final)
    if not page.entries:
        raise ValueError("No coherent article links were found. Earlier entries are unchanged.")
    result = FetchResult(
        title=page.title, site_url=page.base, entries=page.entries, warning=_PAGE_WARNING,
    )
    return _resolved(
        _validated(result, response, final), "page_links", {"url": requested}, "page_links",
    )


def _public_url(raw) -> str:
    url = _url(raw)
    if not url:
        raise ValueError("Enter a public HTTP or HTTPS feed URL.")
    return url


def fetch_public_image(url: str, http: FeedHttp) -> tuple[bytes, str]:
    """Fetch an opted-in image through the public redirect policy and derive its MIME from bytes."""
    response, _ = http.get(
        _public_url(url), "image/png, image/jpeg, image/gif, image/webp",
        max_bytes=MAX_IMAGE_BYTES, max_wire_bytes=MAX_IMAGE_BYTES,
    )
    data = response.body if response else b""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return data, "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return data, "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return data, "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return data, "image/webp"
    raise ValueError("Expected a PNG, JPEG, GIF or WebP image.")


class _PageLinks:
    def normalize(self, config):
        return {"url": _public_url(config.get("url"))}

    def fetch(self, config, http, *, discover=False):
        return _poll(config["url"], http, _page_result)


_SITEMAP_LIMIT = 200
_SITEMAP_ENTRIES = 100
_SITEMAP_ACCEPT = "application/xml, text/xml"
_NEWS = "{http://www.google.com/schemas/sitemap-news/0.9}"


def _prefix(raw) -> str:
    if raw is None or raw == "":
        return "/"
    if (
        not isinstance(raw, str) or not raw.startswith("/") or raw.startswith("//")
        or not raw.isprintable() or any(char in raw for char in "\\?#")
        or ".." in unquote(raw).split("/")
    ):
        raise ValueError("Enter a path prefix on the same website.")
    return quote(raw.rstrip("/") or "/", safe="/%:@!$&'()*+,;=-._~")


def _in_prefix(url, prefix):
    path = urlsplit(url).path
    if ".." in unquote(path).split("/"):
        return False
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


def _discovery_prefixes(path: str) -> tuple[str, ...]:
    """Try the pasted path, at most four parents, then the site root."""
    prefixes = [path]
    for _ in range(4):
        path = path.rpartition("/")[0]
        if not path:
            break
        prefixes.append(path)
    if prefixes[-1] != "/":
        prefixes.append("/")
    return tuple(prefixes)


def _locations(root, kind: str, base: str, prefix: str = "/"):
    seen = set()
    for node in root.iterfind("{*}" + kind):
        url = _local_link(_text(node, "{*}loc"), base)
        if not url or url in seen or not _in_prefix(url, prefix):
            continue
        seen.add(url)
        stamp = _text(node, "{*}lastmod")
        yield url, _date(stamp) or datetime.min, node
        if len(seen) >= _SITEMAP_LIMIT:
            return


def _sitemap_entry(record):
    url, modified, node = record
    title = _text(node, _NEWS + "news/" + _NEWS + "title")
    if not title:
        slug = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
        title = re.sub(r"[-_]+", " ", re.sub(r"\.[a-zA-Z0-9]+$", "", slug))
    entry = _entry(
        url, title=title, date=_text(node, _NEWS + "news/" + _NEWS + "publication_date"),
    )
    # lastmod orders the sitemap. It does not establish publication.
    if modified != datetime.min:
        return replace(entry, extra={"last_modified": _text(node, "{*}lastmod")[:160]})
    return entry


def _sitemap(config, http, deadline, *, walk_up=False):
    url, prefix = config["url"], config["prefix"]
    prefixes = _discovery_prefixes(prefix) if walk_up else (prefix,)
    warnings = []
    current = url
    # An index validator says nothing about changes within its child documents.
    # Fetch at most one index and one matching child, never an article.
    for hop in range(2):
        response, final = http.get(
            current, _SITEMAP_ACCEPT, same_origin=True, max_bytes=MAX_DOCUMENT, deadline=deadline,
        )
        if response is None:
            return FetchResult(not_modified=True, final_url=current)
        root = _xml(response.body)
        kind = root.tag.rpartition("}")[2]
        if kind == "urlset":
            break
        if kind != "sitemapindex" or hop:
            raise ValueError("Expected a sitemap URL set or one sitemap index.")
        children = [
            child for child in _locations(root, "sitemap", final) if child[0] != final
        ]
        if not children:
            raise ValueError("The sitemap index has no usable same-origin child.")
        if len(children) > 1:
            warnings.append(f"Checking 1 of {len(children)} sitemap sections.")
        # A section matching the deepest parent wins. Break ties by modification time.
        current = max(children, key=lambda child: (
            sum(_in_prefix(child[0], scope) for scope in prefixes), child[1],
        ))[0]

    # Only discovery can broaden a path. Reuse this one XML tree and keep the first
    # scope with a link beyond the pasted page, even if that page is absent.
    for scope in prefixes:
        records = list(_locations(root, "url", final, scope))
        if not walk_up or any(
            (urlsplit(link).path.rstrip("/") or "/") != prefix for link, _, _ in records
        ):
            break
    else:
        raise ValueError("The sitemap has no links beyond the pasted page.")
    if not records:
        raise ValueError("No sitemap entries matched this website and path.")
    records.sort(key=lambda record: record[1], reverse=True)
    limit = _SITEMAP_ENTRIES
    if len(records) > limit and records[limit - 1][1] == records[limit][1]:
        warnings.append(
            f"Checking {limit} links. Other links with the same or missing modification "
            "date may be missed."
        )
    result = FetchResult(
        title=urlsplit(url).hostname or url, site_url=urljoin(url, scope), final_url=url,
        entries=tuple(_sitemap_entry(record) for record in records[:limit]),
        warning=" ".join(warnings) or None,
    )
    if current == url:
        result = _validated(result, response, final)
    return _resolved(result, "sitemap", {**config, "prefix": scope}, "sitemap")


class _Sitemap:
    def normalize(self, config):
        return {"url": _public_url(config.get("url")), "prefix": _prefix(config.get("prefix"))}

    def fetch(self, config, http, *, discover=False):
        return _sitemap(self.normalize(config), http, time.monotonic() + TOTAL_TIMEOUT_SECONDS)


def _site_sitemap(final, http, deadline):
    candidates = []
    try:
        response, _ = http.get(
            urljoin(final, "/robots.txt"), "text/plain", deadline=deadline,
            max_bytes=MAX_DOCUMENT, same_origin=True,
        )
        if response:
            for line in response.body.decode("utf-8-sig", errors="replace").splitlines():
                name, _, path = line.partition("#")[0].partition(":")
                if name.strip().casefold() == "sitemap" and (url := _local_link(path, final)):
                    candidates.append(url)
                    break
    except FeedRateLimitError:
        raise
    except (ValueError, WebCaptureError):
        pass
    candidates.append(urljoin(final, "/sitemap.xml"))
    for url in dict.fromkeys(candidates):
        if time.monotonic() >= deadline:
            break
        try:
            config = _Sitemap().normalize({"url": url, "prefix": urlsplit(final).path})
            return _sitemap(config, http, deadline, walk_up=True)
        except FeedRateLimitError:
            raise
        except (ValueError, WebCaptureError):
            continue
    return None


_BRIDGE_SETUP = "Configure your RSSHub bridge in Settings → Feeds first."


def normalize_rsshub_route(route: str) -> str:
    """Return a relative path. No URL authority, traversal, query or nested encoding."""
    invalid = "Enter a relative RSSHub route without credentials, query or fragment."
    if not isinstance(route, str) or not route or not route.isprintable():
        raise ValueError(invalid)
    if route.lower().startswith("rsshub://"):
        route = route[len("rsshub://"):]
    route = route.removeprefix("/")
    if len(route) > MAX_RSSHUB_ROUTE or re.search(r"%2f|%5c", route, re.IGNORECASE):
        raise ValueError(invalid)
    try:
        decoded = unquote(route, errors="strict")
    except UnicodeError:
        raise ValueError(invalid) from None
    if (
        not decoded or not decoded.isprintable() or decoded.startswith("/")
        or ".." in decoded or "." in decoded.split("/") or "//" in decoded
        or any(ch in decoded for ch in "\\@:#?%") or decoded != decoded.strip()
    ):
        raise ValueError(invalid)
    normalized = quote(decoded, safe="/-._~")
    if len(normalized) > MAX_RSSHUB_ROUTE:
        raise ValueError(invalid)
    return normalized


def _bridge_path(path: str) -> str:
    """Check before urljoin can erase dot segments, then compare decoded paths."""
    try:
        decoded = unquote(path, errors="strict")
    except UnicodeError:
        raise ValueError("Invalid RSSHub bridge path.") from None
    if (
        not decoded.isprintable() or re.search(r"%2f|%5c", path, re.IGNORECASE)
        or any(ch in decoded for ch in "\\%?#") or "//" in decoded
        or any(part.partition(";")[0] in {".", ".."} for part in decoded.split("/"))
    ):
        raise ValueError("Invalid RSSHub bridge path.")
    return decoded


def _reflects_key(value, key: str) -> bool:
    """Check decoded fields, including URL-encoded values embedded inside another URL."""
    if isinstance(value, dict):
        return any(_reflects_key(part, key) for part in value.values())
    if isinstance(value, tuple | list):
        return any(_reflects_key(part, key) for part in value)
    if not isinstance(value, str):
        return False
    # A literal ampersand in a query can also look like an HTML character reference.
    # Test both readings without rewriting the original request value.
    if _url_reflects_key(value, key):
        return True
    decoded = unescape(value) if "&" in value else value
    return decoded != value and _url_reflects_key(decoded, key)


def _url_reflects_key(value: str, key: str) -> bool:
    # One layer for a nested URL, one for its form-encoded query.
    for _ in range(2):
        if key in value:
            return True
        if "%" not in value and "+" not in value:
            return False
        if key in unquote_plus(value):
            return True
        value = unquote(value)
    return key in value


class _BridgeMarkup(HTMLParser):
    """Keep readable markup when only an inline attribute echoes a credential."""

    def __init__(self, key: str):
        super().__init__()
        self.key = key
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        raw = self.get_starttag_text()
        self.parts.append(f"<{tag}>" if _reflects_key(raw, self.key) else raw)

    def handle_endtag(self, tag):
        self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        self.parts.append(escape(data, quote=False))


def _bridge_text(value, key: str):
    """Check raw and visible text before any field-specific length limit."""
    if not isinstance(value, str) or not value:
        return value
    if "<" in value:
        if _reflects_key(_plain(value, len(value)), key):
            return None
        if _reflects_key(value, key):
            parser = _BridgeMarkup(key)
            try:
                parser.feed(value)
                parser.close()
            except (ValueError, AssertionError):
                return None
            value = "".join(parser.parts)
    return None if _reflects_key(value, key) else value


class BridgeHttp:
    """A single configured origin, including explicit local bridges. No proxy or cookies."""

    def __init__(
        self, bridge: FeedBridgeConfig | None, *,
        policy: PublicWebUrlPolicy | None = None, fetcher: WebFetcher | None = None,
        bridge_rev: int | None = None,
    ):
        # Discovery starts before the page GET. A standalone probe keeps one
        # revision across its health check and subsequent rules lookup.
        self.revision = get_bridge_revision() if bridge_rev is None else bridge_rev
        if not bridge or not (base := normalize_feed_bridge_url(bridge.url)):
            raise ValueError(_BRIDGE_SETUP)
        self.base = base
        self.base_path = _bridge_path(urlsplit(base).path)
        self.key = bridge.access_key
        self.resolver = policy.resolver if policy else SystemWebResolver()
        self.fetcher = fetcher or PinnedHttpFetcher()

    def _address(self, host, port):
        if host == "localhost":
            return "127.0.0.1"
        try:
            address = ip_address(host)
        except ValueError:
            try:
                # Reject a mixed public/private answer set before pinning any one of its IPs.
                answers = [_public_address(ip) for ip in self.resolver.resolve(host, port)]
                return answers[0]
            except (ValueError, IndexError, OSError, WebCaptureError):
                raise ValueError("The RSSHub bridge must resolve to public addresses.") from None
        if address.is_loopback or any(address in net for net in _LOCAL_BRIDGE_NETWORKS):
            return str(address)
        try:
            return _public_address(str(address))
        except WebCaptureValidationError:
            raise ValueError("The RSSHub bridge address is not a usable destination.") from None

    def _request(self, url: str) -> tuple[str, str]:
        """Return a key-free display URL and a request target for this validated hop."""
        parts = urlsplit(url)
        if (
            _origin(url) != _origin(self.base) or parts.username is not None
            or parts.fragment or "\\" in url or not url.isprintable()
        ):
            raise ValueError("An RSSHub redirect left the configured bridge origin.")
        path = _bridge_path(parts.path or "/")
        if path != self.base_path and not path.startswith(self.base_path + "/"):
            raise ValueError("An RSSHub redirect left the configured bridge path.")
        if self.key and _reflects_key(path, self.key):
            raise ValueError("The RSSHub bridge reflected its credential in a path.")
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        pairs = [
            (name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)
            if name.casefold() != "key"
            and not (self.key and _reflects_key((name, value), self.key))
        ]
        display = parts._replace(path=path, query=urlencode(pairs)).geturl()
        if self.key:
            pairs.append(("key", self.key))
        return display, path + ("?" + urlencode(pairs) if pairs else "")

    def get(
        self, path: str, *, deadline: float | None = None, feed: bool = False,
    ) -> WebFetchResponse:
        route = normalize_rsshub_route(path)
        url = self.base + "/" + route + ("?format=json" if feed else "")
        end = time.monotonic() + TOTAL_TIMEOUT_SECONDS
        if deadline is not None:
            end = min(end, deadline)
        stop = Event()
        _check_bridge_revision(self.revision)
        pending = _feed_fetches.submit(self._fetch, url, end, stop)
        try:
            return pending.result(timeout=max(0, end - time.monotonic()))
        except TimeoutError:
            stop.set()
            pending.cancel()
            raise WebCaptureTimeoutError("The RSSHub bridge timed out.") from None
        except WebCaptureFetchError as exc:
            _raise_rate_limit(exc)
            raise

    def _fetch(self, url, deadline, stop):
        _check_bridge_revision(self.revision)
        origin = urlsplit(self.base)
        host = origin.hostname
        port = origin.port or (443 if origin.scheme == "https" else 80)
        address = self._address(host, port)
        for hop in range(3):
            url, request_target = self._request(url)
            target = ResolvedWebTarget(
                url=url, scheme=origin.scheme, host=host, port=port, address=address,
                request_target=request_target, host_header=origin.netloc,
                stop_event=stop, max_wire_bytes=MAX_DOCUMENT, max_response_bytes=MAX_DOCUMENT,
            )
            with _host_slot(host, deadline):
                remaining = deadline - time.monotonic()
                if stop.is_set() or remaining <= 0:
                    raise WebCaptureTimeoutError("The RSSHub bridge timed out.")
                # Credentials can be revoked while waiting for a slot, including on redirects.
                _check_bridge_revision(self.revision)
                try:
                    response = self.fetcher.fetch(
                        target, timeout_seconds=remaining, accept=ACCEPT + ", application/json",
                    )
                except (WebCaptureTimeoutError, WebCaptureTooLargeError):
                    raise
                except WebCaptureFetchError as exc:
                    raise WebCaptureFetchError(
                        "Could not reach the RSSHub bridge.", status=exc.status,
                        retry_after=exc.retry_after,
                    ) from None
                except Exception:
                    # Transports can include a full request target in a diagnostic.
                    raise WebCaptureFetchError("Could not reach the RSSHub bridge.") from None
                _check_bridge_revision(self.revision)
                if response.status in {429, 503}:
                    raise WebCaptureFetchError(
                        "The RSSHub bridge is busy.", status=response.status,
                        retry_after=response.header("Retry-After"),
                    )
            if response.status not in REDIRECT_STATUSES:
                if (
                    response.status != 200 or not response.body
                    or response.header("Content-Range") is not None
                ):
                    raise ValueError(f"The RSSHub bridge returned HTTP {response.status}.")
                if len(response.body) > MAX_DOCUMENT:
                    raise ValueError("The RSSHub response exceeds 2 MiB.")
                return response
            location = response.header("Location")
            if (
                not location or not location.isprintable() or location != location.strip()
                or hop == 2
            ):
                raise ValueError("Invalid or excessive RSSHub bridge redirects.")
            try:
                _bridge_path(urlsplit(location).path)
                url = urljoin(url, location)
            except ValueError:
                raise ValueError("Invalid RSSHub bridge redirect.") from None


def _bridge(http: FeedHttp, *, bridge_rev: int | None = None):
    return BridgeHttp(
        http.bridge, policy=http.policy, fetcher=http.fetcher, bridge_rev=bridge_rev,
    )


def _without_bridge_key(result: FetchResult, key: str) -> FetchResult:
    """Remove reflected optional links, rejecting any remaining credential-bearing entry."""
    def safe(value):
        return not _reflects_key(value, key)

    entries = []
    for entry in result.entries:
        if not safe(entry.url):
            # This URL also becomes the stored canonical URL. Never rewrite its identity.
            continue
        clean = _filter_resources(entry, safe)
        if not safe(clean.guid):
            clean = replace(clean, guid=clean.url)
        # A bridge can echo a signed URL in publisher text, identifiers or metadata too.
        if all(safe(getattr(clean, attr.name)) for attr in fields(clean)):
            entries.append(clean)
    return replace(
        result, title=result.title if safe(result.title) else "",
        site_url=result.site_url if safe(result.site_url) else None,
        final_url=result.final_url if safe(result.final_url) else None,
        entries=tuple(entries),
        skipped_count=result.skipped_count + len(result.entries) - len(entries),
    )


def _bridge_feed(route, http, deadline, *, bridge_rev: int | None = None):
    route = normalize_rsshub_route(route)
    bridge = _bridge(http, bridge_rev=bridge_rev)
    response = bridge.get(route, feed=True, deadline=deadline)
    # A bridge is never the publisher's base URL. Only public article URLs survive.
    result = _decode_feed(response.body, "", bridge=True, access_key=bridge.key)
    if bridge.key:
        result = _without_bridge_key(result, bridge.key)
    return _resolved(
        replace(result, title=result.title or route), "rsshub", {"route": route}, "rsshub",
    )


class _Rsshub:
    def normalize(self, config):
        return {"route": normalize_rsshub_route(config.get("route") or config.get("url"))}

    def fetch(self, config, http, *, discover=False):
        route = self.normalize(config)["route"]
        return _bridge_feed(route, http, time.monotonic() + TOTAL_TIMEOUT_SECONDS)


@dataclass(frozen=True, slots=True)
class _RadarRule:
    title: str
    target: tuple[str, ...]
    sources: tuple[tuple[str, ...], ...]


# The boolean distinguishes an exact hostname from a domain-wide "." rule.
_RadarRules = dict[tuple[str, bool], list[_RadarRule]]
_radar_cache: dict[tuple[str, str, str], tuple[float, _RadarRules]] = {}
_radar_lock = RLock()
_bridge_revision: int = 0


def get_bridge_revision() -> int:
    with _radar_lock:
        return _bridge_revision


def bump_bridge_revision() -> int:
    global _bridge_revision
    with _radar_lock:
        _bridge_revision += 1
        return _bridge_revision


def _check_bridge_revision(bridge_rev: int) -> None:
    if get_bridge_revision() != bridge_rev:
        raise WebCaptureConflictError("The RSSHub bridge settings changed. Try again.")


def clear_radar_cache(base_url: str | None = None) -> None:
    """Invalidate saved rules and any fetches started before the settings change."""
    base = normalize_feed_bridge_url(base_url) if base_url is not None else None
    with _radar_lock:
        bump_bridge_revision()
        for key in tuple(_radar_cache):
            if base is None or key[1] == base:
                del _radar_cache[key]


def _radar_rules(bridge, deadline, workspace_key):
    fingerprint = sha256(bridge.key.encode()).hexdigest() if bridge.key else ""
    key = (workspace_key, bridge.base, fingerprint)
    with _radar_lock:
        _check_bridge_revision(bridge.revision)
        cached = _radar_cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
    response = bridge.get("/api/radar/rules", deadline=deadline)
    document = _json(response.body, allow_array=True)
    rules = _validated_radar_rules(document, bridge.key, deadline)
    with _radar_lock:
        _check_bridge_revision(bridge.revision)
        # Bound retained documents if the user switches workspaces or bridge settings.
        if key not in _radar_cache and len(_radar_cache) >= 4:
            del _radar_cache[next(iter(_radar_cache))]
        _radar_cache[key] = time.monotonic() + 24 * 60 * 60, rules
    return rules


def _radar_groups(document):
    """Radar can group rules by domain and literal subdomain, or list hosts directly."""
    if isinstance(document, list):
        for rule in document:
            if isinstance(rule, dict):
                yield rule.get("host", rule.get("domain")), False, (rule,)
        return
    for domain, groups in document.items():
        if domain in {"data", "rules"} and isinstance(groups, dict | list):
            yield from _radar_groups(groups)
        elif isinstance(groups, list):
            yield domain, False, groups
        elif isinstance(groups, dict) and len(domain) <= 253:  # DNS hostname length limit
            for name, rules in groups.items():
                if isinstance(rules, list):
                    yield domain if name == "." else f"{name}.{domain}", name == ".", rules


_LITERAL = re.compile(r"[\w.~-]+", re.ASCII)
_PARAMETER = re.compile(r":[A-Za-z_]\w*", re.ASCII)


def _radar_segments(value, *, target=False):
    if not isinstance(value, str) or not value.startswith("/"):
        return None
    if target:
        # The bridge request owns every query parameter.
        value = value.partition("?")[0]
        if len(value) > MAX_RSSHUB_ROUTE + 1 or value == "/" or ".." in value:
            return None
    if len(value) > MAX_WEB_URL_LENGTH or "//" in value:
        return None
    if value == "/":
        return ()
    parts = tuple(value.strip("/").split("/"))
    if target and "." in parts:
        return None
    if all(_LITERAL.fullmatch(part) or _PARAMETER.fullmatch(part) for part in parts):
        return parts
    return None


def _check_radar_deadline(deadline):
    if time.monotonic() >= deadline:
        raise WebCaptureTimeoutError("RSSHub Radar matching timed out.")


def _validated_radar_rules(document, key, deadline) -> _RadarRules:
    # Unknown fields can prescribe DOM extraction or script execution. Cache only
    # the decoded title and literal path templates needed to match a public URL.
    allowed = {"title", "source", "target", "docs", "description", "example", "domain", "host"}
    rules: _RadarRules = {}
    for host, wide, members in _radar_groups(document):
        _check_radar_deadline(deadline)
        if not isinstance(host, str):
            continue
        host = host.rstrip(".").lower()
        if "." not in host or len(host) > 253 or (key and _reflects_key(host, key)):
            continue
        for rule in members:
            _check_radar_deadline(deadline)
            if not isinstance(rule, dict) or rule.keys() - allowed:
                continue
            raw = rule.get("title", "")
            if not isinstance(raw, str) or (key and _reflects_key(rule, key)):
                continue
            title = _squash(_plain(raw, len(raw)), len(raw))
            if key and _reflects_key(title, key):
                continue
            target = _radar_segments(rule.get("target"), target=True)
            if not target:
                continue
            required = {part for part in target if part.startswith(":")}
            sources = rule.get("source")
            patterns = []
            for source in (sources if isinstance(sources, list) else (sources,)):
                _check_radar_deadline(deadline)
                pattern = _radar_segments(source)
                if pattern is not None and required.issubset(pattern):
                    patterns.append(pattern)
            if patterns:
                prepared = _RadarRule(title[:160], target, tuple(dict.fromkeys(patterns)))
                rules.setdefault((host, wide), []).append(prepared)
    _check_radar_deadline(deadline)
    return rules


def _host_rules(rules, host):
    yield from rules.get((host, False), ())
    while "." in host:
        yield from rules.get((host, True), ())
        host = host.partition(".")[2]


def _literal_target(pattern, target, parts):
    if len(pattern) != len(parts):
        return None
    bindings = {}
    for segment, value in zip(pattern, parts, strict=True):
        if segment.startswith(":"):
            if segment in bindings:
                return None
            bindings[segment] = value
        elif segment != value:
            return None
    # Repeated placeholders can otherwise amplify a long page segment before validation.
    route = [bindings.get(part, part) for part in target]
    if sum(map(len, route)) + len(route) - 1 > MAX_RSSHUB_ROUTE:
        return None
    try:
        return normalize_rsshub_route("/".join(route))
    except ValueError:
        return None


def _radar_candidates(url, http, deadline, *, bridge_rev: int | None = None):
    if bridge_rev is None:
        bridge_rev = get_bridge_revision()
    if not http.bridge or not http.bridge.radar_enabled or not http.bridge.url:
        return []
    parts = urlsplit(url)
    path = parts.path.strip("/")
    segments = tuple(path.split("/")) if path else ()
    if not all(_LITERAL.fullmatch(part) for part in segments):
        return []
    bridge = _bridge(http, bridge_rev=bridge_rev)
    rules = _radar_rules(bridge, deadline, http.workspace_key)
    matches = {}
    for rule in _host_rules(rules, parts.hostname):
        for pattern in rule.sources:
            _check_radar_deadline(deadline)
            route = _literal_target(pattern, rule.target, segments)
            if not route or route in matches:
                continue
            candidate = _candidate(
                "rsshub://" + route, escape(rule.title) or route, "application/feed+json",
                "rsshub_radar", adapter="rsshub", note=f"Via {urlsplit(bridge.base).netloc}",
            )
            candidate["bridge_origin"] = bridge.base
            if bridge.key and _reflects_key(candidate, bridge.key):
                continue
            matches[route] = candidate
            if len(matches) == MAX_CANDIDATES:
                return list(matches.values())
    return list(matches.values())


def _choices(url, candidates, *, title=""):
    return FetchResult(
        title=title or urlsplit(url).hostname or url, site_url=url, final_url=url,
        adapter="rss_atom", discovered_feeds=tuple(candidates),
        discovery_method=candidates[0]["method"],
    )


def _probe(url, http, deadline, method, *, same_origin=False, category=None):
    try:
        response, final = http.get(url, deadline=deadline, same_origin=same_origin)
        if response is None:
            return None
        return _syndication(response, final, url, method=method, category=category)
    except FeedRateLimitError:
        raise
    except (ValueError, WebCaptureError):
        # A conventional path, explicit link or profile pattern is only a hint.
        return None


_COMMON_PATHS = ("/feed", "/rss.xml", "/atom.xml", "/feed.json", "/index.xml")


def discover_and_preview(
    url: str, http: FeedHttp, *, include_common_paths: bool = True,
    allow_bridge_radar: bool = False,
) -> FetchResult:
    """Resolve the pasted source once, under a single wall-clock and network budget."""
    bridge_rev = get_bridge_revision()
    deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS
    http = replace(http, _preview=object(), final_url=None, etag=None, last_modified=None)
    if isinstance(url, str) and url.lower().startswith("rsshub://"):
        return _bridge_feed(url, http, deadline, bridge_rev=bridge_rev)
    url = _public_url(url)
    direct_category = None
    if official := _official(url):
        if len(official) > 1:
            public = public_feed_urls(
                (item["url"] for item in official), http.policy, deadline=deadline,
            )
            official = [item for item in official if item["url"] in public]
            if len(official) > 1:
                return _choices(url, official)
        if official:
            route = official[0]
            if route["url"] == url:
                # A selected official endpoint is already the direct request.
                direct_category = route["category"]
            elif match := _probe(
                route["url"], http, deadline, route["method"], category=route["category"],
            ):
                return match

    response, final = http.get(url, deadline=deadline)
    if response is None:
        raise ValueError("The website did not return a preview.")
    if not _HTML_ROOT.match(response.body):
        return _syndication(response, final, url, category=direct_category)
    page = _website(response, final)
    public = public_feed_urls(page.links, http.policy, deadline=deadline)
    candidates = [page.links[target] for target in public if target != url]
    if len(candidates) > 1:
        return _choices(final, candidates, title=page.title)
    if candidates:
        link = candidates[0]
        if result := _probe(
            link["url"], http, deadline, link["method"], same_origin=link["method"] == "feed_link",
        ):
            return result
    elif include_common_paths:
        for path in _COMMON_PATHS:
            if deadline - time.monotonic() < 3:
                break
            target = urljoin(final, path)
            if target in {url, final}:
                continue
            if result := _probe(target, http, deadline, "common_path", same_origin=True):
                return result

    # Reuse the original document before making any fallback requests.
    fallback = (
        _page_result(response, final, url, page=page)
        if page.entries else _site_sitemap(final, http, deadline)
    )
    if allow_bridge_radar and time.monotonic() < deadline:
        try:
            radar = _radar_candidates(final, http, deadline, bridge_rev=bridge_rev)
            if radar:
                _check_bridge_revision(bridge_rev)
        except (WebCaptureError, ValueError):
            if not fallback:
                raise
            radar = []
        if radar:
            if fallback:
                config = fallback.resolved_config
                radar.insert(0, _candidate(
                    config["url"], fallback.title,
                    "text/html" if fallback.adapter == "page_links" else "application/xml",
                    fallback.discovery_method, adapter=fallback.adapter,
                    category=fallback.suggested_category, note=fallback.warning or "",
                ))
                # Keep the preview's full configuration, including a sitemap's path scope.
                return replace(fallback, discovered_feeds=tuple(radar))
            return _choices(final, radar, title=page.title)
    if fallback:
        return fallback
    raise ValueError("No public feed, article list or matching sitemap was found.")


class _Auto:
    def normalize(self, config):
        url = config.get("url")
        if isinstance(url, str) and url.lower().startswith("rsshub://"):
            return {"url": "rsshub://" + normalize_rsshub_route(url)}
        return {"url": _public_url(url)}

    def fetch(self, config, http, *, discover=True):
        return discover_and_preview(config["url"], http)


def _query(config, *, optional=False, limit=2000):
    value = config.get("query", "")
    if not isinstance(value, str) or len(value) > limit or (not optional and not value.strip()):
        raise ValueError(f"Enter a search query of up to {limit} characters.")
    return value.strip()


class _Syndication:
    def normalize(self, config):
        return {"url": _public_url(config.get("url"))}

    def fetch(self, config, http, *, discover=False):
        return _fetch_feed(config["url"], http, discover=discover)


class _Arxiv:
    def normalize(self, config):
        categories = config.get("categories", [])
        if not isinstance(categories, list) or not all(
            isinstance(c, str) and re.fullmatch(r"[a-zA-Z0-9_.-]+", c) for c in categories
        ):
            raise ValueError("Enter valid arXiv category codes.")
        query = _query(config, optional=True)
        if not categories and not query:
            raise ValueError("Choose an arXiv category or enter a query.")
        return {"categories": sorted(set(categories)), "query": query}

    def fetch(self, config, http, *, discover=False):
        categories = " OR ".join("cat:" + code for code in config["categories"])
        query = config["query"]
        if categories and query:
            query = f"({categories}) AND ({query})"
        params = urlencode({
            "search_query": query or categories, "sortBy": "submittedDate",
            "sortOrder": "descending", "max_results": 30,
        })
        result = _fetch_feed("https://export.arxiv.org/api/query?" + params, http)
        label = config["query"] or ", ".join(config["categories"])
        return _resolved(replace(result, title="arXiv · " + label[:140]), "arxiv", config, "arxiv")


def _pubmed_date(pub_date):
    if pub_date is None:
        return ""
    if text := _text(pub_date, "MedlineDate"):
        return text
    year, month, day = (_text(pub_date, key) for key in ("Year", "Month", "Day"))
    text = " ".join(filter(None, [year, month, day, _text(pub_date, "Season")]))
    if year and month and day:
        for pattern in ("%Y %m %d", "%Y %b %d", "%Y %B %d"):
            try:
                return datetime.strptime(text, pattern).date().isoformat()
            except ValueError:
                continue
    return text


def _pubmed_article(record):
    article = record.find("MedlineCitation/Article")
    pmid = _text(record, "MedlineCitation/PMID")
    if article is None or not pmid.isascii() or not pmid.isdigit():
        return None
    sections = []
    markup = []
    for section in article.findall("Abstract/AbstractText"):
        label = _squash(_plain(section.get("Label"), 160), 160)
        text = _plain("".join(section.itertext()))
        if text:
            sections.append(f"#### {label}\n\n{text}" if label else text)
            if label:
                markup.append(f"<h4>{escape(label)}</h4>")
            markup.append(f"<p>{escape(text)}</p>")
    authors = [
        _text(a, "CollectiveName") or " ".join(filter(None, (
            _text(a, "ForeName") or _text(a, "Initials"), _text(a, "LastName"),
        )))
        for a in article.findall("AuthorList/Author")
    ]
    doi = _text(record, "PubmedData/ArticleIdList/ArticleId[@IdType='doi']")
    return _entry(
        f"https://{PUBMED_HOST}/{pmid}/", guid=pmid,
        title=_text(article, "ArticleTitle"), summary="\n\n".join(sections),
        content="".join(markup),
        date=_pubmed_date(article.find("Journal/JournalIssue/PubDate")),
        authors=authors, venue=_text(article, "Journal/Title"),
        identifiers=[f"pmid:{pmid}", doi],
    )


class _Pubmed:
    def normalize(self, config):
        limit = config.get("max_results", config.get("maxResults", 30))
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("The number of PubMed results must be positive.")
        return {"query": _query(config), "max_results": min(limit, 30)}

    def fetch(self, config, http, *, discover=False):
        def request(endpoint, mode, **params):
            args = {"db": "pubmed", "retmode": mode, **params}
            key = http.ncbi_api_key or os.getenv("NCBI_API_KEY")
            if key:
                args["api_key"] = key
            url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/" + endpoint + ".fcgi?"
            response, _ = http.get(url + urlencode(args), "application/" + mode)
            if response is None:
                raise ValueError("PubMed returned an empty response.")
            return response.body

        limit = config["max_results"]
        search = _json(request(
            "esearch", "json", sort="pub date", retmax=limit, term=config["query"],
        )).get("esearchresult")
        ids = search.get("idlist") if isinstance(search, dict) else None
        if not isinstance(ids, list) or not all(
            isinstance(i, str) and i.isascii() and i.isdigit() for i in ids[:limit]
        ):
            raise ValueError("PubMed did not return a valid result list.")
        # Never persist an E-utilities request URL. It may contain a private key.
        title = "PubMed · " + config["query"][:140]
        if not ids:
            return _resolved(FetchResult(title=title), "pubmed", config, "pubmed")
        root = _xml(
            request("efetch", "xml", id=",".join(ids[:limit])),
            allow_external_doctype_root="PubmedArticleSet",
        )
        if root.tag != "PubmedArticleSet" or root.find("ERROR") is not None:
            raise ValueError("PubMed did not return an article set.")
        result = _entries(root.iterfind("PubmedArticle"), _pubmed_article, title=title)
        return _resolved(result, "pubmed", config, "pubmed")


class _WebWatch:
    def normalize(self, config):
        topic = config.get("topic", "general")
        if topic not in ("general", "news"):
            raise ValueError("Choose General or News for Web Watch.")
        return {"query": _query(config, limit=400), "topic": topic}

    def fetch(self, config, http, *, discover=False):
        if not http.search or not http.search.available:
            raise ValueError("Set up web search in Settings → Search.")
        try:
            with _network_slot(TOTAL_TIMEOUT_SECONDS):
                result = http.search.search(config["query"], topic=config["topic"], answer=False)
        except (AttributeError, LookupError, TypeError, ValueError) as exc:
            raise ValueError("Web search returned a malformed response.") from exc
        if not isinstance(result, WebSearchOut) or not isinstance(result.sources, list):
            raise ValueError("Web search returned a malformed response.")
        if result.mode in {"failed", "not_configured"}:
            raise ValueError(result.message or "Web search failed.")

        def decode(source):
            if not isinstance(source, WebSearchSourceOut):
                raise ValueError("Web search returned a malformed result.")
            return _entry(_url(source.url), title=source.title, summary=_plain(source.snippet))

        entries = _entries(result.sources, decode, title=config["query"][:160])
        return _resolved(entries, "web_watch", config, "web_watch")


ADAPTERS: Mapping[str, FeedAdapter] = {
    "auto": _Auto(), "rss_atom": _Syndication(), "page_links": _PageLinks(),
    "sitemap": _Sitemap(), "rsshub": _Rsshub(), "arxiv": _Arxiv(),
    "pubmed": _Pubmed(), "web_watch": _WebWatch(),
}


def parse_opml(xml: str) -> list[dict[str, str]]:
    data = xml.encode()
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("OPML files must be at most 2 MiB.")
    root = _xml(data)
    if root.tag != "opml" or (body := root.find("body")) is None:
        raise ValueError("Expected an OPML document with a body.")
    subscriptions = []
    for node in body.iter("outline"):
        if "xmlUrl" not in node.attrib and len(node):
            continue
        if len(subscriptions) >= MAX_OPML_SUBSCRIPTIONS:
            raise ValueError(f"Import at most {MAX_OPML_SUBSCRIPTIONS} subscriptions at a time.")
        subscriptions.append({
            "title": _squash(node.get("title") or node.get("text"), 160),
            "url": node.get("xmlUrl", ""),
        })
    return subscriptions


def export_opml(subscriptions: Iterable) -> str:
    """Export portable feed endpoints only. Search queries can contain private text."""
    root = ET.Element("opml", version="2.0")
    ET.SubElement(ET.SubElement(root, "head"), "title").text = "Gunther feeds"
    body = ET.SubElement(root, "body")
    for sub in subscriptions:
        if sub.adapter != "rss_atom":
            continue
        ET.SubElement(
            body, "outline", text=sub.title, title=sub.title, type="rss", xmlUrl=sub.config["url"],
        )
    return ET.tostring(root, encoding="unicode", xml_declaration=True)
