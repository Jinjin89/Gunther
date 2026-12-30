"""Bounded feed discovery and reading. Only fetch media on explicit request."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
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
from typing import Any, Literal, Protocol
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
from gunther.feed_language import normalize_language_code
from gunther.library_lookup import (
    ARXIV_NUMBER,
    PUBMED_HOST,
    arxiv_resolver_number,
    normalize_feed_identifiers,
)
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
FEED_TYPES = {
    "application/feed+json", "application/atom+xml", "application/rss+xml", "application/rdf+xml",
}
RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
RSS1 = "{http://purl.org/rss/1.0/}"
ATOM = "{http://www.w3.org/2005/Atom}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
ARXIV = "{http://arxiv.org/schemas/atom}"
DC = "{http://purl.org/dc/elements/1.1/}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
MEDIA = "{http://search.yahoo.com/mrss/}"
ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
GOOGLE_TRENDS_NS = "{https://trends.google.com/trending/rss}"
MAX_ENTRIES = 500
MAX_SUMMARY = 4000
MAX_TITLE = 500
MAX_CONTENT = 32_000
MAX_BLOCKS = 120
MAX_READER_CONTENT = 96_000
MAX_READER_BLOCKS = 320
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
MAX_RELATED_LINKS = 4
MAX_TRENDING_WIKIMEDIA = 25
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
    depth: str = "unknown"
    language: str | None = None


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
    bridge_rev: int | None = None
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


class _Visible(HTMLParser):
    """Use the same hidden subtrees for scoring, plain text and typed blocks."""

    hidden = {
        "script", "style", "iframe", "svg", "form", "template", "noscript", "head",
        "nav", "header", "footer", "aside", "object", "title",
    }
    void = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr",
    }
    hidden_roles = {"navigation", "banner", "contentinfo", "complementary"}

    def __init__(self):
        super().__init__()
        self.skip: list[str] = []

    @classmethod
    def is_hidden(cls, tag, values):
        return bool(
            tag in cls.hidden or "hidden" in values
            or (values.get("aria-hidden") or "").strip().casefold() == "true"
            or cls.hidden_roles.intersection((values.get("role") or "").casefold().split())
        )

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if self.skip or self.is_hidden(tag, values):
            if tag not in self.void:
                self.skip.append(tag)
        else:
            self.start(tag, values)

    def handle_endtag(self, tag):
        if self.skip:
            # Closing a hidden ancestor also closes any implied descendants.
            for index in range(len(self.skip) - 1, -1, -1):
                if self.skip[index] == tag:
                    del self.skip[index:]
                    break
        else:
            self.end(tag)


class _HtmlLanguage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.language = None
        self.started = False

    def handle_starttag(self, tag, attrs):
        if self.started:
            return
        self.started = True
        if tag == "html":
            values = dict(attrs)
            self.language = (
                (values.get("lang") or "").strip() or (values.get("xml:lang") or "").strip() or None
            )


def extract_html_lang(html: str) -> str | None:
    """Read the document's language declaration without consulting nested fragments."""
    parser = _HtmlLanguage()
    with suppress(ValueError, AssertionError):
        parser.feed(html[:2 * MAX_DOCUMENT])
    return parser.language


class _Text(_Visible):
    """An inert tokenizer. Never copy attributes, hidden subtrees or media."""

    blocks = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "section", "tr"}

    def __init__(self):
        super().__init__()
        self.parts = []

    def start(self, tag, attrs):
        if tag in self.blocks:
            self.parts.append("\n")

    def end(self, tag):
        if tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


_MIN_TRAILING_PREFIX = 12


def _mask_trailing_endpoint_prefix(text: str, endpoints: Sequence[str]) -> str:
    """Mask a trailing truncated prefix of any known endpoint when parser input was clipped."""
    if not text or not endpoints:
        return text
    best = 0
    text_len = len(text)
    for ep in endpoints:
        if not ep:
            continue
        max_check = min(len(ep) - 1, text_len)
        if max_check < _MIN_TRAILING_PREFIX:
            continue
        scheme_end = ep.find("://")
        min_prefix = max(_MIN_TRAILING_PREFIX, (scheme_end + 4) if scheme_end >= 0 else 0)
        for length in range(max_check, max(best, min_prefix - 1), -1):
            if text.endswith(ep[:length]):
                best = length
                break
    return text[:-best] + ("█" * best) if best else text


def _plain(value, limit: int = MAX_SUMMARY, *, redact_endpoints: Sequence[str] = ()) -> str:
    if not isinstance(value, str):
        return ""
    parse_limit = limit * 8
    truncated_input = len(value) > parse_limit
    parser = _Text()
    # Keep a bounded markup allowance even for a single multi-megabyte field.
    try:
        parser.feed(value[:parse_limit])
        parser.close()
    except (AssertionError, ValueError):
        return ""
    decoded = "".join(parser.parts)
    if redact_endpoints:
        decoded = redact_endpoint_text(decoded, redact_endpoints)
        if truncated_input:
            decoded = _mask_trailing_endpoint_prefix(decoded, redact_endpoints)
    lines = (_squash(line, limit) for line in decoded.splitlines())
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


def _image(attrs: dict, base_url: str) -> dict | None:
    for dimension in ("width", "height"):
        size = str(attrs.get(dimension) or "").strip().lower().removesuffix("px").strip()
        if re.fullmatch(r"0*[01](?:\.0+)?", size):
            return None
    url = _url(attrs.get("src"), base_url)
    if url:
        return {"kind": "image", "url": url, "alt": _squash(attrs.get("alt"), MAX_TITLE)}
    return None


def _encoded_size(value) -> int:
    """Use the same compact UTF-8 representation as persisted feed data."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


class _ReadingScope(_Visible):
    """Measure visible prose before applying the reader's storage limit."""

    def __init__(self, html: str):
        super().__init__()
        self.html = html
        self.line = 1
        self.line_start = 0
        self.prose = 0
        self.anchor = False
        self.starts: dict[str, list[tuple[int, int]]] = {"article": [], "main": [], "body": []}
        self.best: dict[str, tuple[int, int, int]] = {}

    def _offset(self) -> int:
        line, column = self.getpos()
        while self.line < line:
            self.line_start = self.html.index("\n", self.line_start) + 1
            self.line += 1
        return self.line_start + column

    def start(self, tag, attrs):
        if tag == "a":
            self.anchor = True
        elif tag in self.starts:
            self.starts[tag].append((self._offset() + len(self.get_starttag_text()), self.prose))

    def handle_data(self, data):
        if not self.skip and not self.anchor:
            self.prose += len("".join(data.split()))

    def _finish(self, tag, end):
        start, before = self.starts[tag].pop()
        score = self.prose - before
        if score and score > self.best.get(tag, (0,))[0]:
            self.best[tag] = score, start, end

    def end(self, tag):
        if tag == "a":
            self.anchor = False
        elif self.starts.get(tag):
            self._finish(tag, self._offset())

    def selected(self) -> str:
        for tag, stack in self.starts.items():
            while stack:
                self._finish(tag, len(self.html))
        article = self.best.get("article")
        main = self.best.get("main")
        # An enclosing main also counts the article and its surrounding stories.
        if main and article and main[1] <= article[1] <= main[2]:
            match = article
        else:
            match = max(filter(None, (article, main)), default=self.best.get("body"))
        if not match:
            return self.html
        _, start, end = match
        return self.html[start:end]


_MARKS = {
    "strong": "strong", "b": "strong", "em": "em", "i": "em", "code": "code",
    "sub": "sub", "sup": "sup",
}


class _Inline:
    """Normalize whitespace and record marks at the moment text becomes visible."""

    def __init__(self):
        self.parts: list[str] = []
        self.runs: list[dict] = []
        self.length = 0
        self.space = False

    def add(self, data, marks, href, *, verbatim=False):
        if not data:
            return
        data = data.replace("\x00", "").encode("utf-8", "replace").decode()
        if not data:
            return
        if verbatim:
            if not self.length:
                data = data.lstrip("\n")
        else:
            pending = self.space or data[0].isspace()
            self.space = data[-1].isspace()
            data = " ".join(data.split())
            if not data:
                return
            if self.length and pending:
                self.parts.append(" ")
                self.length += 1
        start = self.length
        self.parts.append(data)
        self.length += len(data)
        if not data or (not marks and not href):
            return
        last = self.runs[-1] if self.runs else None
        if (
            last and last.get("href") == href and last["marks"] == marks
            and last["end"] == start
        ):
            last["end"] = self.length
        else:
            run = {"start": start, "end": self.length, "marks": marks}
            if href:
                run["href"] = href
            self.runs.append(run)

    def value(self):
        return "".join(self.parts).rstrip()


class _Blocks(_Visible):
    """Emit inert blocks under one compact JSON budget, including expanded URLs."""

    headings = {f"h{i}": min(4, max(2, i)) for i in range(1, 7)}
    containers = {"blockquote": "quote", "pre": "code", "ol": "list", "ul": "list", "dl": "list"}
    boundaries = _Text.blocks | {"article", "main", "figure", "figcaption", "hr", "body"}
    max_columns = 16
    max_rows = 60

    def __init__(self, base, limit, max_blocks):
        super().__init__()
        self.base = base
        self.remaining = limit
        self.storage = max(MAX_CONTENT, limit) - len(b"[[],[]]")
        self.max_blocks = max(0, min(MAX_READER_BLOCKS, max_blocks))
        self.truncated = False
        self.link_count = 0
        self.blocks: list[dict] = []
        self.images: list[dict] = []
        self.text: list[str] = []
        self.container = ""
        self.inline = _Inline()
        self.styles: dict[str, str] = {}
        self.href = None
        self.items: list[_Inline] = []
        self.in_item = False
        self.figure_start = None
        self.figure_caption = ""
        self.in_caption = False
        self.table: dict | None = None
        self.row: list[str] = []
        self.occupied: list[int] = []
        self.in_row = False
        self.row_span = self.col_span = 1
        self.cell = ""
        self.has_header = False

    def _reserve(self, size: int) -> bool:
        if size > self.remaining or size > self.storage:
            self.truncated = True
            return False
        self.remaining -= size
        self.storage -= size
        return True

    def _store(self, block, text=""):
        if len(self.blocks) >= self.max_blocks:
            self.truncated = True
            return False
        cost = _encoded_size(block) + int(bool(self.blocks))
        if cost > self.storage:
            self.truncated = True
            return False
        self.storage -= cost
        self.blocks.append(block)
        if text:
            self.remaining -= len(text.encode()) + int(bool(self.text))
            self.text.append(text)
        return True

    def add_image(self, attrs, *, inline=False):
        # A repeated illustration still has a position in the article. The opt-in
        # allowlist needs a single copy per URL.
        image = _image(attrs, self.base)
        if not image:
            return
        known = any(stored["url"] == image["url"] for stored in self.images)
        if known and not inline:
            return
        if (
            (not known and len(self.images) >= MAX_IMAGES)
            or (inline and len(self.blocks) >= self.max_blocks)
        ):
            self.truncated = True
            return
        if inline:
            self._flush(continuing=True)
            if len(self.blocks) >= self.max_blocks:
                self.truncated = True
                return
        cost = _encoded_size(image)
        size = 0 if known else cost + int(bool(self.images))
        if inline:
            size += cost + int(bool(self.blocks))
        if self._reserve(size):
            if not known:
                self.images.append(image)
            if inline:
                self.blocks.append(dict(image))

    def reading(self):
        text = "\n".join(self.text)
        return tuple(self.blocks), tuple(self.images), text, _reading_minutes(text), self.truncated

    def _format(self, block, lines):
        """Clip marks against retained text and add legacy labels within the shared limit."""
        links = []
        group = []
        limit = min(MAX_LINKS, MAX_TOTAL_LINKS - self.link_count)
        href_budget = min(self.remaining, self.storage)
        for inline, text in lines:
            runs = []
            line_links = []
            for span in inline.runs:
                if span["start"] >= len(text):
                    break
                run = {**span, "end": min(span["end"], len(text))}
                if href := run.get("href"):
                    # Relative links can expand to a long base URL in every marked run.
                    # Bound the expansion before serializing the block for its exact budget.
                    if len(href) > href_budget:
                        self.truncated = True
                        del run["href"]
                    elif (
                        line_links and line_links[-1]["url"] == href
                        and not text[line_links[-1]["end"]:run["start"]].strip()
                    ):
                        line_links[-1]["end"] = run["end"]
                    elif len(links) + len(line_links) >= limit:
                        self.truncated = True
                        del run["href"]
                    else:
                        line_links.append({"url": href, "start": run["start"], "end": run["end"]})
                    if "href" in run:
                        href_budget -= len(href)
                if run["marks"] or "href" in run:
                    runs.append(run)
            group.append(runs)
            for link in line_links:
                label = text[link["start"]:link["end"]]
                if len(label) > MAX_TITLE:
                    self.truncated = True
                links.append({"url": link["url"], "text": label[:MAX_TITLE]})
        if not any(group):
            return
        changes = {"item_runs": group} if block["kind"] == "list" else {"runs": group[0]}
        if links:
            changes["links"] = links
        size = _encoded_size(changes) - 1  # Replace the opening brace with a comma.
        if self._reserve(size):
            block.update(changes)
            self.link_count += len(links)

    def _add_block(self, kind, value, lines):
        separator = int(bool(self.blocks))
        available = max(0, self.remaining - int(bool(self.text)))
        if len(value.encode()) > available:
            self.truncated = True
            value = value.encode()[:available].decode(errors="ignore").rstrip()

        def make_block(text):
            if kind == "list":
                return {"kind": kind, "items": text.splitlines(), "ordered": self.container == "ol"}
            if kind == "heading":
                return {"kind": kind, "text": text, "level": self.headings[self.container]}
            return {"kind": kind, "text": text}

        if _encoded_size(make_block(value)) + separator > self.storage:
            self.truncated = True
            low, high = 0, len(value)
            while low < high:
                middle = (low + high + 1) // 2
                if _encoded_size(make_block(value[:middle])) + separator <= self.storage:
                    low = middle
                else:
                    high = middle - 1
            value = value[:low].rstrip()
        if not value:
            self.remaining = 0
            return
        block = make_block(value)
        if self._store(block, value):
            self._format(block, zip(lines, block.get("items", [value]), strict=False))

    def _end_item(self, *, continuing=False):
        if self.in_item and self.inline.length:
            if len(self.items) < 30:
                self.items.append(self.inline)
            else:
                self.truncated = True
        self.inline = _Inline()
        if not continuing:
            self.in_item = False
            self.styles.pop("dt", None)
            self.href = None

    def _flush(self, *, continuing=False):
        tag = self.container
        kind = "heading" if tag in self.headings else self.containers.get(tag, "paragraph")
        if kind == "list":
            self._end_item(continuing=continuing)
            lines = self.items
        else:
            lines = [self.inline]
        value = "\n".join(part.value() for part in lines)
        if value:
            self._add_block(kind, value, lines)
        self.inline = _Inline()
        self.items = []
        if not continuing:
            self.container = ""
            self.href = None

    def _span(self, raw, limit):
        value = (raw or "").strip().lstrip("0")
        if not value.isascii() or not value.isdecimal():
            return 1
        if len(value) > len(str(limit)) or int(value) > limit:
            self.truncated = True
            return limit
        return int(value)

    def _finish_cell(self):
        if not self.cell:
            return
        value = self.inline.value()
        if self.cell == "caption":
            self.table["caption"] = value
        else:
            # The cursor passes over cells occupied by earlier rows. A spanned
            # cell contributes text only at its top-left coordinate.
            start = len(self.row)
            while start < self.max_columns and any(self.occupied[start:start + self.col_span]):
                start += 1
            stop = min(start + self.col_span, self.max_columns)
            if stop - start < self.col_span:
                self.truncated = True
            if start < stop:
                self.row.extend([""] * (stop - len(self.row)))
                self.row[start] = value
                for column in range(start, stop):
                    self.occupied[column] = self.row_span
        self.cell = ""
        self.inline = _Inline()

    def _finish_row(self):
        self._finish_cell()
        if not self.in_row:
            return
        self.in_row = False
        # Include trailing occupied slots even when a row has no explicit cells.
        width = max((i + 1 for i, count in enumerate(self.occupied) if count), default=0)
        self.row.extend([""] * (width - len(self.row)))
        self.occupied = [max(0, count - 1) for count in self.occupied]
        if self.row:
            if self.has_header and not self.table["headers"] and not self.table["rows"]:
                self.table["headers"] = self.row
            elif len(self.table["rows"]) < self.max_rows:
                self.table["rows"].append(self.row)
            else:
                self.truncated = True
        self.row = []
        self.has_header = False

    def _finish_table(self):
        self._finish_row()
        table = self.table
        self.table = None
        width = max(map(len, table["rows"]), default=0)
        width = max(width, len(table["headers"]))
        for row in table["rows"]:
            row.extend([""] * (width - len(row)))
        if table["headers"]:
            table["headers"].extend([""] * (width - len(table["headers"])))
        content = [table.get("caption") or "", *table["headers"]]
        while table["rows"] or any(content):
            text = "\n".join(filter(None, [*content, *map(" | ".join, table["rows"])]))
            if (
                _encoded_size(table) + int(bool(self.blocks)) <= self.storage
                and len(text.encode()) + int(bool(self.text)) <= self.remaining
            ):
                self._store(table, text)
                return
            self.truncated = True
            if not table["rows"]:
                break
            table["rows"].pop()

    def _finish_figure(self):
        caption = self.figure_caption
        start = self.figure_start
        self.figure_start = None
        self.figure_caption = ""
        if caption:
            if start is None:
                start = len(self.blocks)
            for image in self.blocks[start:]:
                if image["kind"] == "image":
                    if self._reserve(_encoded_size(caption) + len(b',"caption":')):
                        image["caption"] = caption
                    return
            self._add_block("paragraph", caption, [])

    def start(self, tag, attrs):
        if len(self.blocks) >= self.max_blocks:
            self.truncated = True
            return
        if self.table is not None:
            if tag == "tr":
                self._finish_row()
                self.in_row = True
            elif tag in {"caption", "td", "th"}:
                self._finish_cell()
                self.cell = tag
                if tag != "caption":
                    self.in_row = True
                    self.col_span = self._span(attrs.get("colspan"), self.max_columns)
                    self.row_span = self._span(attrs.get("rowspan"), self.max_rows + 1)
                self.has_header |= tag == "th"
            elif tag in self.boundaries:
                self.inline.add(" ", [], None)
            return
        if tag == "table":
            self._flush()
            self.table = {"kind": "table", "headers": [], "rows": []}
            self.occupied = [0] * self.max_columns
        elif tag == "img":
            self.add_image(attrs, inline=True)
        elif tag == "figure":
            self._flush()
            self.figure_start = len(self.blocks)
        elif tag == "figcaption":
            self._flush()
            self.in_caption = True
        elif self.in_caption:
            if tag in self.boundaries:
                self.inline.add(" ", [], None)
        elif self.container == "pre":
            if tag == "br":
                self.inline.add("\n", [], None, verbatim=True)
        elif tag == "a":
            self.href = _url(attrs.get("href"), self.base)
        elif tag in _MARKS:
            self.styles[tag] = _MARKS[tag]
        elif self.container in {"ul", "ol", "dl"}:
            if tag in {"li", "dt", "dd"}:
                self._end_item()
                self.in_item = True
                if tag == "dt":
                    self.styles[tag] = "strong"
            elif tag in self.boundaries:
                self.inline.add(" ", [], None)
        elif self.container == "blockquote":
            if tag in self.boundaries:
                self.inline.add(" ", [], None)
        elif tag == "p" or tag in self.headings or tag in self.containers:
            self._flush()
            self.container = tag
        elif tag in self.boundaries:
            self._flush()

    def end(self, tag):
        if self.table is not None:
            if tag in {"td", "th", "caption"}:
                self._finish_cell()
            elif tag == "tr":
                self._finish_row()
            elif tag == "table":
                self._finish_table()
        elif tag == "figcaption":
            self.in_caption = False
            self.figure_caption = self.inline.value()
            self.inline = _Inline()
        elif tag == "figure":
            self._flush()
            self._finish_figure()
        elif tag == "a":
            self.href = None
        elif tag == self.container or (
            self.container in {"", "p"} and tag in self.boundaries
        ):
            self._flush()
        elif tag in {"li", "dt", "dd"} and self.container in {"ul", "ol", "dl"}:
            self._end_item()
        else:
            self.styles.pop(tag, None)

    def handle_data(self, data):
        if self.skip or (self.table is not None and not self.cell):
            return
        if self.remaining <= 0 or len(self.blocks) >= self.max_blocks:
            self.truncated |= bool(data.strip())
            return
        marks = list(dict.fromkeys(self.styles.values()))
        self.inline.add(data, marks, self.href, verbatim=self.container == "pre")

    def finish(self):
        if self.table is not None:
            self._finish_table()
        self._flush()
        if self.figure_start is not None or self.figure_caption:
            self._finish_figure()


def extract_structured_blocks(
    html: str, base_url: str, *, max_chars: int = MAX_CONTENT,
) -> tuple[tuple[dict, ...], tuple[dict, ...], str, int | None]:
    """Return blocks, opt-in images, their plain reading text and estimated minutes."""
    blocks, images, text, minutes, _ = extract_structured_blocks_ex(
        html, base_url, max_chars=max_chars,
    )
    return blocks, images, text, minutes


def extract_structured_blocks_ex(
    html: str, base_url: str, *, max_chars: int = MAX_CONTENT, max_blocks: int = MAX_BLOCKS,
) -> tuple[tuple[dict, ...], tuple[dict, ...], str, int | None, bool]:
    """Include whether markup, prose or metadata was omitted by a parser limit."""
    return _parse_blocks(html, base_url, max_chars, max_blocks).reading()


def _parse_blocks(
    html: str, base_url: str, max_chars: int = MAX_CONTENT, max_blocks: int = MAX_BLOCKS,
) -> _Blocks:
    limit = max(0, min(MAX_READER_CONTENT, max_chars))
    parser = _Blocks(base_url, limit, max_blocks)
    # Find the reading within the public fetch limit before applying its markup
    # allowance. Ordinary feed fragments skip this extra tokenization pass.
    scan_limit = 2 * MAX_DOCUMENT
    parser.truncated = len(html) > scan_limit
    html = html[:scan_limit]
    if re.search(r"<(?:article|main|body)[\s/>]", html, re.IGNORECASE):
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
    parser.finish()
    return parser


def _local(node: ET.Element) -> str:
    return node.tag.rpartition("}")[2]


def _jats_markup(node: ET.Element, level=1) -> Iterator[str]:
    """Map the JATS vocabulary to the shared tokenizer without copying arbitrary attributes."""
    name = _local(node)
    if name in {"permissions", "graphic", "inline-graphic"}:
        return
    if name in {"inline-formula", "disp-formula", "alternatives"}:
        # Alternatives encode the same expression. Prefer TeX, then a single
        # MathML rendering, then the visible text supplied by the publisher.
        tex = _text(node, ".//{*}tex-math")
        math = node.find(".//{*}math")
        if tex:
            value = tex
        elif math is not None:
            # MathML semantics gives the rendered expression first, followed by
            # annotations that may simply repeat it in other encodings.
            expression = math.find(".//{*}semantics/*")
            if expression is None:
                expression = math
            value = "".join(t for t in expression.itertext() if not t.isspace()).strip()
        else:
            value = "".join(node.itertext()).strip()
        if value:
            yield f"<p>{escape(value)}</p>" if name == "disp-formula" else escape(value)
        return
    if name in {"fig", "table-wrap"}:
        caption = _text(node, "{*}caption") or _text(node, "{*}label")
        if name == "table-wrap" and (table := node.find(".//{*}table")) is not None:
            yield "<table>"
            if caption and table.find("{*}caption") is None:
                yield f"<caption>{escape(caption)}</caption>"
            for child in table:
                yield from _jats_markup(child, level)
            yield "</table>"
        elif caption:
            yield f"<p>{escape(caption)}</p>"
        if name == "table-wrap":
            for foot in node.iterfind("{*}table-wrap-foot"):
                yield from _jats_markup(foot, level)
        return
    tags = {
        "abstract": "section", "sec": "section", "title": f"h{min(4, level + 1)}",
        "p": "p", "list-item": "li", "bold": "strong", "italic": "em", "monospace": "code",
        "disp-quote": "blockquote", "break": "br", "code": "pre",
        "table-wrap-foot": "section", "fn": "div",
    }
    tag = tags.get(name, "")
    if name == "list":
        tag = "ol" if node.get("list-type") in {"order", "ordered", "alpha-lower"} else "ul"
    elif name in {"table", "thead", "tbody", "tr", "td", "th", "caption", "sub", "sup"}:
        tag = name
    elif name == "ext-link":
        tag = "a"
    if tag:
        href = node.get("{http://www.w3.org/1999/xlink}href") or ""
        if tag == "a":
            yield f'<a href="{escape(href)}">'
        elif tag in {"td", "th"}:
            spans = "".join(
                f' {key}="{escape(node.attrib[key])}"' for key in ("rowspan", "colspan")
                if key in node.attrib
            )
            yield f"<{tag}{spans}>"
        else:
            yield f"<{tag}>"
    yield escape(node.text or "")
    for child in node:
        yield from _jats_markup(child, level + int(name == "sec"))
        yield escape(child.tail or "")
    if tag:
        yield f"</{tag}>"


@dataclass(frozen=True, slots=True)
class JatsDocument:
    blocks: tuple[dict, ...]
    images: tuple[dict, ...]
    text: str
    reading_minutes: int | None
    truncated: bool
    title: str
    authors: tuple[str, ...]
    pmcid: str | None
    language: str | None
    has_body: bool


def _declared_pmcid(meta: ET.Element) -> str | None:
    for node in meta.iterfind("{*}article-id"):
        if node.get("pub-id-type", "").casefold() not in {"pmc", "pmcid"}:
            continue
        value = (node.text or "").strip().upper()
        if value.isascii() and value.isdecimal():
            value = "PMC" + value
        if len(value) <= 64 and _PMCID.fullmatch(value):
            return value
    return None


def extract_jats_document(
    xml_bytes: bytes, base_url: str, *, max_chars: int = MAX_READER_CONTENT,
    max_blocks: int = MAX_READER_BLOCKS,
) -> JatsDocument:
    """Read inert JATS article metadata and prose through the same bounded block writer."""
    root = _xml(xml_bytes, allow_external_doctype_root="article")
    if _local(root) != "article":
        raise ValueError("Expected a JATS article.")
    meta = root.find("{*}front/{*}article-meta")
    if meta is None:
        meta = root
    title = _squash(_text(meta, "{*}title-group/{*}article-title"), MAX_TITLE)
    authors = []
    for author in meta.iterfind("{*}contrib-group/{*}contrib"):
        if author.get("contrib-type", "author") != "author":
            continue
        name = author.find("{*}name")
        if name is None:
            raw = _text(author, "{*}collab") or _text(author, "{*}string-name")
        else:
            raw = " ".join(_text(name, "{*}" + key) for key in ("given-names", "surname"))
        if label := _squash(raw, 240):
            authors.append(label)
    limit = max(0, min(MAX_READER_CONTENT, max_chars))
    parser = _Blocks(base_url, limit, max_blocks)
    # Abstract and body share one markup and storage budget. Track the boundary
    # in emitted blocks so a missing, empty or fully clipped body cannot pass.
    markup_left = limit * 8
    body_start = None
    language = root.get(XML_LANG) or meta.get(XML_LANG)
    for section in chain(meta.iterfind("{*}abstract"), root.iterfind("{*}body")):
        if _local(section) == "body":
            if body_start is None:
                body_start = len(parser.blocks)
            language = section.get(XML_LANG) or language
        for part in _jats_markup(section):
            parser.feed(part[:markup_left])
            markup_left -= len(part)
            if markup_left < 0:
                parser.truncated = True
                break
        if markup_left < 0:
            break
        parser.finish()
    parser.close()
    parser.finish()
    blocks, images, text, minutes, truncated = parser.reading()
    has_body = body_start is not None and any(
        block["kind"] != "heading" and (
            block.get("text") or block.get("items") or any(map(any, block.get("rows", ())))
        )
        for block in blocks[body_start:]
    )
    return JatsDocument(
        blocks, images, text, minutes, truncated, title, tuple(authors), _declared_pmcid(meta),
        language, has_body,
    )


def extract_jats_blocks(
    xml_bytes: bytes, base_url: str, *, max_chars: int = MAX_READER_CONTENT,
    max_blocks: int = MAX_READER_BLOCKS,
):
    """Keep the seven-field block API for callers that only need the reading and byline."""
    doc = extract_jats_document(xml_bytes, base_url, max_chars=max_chars, max_blocks=max_blocks)
    return (
        doc.blocks, doc.images, doc.text, doc.reading_minutes,
        doc.truncated, doc.title, doc.authors,
    )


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


def _metadata_text(
    value, limit: int, access_key: str | None, *, redact_endpoints: Sequence[str] = (),
) -> str:
    """Check the complete field, including text joined across markup, before clipping."""
    if access_key:
        value = _bridge_text(value, access_key)
    return _squash(_plain(value, limit, redact_endpoints=redact_endpoints), limit)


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


# A field may spend at most one complete reader document on URL candidates,
# including overlaps from nested links and decoded forms. Each individual URL
# also has to fit the web capture limit.
_URL_SCAN_BUDGET = MAX_READER_CONTENT
_URL_START = re.compile(r"https?://", re.IGNORECASE)
_URL_STOP = re.compile(r"""[\s<>"',;)\]}。，；：、！？）】》」』]""")
_URL_SEGMENT = re.compile(r"""[^/?#\s<>"',;)\]}]+""")


def _url_candidates(value: str) -> Iterator[str | None]:
    """Stream bounded spans. None means a field cannot be safely projected."""
    from gunther.feed_pack import _string_variants

    if len(value) > _URL_SCAN_BUDGET:
        yield None
        return
    remaining = _URL_SCAN_BUDGET
    def variants():
        # Decode a path component before the surrounding path. Otherwise a
        # following slash becomes part of the embedded request's query value.
        if "%" in value and "/" in value:
            for part in _URL_SEGMENT.finditer(value):
                if value.find("%", part.start(), part.end()) >= 0:
                    if part.end() - part.start() > min(remaining, MAX_WEB_URL_LENGTH):
                        yield None
                        return
                    yield from _string_variants(part.group())
        yield from _string_variants(value)

    for variant in variants():
        if variant is None:
            yield None
            return
        # A complete URL (including a decoded path segment) can itself contain
        # prose delimiters. Still bound that candidate before parsing it.
        if (
            len(variant) <= MAX_WEB_URL_LENGTH
            and _URL_START.match(variant) and _URL_STOP.search(variant)
        ):
            remaining -= len(variant)
            if remaining < 0:
                yield None
                return
            yield variant
        for match in _URL_START.finditer(variant):
            start = match.start()
            bound = start + min(remaining, MAX_WEB_URL_LENGTH)
            # Keep the closing bracket of an IPv6 authority.
            begin = match.end()
            if variant.startswith("[", begin):
                close = variant.find("]", begin, bound + 1)
                if close >= 0:
                    begin = close + 1
            stop = _URL_STOP.search(variant, begin, bound + 1)
            end = stop.start() if stop else len(variant)
            if end > bound:
                yield None
                return
            # Charge every span, including alternative endings, before slicing.
            trimmed = end
            while trimmed > start and variant[trimmed - 1] in ".:!?":
                trimmed -= 1
            amp = variant.find("&", start, trimmed)
            for finish in dict.fromkeys((end, trimmed, amp)):
                if finish < 0:
                    continue
                remaining -= finish - start
                if remaining < 0:
                    yield None
                    return
                yield variant[start:finish]


def _endpoint_identity(value: str) -> tuple[str, str] | None:
    """Fingerprint the request and its ordered query components, ignoring fragments."""
    with suppress(WebCaptureValidationError, ValueError):
        value = normalize_web_url(value).url
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    location = f"{parts.scheme}://{parts.netloc.lower()}{parts.path or '/'}"
    key = sha256(location.encode()).hexdigest()
    # Keep component boundaries so an extended query still matches after retirement.
    query = "&".join(
        sha256(f"{key}?{part}".encode()).hexdigest() for part in parts.query.split("&")
    ) if parts.query else ""
    return key, query


def _mount_hashes(endpoint) -> Iterator[str]:
    """Hash the origin and each complete ancestor of a canonical bridge path."""
    scheme, host, port, path = endpoint
    digest = sha256(f"{scheme}://{host}:{port}".encode())
    yield digest.hexdigest()
    for segment in path.split("/")[1:]:
        digest.update(b"/" + segment.encode())
        yield digest.hexdigest()


class EndpointMatcher:
    """Compile endpoint identities once for a projected or retired set of URLs."""

    def __init__(self, endpoints=(), *, bridges=(), suppressed=()):
        from gunther.feed_pack import _canonical_endpoint

        urls = sorted({url for url in endpoints if url}, key=len, reverse=True)
        self.literal = re.compile("|".join(map(re.escape, urls))) if urls else None
        self.requests: dict[str, set[str]] = {}
        self.mounts: set[str] = set()
        for url in urls:
            if identity := _endpoint_identity(url):
                self.requests.setdefault(identity[0], set()).add(identity[1])
        for bridge in bridges:
            if bridge and (endpoint := _canonical_endpoint(bridge)):
                scheme, host, port, path = endpoint
                self.mounts.add(sha256(f"{scheme}://{host}:{port}{path}".encode()).hexdigest())
        for fingerprint in suppressed:
            if isinstance(fingerprint, str):
                key, sep, query = fingerprint.partition(":")
                if sep:
                    self.requests.setdefault(key, set()).add(query)
                else:
                    self.mounts.add(key)

    def __bool__(self):
        return bool(self.requests or self.mounts or self.literal)

    def fingerprints(self) -> set[str]:
        return self.mounts | {
            f"{key}:{query}" for key, queries in self.requests.items() for query in queries
        }

    def _matches(self, url: str) -> bool:
        if self.mounts:
            from gunther.feed_pack import _canonical_endpoint

            endpoint = _canonical_endpoint(url)
            if endpoint and not self.mounts.isdisjoint(_mount_hashes(endpoint)):
                return True
        if self.requests and (identity := _endpoint_identity(url)):
            key, query = identity
            return any(
                query == blocked or (blocked and f"&{blocked}&" in f"&{query}&")
                for blocked in self.requests.get(key, ())
            )
        return False

    def exposes(self, value: str, *, public_only=False) -> bool:
        if not _may_contain_url(value):
            return False
        for url in _url_candidates(value):
            if url is None or self._matches(url) or (public_only and not _url(url)):
                return True
        return False

    def redact(self, value: str, *, public_only=False) -> str:
        if not _may_contain_url(value):
            return value
        if len(value) > _URL_SCAN_BUDGET:
            return ""
        if self.literal:
            # An encoded credential could survive masking a shorter literal prefix.
            if "%" in value and self.exposes(value):
                return ""
            value = self.literal.sub(lambda match: "█" * len(match[0]), value)
        return "" if self.exposes(value, public_only=public_only) else value


def _may_contain_url(value) -> bool:
    return isinstance(value, str) and ("://" in value or "%" in value or "&" in value)


def url_exposes_endpoint(value: str | None, endpoints: Iterable[str] | EndpointMatcher) -> bool:
    """Match complete requests and nested URLs without blocking ordinary child paths."""
    if not endpoints or not _may_contain_url(value):
        return False
    matcher = endpoints if isinstance(endpoints, EndpointMatcher) else EndpointMatcher(endpoints)
    return matcher.exposes(value)


def redact_endpoint_text(text: str | None, endpoints: Iterable[str] | EndpointMatcher) -> str:
    if not endpoints or not _may_contain_url(text):
        return text or ""
    matcher = endpoints if isinstance(endpoints, EndpointMatcher) else EndpointMatcher(endpoints)
    return matcher.redact(text)


def clear_withheld_runs(block: dict) -> dict:
    """Inline offsets are valid only while their corresponding text survives."""
    if block.get("runs") and not block.get("text"):
        block.pop("runs")
    for key in ("item_runs", "itemRuns"):
        if block.get(key) and isinstance(block.get("items"), list):
            block[key] = [
                runs if text else [] for text, runs in zip(block["items"], block[key], strict=False)
            ]
    return block


def _redact_block_text(block: dict, endpoints: Sequence[str]) -> dict:
    """Redact visible text fields inside an already-parsed block without mutating URLs."""
    if not endpoints:
        return block
    out = dict(block)
    if isinstance(out.get("text"), str):
        out["text"] = redact_endpoint_text(out["text"], endpoints)
    if isinstance(out.get("caption"), str):
        out["caption"] = redact_endpoint_text(out["caption"], endpoints)
    if isinstance(out.get("items"), list):
        out["items"] = [
            redact_endpoint_text(v, endpoints) if isinstance(v, str) else v
            for v in out["items"]
        ]
    if isinstance(out.get("headers"), list):
        out["headers"] = [
            redact_endpoint_text(v, endpoints) if isinstance(v, str) else v
            for v in out["headers"]
        ]
    if isinstance(out.get("rows"), list):
        out["rows"] = [
            [redact_endpoint_text(cell, endpoints) if isinstance(cell, str) else cell for cell in r]
            if isinstance(r, list) else r
            for r in out["rows"]
        ]
    if isinstance(out.get("links"), list):
        out["links"] = [
            {**lnk, "text": redact_endpoint_text(lnk["text"], endpoints)}
            if isinstance(lnk, dict) and isinstance(lnk.get("text"), str) else lnk
            for lnk in out["links"]
        ]
    return clear_withheld_runs(out)


def _endpoint_variants(*urls: str | None) -> tuple[str, ...]:
    variants: set[str] = set()
    for url in urls:
        if not url:
            continue
        base = url.partition("#")[0]
        if base:
            variants.add(base)
            if normalized := _url(base):
                variants.add(normalized)
    return tuple(sorted(variants, key=len, reverse=True))


def _entry(
    url, *, title, guid="", summary="", authors=(), date="", identifiers=(),
    venue=None, pdf_url=None, categories=(), content="", base="", attachments=(), access_key=None,
    depth=None, language=None, metadata=None, redact_endpoints: Sequence[str] = (),
) -> FeedEntry | None:
    if not url:
        return None
    if redact_endpoints:
        date = redact_endpoint_text(date, redact_endpoints) if isinstance(date, str) else date
        categories = tuple(
            redact_endpoint_text(c, redact_endpoints) if isinstance(c, str) else c
            for c in categories
        )
    raw_date = _squash(date, 160)
    names = tuple(filter(None, (
        _metadata_text(a, 240, access_key, redact_endpoints=redact_endpoints) for a in authors
    )))
    tags = list(dict.fromkeys(filter(None, (_squash(c, 160) for c in categories))))
    keys = normalize_feed_identifiers(
        [url, pdf_url] if pdf_url else [url],
        [v.strip() for v in identifiers if isinstance(v, str) and 0 < len(v) <= 4096],
    )
    local_id = guid.strip() if isinstance(guid, str) else ""
    if depth in {"snippet", "link"}:
        body = ""
    else:
        body = content if isinstance(content, str) and content else escape(summary)
    # Parse HTML intact so href/src attributes stay valid URLs for URL-aware filtering.
    body_truncated = len(body) > MAX_CONTENT * 8
    reading = _parse_blocks(body, base or url)
    media = _attachments(attachments, reading, access_key)
    blocks, images, text, minutes, truncated = reading.reading()
    if redact_endpoints:
        blocks = tuple(_redact_block_text(block, redact_endpoints) for block in blocks)
        text = redact_endpoint_text(text, redact_endpoints)
        if (truncated or body_truncated) and text:
            text = _mask_trailing_endpoint_prefix(text, redact_endpoints)
            if blocks and isinstance(blocks[-1].get("text"), str):
                blocks = (
                    *blocks[:-1],
                    {
                        **blocks[-1],
                        "text": _mask_trailing_endpoint_prefix(
                            blocks[-1]["text"], redact_endpoints,
                        ),
                    },
                )
        summary_text = redact_endpoint_text(summary or text, redact_endpoints)
        if (truncated or body_truncated) and not summary:
            summary_text = _mask_trailing_endpoint_prefix(summary_text, redact_endpoints)
    else:
        summary_text = summary or text
    extra = dict(metadata or {})
    if tags:
        extra["categories"] = tags
    # Multiple prose units or a sustained paragraph with structure distinguish
    # a readable body from the short summaries in syndication feeds.
    if depth is None:
        prose = sum(bool(b.get("text") or b.get("items") or b.get("rows")) for b in blocks)
        structured = any(b["kind"] != "paragraph" or b.get("runs") for b in blocks)
        if prose >= 2 or (len(text) >= 600 and structured):
            depth = "body"
        else:
            depth = "summary" if text or summary else "link"
    if truncated:
        extra["truncated"] = True
    return FeedEntry(
        guid=local_id or url,
        url=url, pdf_url=pdf_url,
        title=_squash(
            _plain(title, MAX_TITLE, redact_endpoints=redact_endpoints), MAX_TITLE,
        ) or url,
        summary=summary_text[:MAX_SUMMARY], authors=names,
        identifiers=tuple(key for key in keys if not key.startswith("url:")) + (
            ("pmcid:" + extra["pmcid"],) if extra.get("pmcid") else ()
        ),
        venue=_metadata_text(
            venue, MAX_TITLE, access_key, redact_endpoints=redact_endpoints,
        ) or None,
        published_at=_date(raw_date) if raw_date else None, published_text=raw_date or None,
        extra=extra,
        blocks=blocks, images=images, media=media, reading_minutes=minutes,
        depth=depth,
        language=normalize_language_code(language) if isinstance(language, str) else None,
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


def _content(
    node: ET.Element, path: str, *, access_key=None, redact_endpoints: Sequence[str] = (),
) -> str:
    found = node.find(path)
    if found is None or _Visible.is_hidden("", found.attrib):
        return ""
    if not len(found):
        return _plain(found.text, redact_endpoints=redact_endpoints)
    # Preserve block separation and suppress active elements in inline XHTML too.
    def visible(part):
        tag = part.tag.rpartition("}")[2].casefold()
        if part is not found and _Visible.is_hidden(tag, part.attrib):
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
    return _plain(
        _bridge_text(text, access_key) if access_key else text,
        redact_endpoints=redact_endpoints,
    )


def _markup(item, base, *paths, access_key=None):
    """Use rich content when present, preserving the separate publisher summary."""
    def xhtml(node):
        tag = _local(node).lower()
        if _Visible.is_hidden(tag, node.attrib):
            return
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
        if node is None or _Visible.is_hidden(_local(node).lower(), node.attrib):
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

_ACADEMIC = ("doi:", "arxiv:", "pmid:", "pmcid:")
_PMCID = re.compile(r"PMC[0-9]+")


def pmc_fulltext_url(identifiers: Sequence[str], extra: Mapping[str, Any]) -> str | None:
    raw = extra.get("pmcid")
    candidates = (v[6:] for v in identifiers if isinstance(v, str) and v.startswith("pmcid:"))
    for value in chain((raw,), candidates):
        if isinstance(value, str) and len(value) <= 64 and _PMCID.fullmatch(value):
            return f"https://www.ebi.ac.uk/europepmc/webservices/rest/{value}/fullTextXML"
    return None


def arxiv_html_url(identifiers: Sequence[str], extra: Mapping[str, Any]) -> str | None:
    version = extra.get("arxivVersion")
    for key in identifiers:
        if (
            not isinstance(key, str) or not key.startswith("arxiv:")
            or len(key) > MAX_WEB_URL_LENGTH
        ):
            continue
        value = key[6:]
        if match := ARXIV_NUMBER.fullmatch(value):
            if (
                isinstance(version, str) and len(version) <= MAX_WEB_URL_LENGTH
                and (updated := ARXIV_NUMBER.fullmatch(version))
                and updated["work"].casefold() == match["work"].casefold()
            ):
                value = version
            return f"https://arxiv.org/html/{value}"
    return None


_INTERSTITIAL_HOSTS: dict[str, str] = {
    "news.google.com": "Links resolve to an interstitial wrapper rather than the article.",
}


def is_interstitial_url(url: str) -> bool:
    """Return True when a URL points to a known non-article interstitial host."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        host = (urlsplit(url).hostname or "").rstrip(".").casefold()
    except ValueError:
        return False
    return host in _INTERSTITIAL_HOSTS


def reader_capability_for(
    url: str, identifiers: Sequence[str], extra: Mapping[str, Any],
) -> Literal["none", "web", "arxiv_html", "pmc_jats"]:
    if pmc_fulltext_url(identifiers, extra):
        return "pmc_jats"
    if arxiv_html_url(identifiers, extra):
        return "arxiv_html"
    if is_interstitial_url(url):
        return "none"
    return "web" if _url(url) else "none"


def infer_category(
    adapter: str, *, url: str = "", media: Sequence[dict] = (),
    identifiers: Sequence[str] = (), route: str = "",
) -> str:
    """Use structured feed data. Keep URL and route arguments for existing callers."""
    if adapter in {"arxiv", "pubmed", "europe_pmc", "openalex"}:
        return "papers"
    if adapter == "sec_edgar":
        return "releases"
    if adapter in {"web_watch", "google_news"}:
        return "news"
    if adapter == "trending":
        return "trending"
    if media:
        return "media"
    if sum(key.casefold().startswith(_ACADEMIC) for key in identifiers) * 2 > len(identifiers):
        return "papers"
    return "articles"


def filter_block_resources(
    blocks: Iterable[dict], keep: Callable[[dict], bool],
) -> tuple[dict, ...]:
    """Apply the same resource predicate to stored links, runs, lists and images."""
    def clean_runs(runs):
        cleaned = []
        for run in runs:
            href = run.get("href")
            if href and not keep({"url": href}):
                if not run.get("marks"):
                    continue
                run = {k: v for k, v in run.items() if k != "href"}
            cleaned.append(run)
        return cleaned

    result = []
    for block in blocks:
        if block.get("kind") == "image" and not keep(block):
            continue
        current = dict(block)
        if block.get("links"):
            current["links"] = list(filter(keep, block["links"]))
        if block.get("runs"):
            current["runs"] = clean_runs(block["runs"])
        for field_name in ("item_runs", "itemRuns"):
            if block.get(field_name):
                current[field_name] = [clean_runs(runs) for runs in block[field_name]]
        result.append(current)
    return tuple(result)


def _filter_resources(entry: FeedEntry, keep) -> FeedEntry:
    """Remove private targets while preserving the surrounding text and safe links."""
    blocks = filter_block_resources(entry.blocks, keep)
    images = tuple(filter(keep, entry.images))
    media = tuple(filter(keep, entry.media))
    pdf_url = entry.pdf_url if entry.pdf_url and keep({"url": entry.pdf_url}) else None
    if (blocks, images, media, pdf_url) == (entry.blocks, entry.images, entry.media, entry.pdf_url):
        return entry
    return replace(entry, blocks=blocks, images=images, media=media, pdf_url=pdf_url)


def _resolved(result, adapter, config, method, *, category=None):
    # Both the original endpoint and a transient redirect can carry private tokens.
    # Use URL-aware matching so child paths of public listings (e.g. /archive/ ->
    # /archive/dispatch) stay intact while exact, query-extended, or embedded URLs are dropped.
    endpoints = EndpointMatcher(_endpoint_variants(config.get("url"), result.final_url))
    if endpoints:
        def keep(resource):
            return not url_exposes_endpoint(resource.get("url"), endpoints)

        entries = tuple(
            _filter_resources(entry, keep)
            for entry in result.entries
            if not url_exposes_endpoint(entry.url, endpoints)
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
                date=item.get("datePublished"), depth="link",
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
                self.articles.setdefault(
                    self.anchor, _entry(self.anchor, title=label, depth="link"),
                )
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


def _arxiv_number(guid: str) -> str | None:
    if len(guid) > MAX_WEB_URL_LENGTH:
        return None
    raw = guid.partition(":")[2] if guid.lower().startswith("arxiv:") else guid
    if ARXIV_NUMBER.fullmatch(raw):
        return raw
    return arxiv_resolver_number(link) if (link := _url(guid)) else None


def _atom(root, final, access_key=None, *, redact_endpoints: Sequence[str] = ()):
    base = _base(final, root)
    read = partial(_content, access_key=access_key, redact_endpoints=redact_endpoints)

    def decode(item):
        guid = _text(item, ATOM + "id")
        entry_base = _base(base, item)
        url = _atom_link(item, entry_base) or _url(guid)
        metadata = {}
        if paper := _arxiv_number(guid) or _arxiv_number(url or ""):
            url = url or f"https://arxiv.org/abs/{paper}"
            metadata["arxivVersion"] = paper
            if updated := _text(item, ATOM + "updated"):
                metadata["updatedAt"] = updated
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
            identifiers=chain((guid,), _explicit(item)), metadata=metadata,
            language=item.get(XML_LANG) or root.get(XML_LANG),
            depth="abstract" if paper else None,
            redact_endpoints=redact_endpoints,
        )

    feed_title = redact_endpoint_text(read(root, ATOM + "title"), redact_endpoints)
    return _entries(
        root.iterfind(ATOM + "entry"), decode,
        title=_squash(feed_title, 160),
        site_url=_atom_link(root, base),
    )


def _rdf(root, channel, final, access_key=None, *, redact_endpoints: Sequence[str] = ()):
    """RSS 1.0 items are siblings of the channel, identified by rdf:about."""
    root_base = _base(final, root)
    base = _base(root_base, channel)
    read = partial(_content, access_key=access_key, redact_endpoints=redact_endpoints)

    def subject(node, attribute, parent):
        reference = node.get(RDF + attribute, node.get(attribute))
        if reference is None:
            return None
        # RDF joins use the full IRI, including fragments that HTTP requests omit.
        try:
            value = urljoin(_base(parent, node), reference.strip())
        except ValueError:
            return None
        return value if 0 < len(value) <= MAX_WEB_URL_LENGTH else None

    def ordered_items():
        items = root.iterfind(RSS1 + "item")
        listing = channel.find(RSS1 + "items")
        sequence = listing.find(RDF + "Seq") if listing is not None else None
        if sequence is None:
            for item in items:
                yield subject(item, "about", root_base), item
            return
        by_subject = {}
        for item in items:
            if key := subject(item, "about", root_base):
                by_subject.setdefault(key, item)
        sequence_base = _base(_base(base, listing), sequence)
        for member in sequence.iterfind(RDF + "li"):
            key = subject(member, "resource", sequence_base)
            yield key, by_subject.get(key)

    def decode(pair):
        about, item = pair
        if item is None:
            return None
        entry_base = _base(root_base, item)
        link = item.find(RSS1 + "link")
        link_base = _base(entry_base, link) if link is not None else entry_base
        url = _url(_text(item, RSS1 + "link"), link_base) or _url(about)
        content, source = _markup(
            item, entry_base, CONTENT, RSS1 + "description", access_key=access_key,
        )
        # PRISM's namespace version varies between publishers.
        prism = {
            _local(child): "".join(child.itertext()).strip() for child in item
            if child.tag.startswith("{http://prismstandard.org/namespaces/basic/")
        }
        # A DOI can arrive as a bare value or as a resolver URL in prism:url.
        identifiers = list(_explicit(item))
        if resolver := _url(prism.get("url"), entry_base):
            identifiers.extend(normalize_feed_identifiers([resolver], ()))
        return _entry(
            url or _url(prism.get("url"), entry_base), guid=about,
            title=read(item, RSS1 + "title"), access_key=access_key,
            summary=read(item, RSS1 + "description") or read(item, CONTENT),
            content=content, base=source, attachments=_xml_attachments(item, entry_base),
            date=_text(item, DC + "date") or prism.get("publicationDate"),
            authors=("".join(a.itertext()) for a in item.findall(DC + "creator")),
            venue=_text(item, DC + "publisher") or prism.get("publicationName"),
            identifiers=identifiers,
            language=_text(item, DC + "language") or _text(channel, DC + "language"),
            redact_endpoints=redact_endpoints,
        )

    channel_title = redact_endpoint_text(read(channel, RSS1 + "title"), redact_endpoints)
    return _entries(
        ordered_items(), decode, title=_squash(channel_title, 160),
        site_url=_url(_text(channel, RSS1 + "link"), base),
    )


def _rss(root, channel, final, access_key=None, *, redact_endpoints: Sequence[str] = ()):
    base = _base(_base(final, root), channel)
    read = partial(_content, access_key=access_key, redact_endpoints=redact_endpoints)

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
            venue=(
                _text(item, DC + "publisher")
                or _text(item, "{*}publicationName")
                or _text(item, "source")
            ),
            language=_text(item, DC + "language") or _text(channel, "language"),
            identifiers=_explicit(item),
            redact_endpoints=redact_endpoints,
        )

    channel_title = redact_endpoint_text(read(channel, "title"), redact_endpoints)
    return _entries(
        channel.iterfind("item"), decode, title=_squash(channel_title, 160),
        site_url=_url(_text(channel, "link"), base),
    )


def _json_feed(body, final, *, bridge=False, access_key=None, redact_endpoints: Sequence[str] = ()):
    data = _json(body)
    version = data.get("version")
    raw_title = data.get("title")
    home = data.get("home_page_url") or (data.get("link") if bridge else None)
    if access_key:
        raw_title = _bridge_text(raw_title, access_key)
        if _reflects_key(home, access_key):
            home = None
    title = _squash(_plain(raw_title, 160, redact_endpoints=redact_endpoints), 160)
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
        plain = _plain(raw_text, MAX_CONTENT, redact_endpoints=redact_endpoints)
        return _entry(
            url, guid=guid, title=raw_title, access_key=access_key,
            summary=plain or _plain(html, redact_endpoints=redact_endpoints),
            content=html or escape(plain), base=url,
            attachments=(
                resource for resource in resources
                if not access_key or not _reflects_key(resource, access_key)
            ),
            authors=(a.get("name") for a in authors if isinstance(a, dict))
            if isinstance(authors, list) else (),
            date=item.get("date_published"), identifiers=[guid],
            language=item.get("language") or data.get("language"),
            redact_endpoints=redact_endpoints,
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


def _decode_feed(
    body: bytes, final: str, *, bridge=False, access_key=None, redact_endpoints: Sequence[str] = (),
) -> FetchResult:
    # The decoder, not a publisher's possibly incorrect Content-Type, owns the format.
    if re.match(rb"(?:\xef\xbb\xbf)?\s*\{", body):
        return _json_feed(
            body, final, bridge=bridge, access_key=access_key, redact_endpoints=redact_endpoints,
        )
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
        return _atom(root, final, access_key, redact_endpoints=redact_endpoints)
    if root.tag == RDF + "RDF" and (channel := root.find(RSS1 + "channel")) is not None:
        return _rdf(root, channel, final, access_key, redact_endpoints=redact_endpoints)
    if root.tag == "rss" and (channel := root.find("channel")) is not None:
        return _rss(root, channel, final, access_key, redact_endpoints=redact_endpoints)
    raise ValueError("Expected RSS 1.0/2.0, Atom 1.0 or a JSON Feed.")


def _syndication(response, final, requested, *, method="direct", category=None):
    endpoints = _endpoint_variants(requested, final)
    decoded = _decode_feed(response.body, final, redact_endpoints=endpoints)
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
        url, title=title, depth="link",
        date=_text(node, _NEWS + "news/" + _NEWS + "publication_date"),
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
        self.fetcher = fetcher or PinnedHttpFetcher(use_system_proxy=False)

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
    effective_rev = http.bridge_rev if bridge_rev is None else bridge_rev
    return BridgeHttp(
        http.bridge, policy=http.policy, fetcher=http.fetcher, bridge_rev=effective_rev,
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


def bridge_lock() -> RLock:
    """Serialize bridge settings updates with atomic (config, revision) snapshots."""
    return _radar_lock


def snapshot_bridge(getter):
    """Read live bridge config and revision atomically under one lock."""
    with _radar_lock:
        return getter(), _bridge_revision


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
        bridge_rev = http.bridge_rev if http.bridge_rev is not None else get_bridge_revision()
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
    bridge_rev = http.bridge_rev if http.bridge_rev is not None else get_bridge_revision()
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
        entries = tuple(replace(e, depth="abstract") for e in result.entries)
        label = config["query"] or ", ".join(config["categories"])
        return _resolved(
            replace(result, title="arXiv · " + label[:140], entries=entries),
            "arxiv", config, "arxiv",
        )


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
        text = _plain("".join(section.itertext()), MAX_CONTENT)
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
    pmcid = _text(record, "PubmedData/ArticleIdList/ArticleId[@IdType='pmc']")
    types = [
        _squash("".join(t.itertext()), 160)
        for t in article.findall("PublicationTypeList/PublicationType")
    ]
    metadata = {"publicationTypes": list(filter(None, types))}
    if _PMCID.fullmatch(pmcid):
        metadata["pmcid"] = pmcid
    return _entry(
        f"https://{PUBMED_HOST}/{pmid}/", guid=pmid,
        title=_text(article, "ArticleTitle"), summary="\n\n".join(sections),
        content="".join(markup),
        depth="abstract", language=_text(article, "Language"), metadata=metadata,
        date=_pubmed_date(article.find("Journal/JournalIssue/PubDate")),
        authors=authors, venue=_text(article, "Journal/Title"),
        identifiers=[f"pmid:{pmid}", doi],
    )


def effective_ncbi_api_key(http: FeedHttp | None = None) -> str:
    """Return the active NCBI API key from ``http`` or the ``NCBI_API_KEY`` environment var."""

    raw = http.ncbi_api_key if http and http.ncbi_api_key else os.environ.get("NCBI_API_KEY", "")
    return raw.strip()


class _Pubmed:
    def normalize(self, config):
        limit = config.get("max_results", config.get("maxResults", 30))
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("The number of PubMed results must be positive.")
        return {"query": _query(config), "max_results": min(limit, 30)}

    def fetch(self, config, http, *, discover=False):
        def request(endpoint, mode, **params):
            args = {"db": "pubmed", "retmode": mode, **params}
            key = effective_ncbi_api_key(http)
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


def _max_results(config):
    value = config.get("max_results", config.get("maxResults", 30))
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("The result limit must be an integer.")
    return max(1, min(value, 30))


def _paper_config(config):
    oa = config.get("open_access_only", config.get("openAccessOnly", False))
    if not isinstance(oa, bool):
        raise ValueError("Open access must be enabled or disabled.")
    return {"query": _query(config), "open_access_only": oa, "max_results": _max_results(config)}


def _api_document(http: FeedHttp, url: str) -> dict:
    response, _ = http.get(url, "application/json")
    if response is None:
        raise ValueError("The data service returned an empty response.")
    return _json(response.body)


def _object(value):
    return value if isinstance(value, dict) else {}


def _objects(value):
    if isinstance(value, list):
        yield from (member for member in value if isinstance(member, dict))


def _citation_data(count, open_access, pmcid=None):
    extra = {}
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        extra["citedByCount"] = count
    if isinstance(open_access, bool) or open_access in ("Y", "N"):
        extra["openAccess"] = open_access is True or open_access == "Y"
    if isinstance(pmcid, str) and len(pmcid) <= 64 and _PMCID.fullmatch(pmcid):
        extra["pmcid"] = pmcid
    return extra


def _paper_results(adapter, config, records, decode, title):
    if not isinstance(records, list):
        raise ValueError("The research index did not return a result list.")
    entries = _entries(
        islice(_objects(records), config["max_results"]), decode, title=title[:160],
    )
    return _resolved(entries, adapter, config, adapter, category="papers")


def _doi_url(raw):
    if not isinstance(raw, str) or len(raw) > MAX_WEB_URL_LENGTH:
        return None
    identifiers = normalize_feed_identifiers((), [raw])
    doi = next((key[4:] for key in identifiers if key.startswith("doi:")), None)
    return _url("https://doi.org/" + doi) if doi else None


class _EuropePmc:
    def normalize(self, config):
        scope = config.get("scope", "all")
        if scope == "peer_reviewed":
            scope = "exclude_preprints"
        if scope not in ("all", "preprints", "exclude_preprints"):
            raise ValueError("Choose all literature, preprints or exclude preprints.")
        return {**_paper_config(config), "scope": scope}

    def fetch(self, config, http, *, discover=False):
        # Scheduled polls may still hold a scope saved under the previous name.
        config = self.normalize(config)
        query = config["query"]
        if config["scope"] != "all" or config["open_access_only"]:
            query = f"({query})"
        if config["scope"] == "preprints":
            query += " AND SRC:PPR"
        elif config["scope"] == "exclude_preprints":
            query += " AND NOT SRC:PPR"
        if config["open_access_only"]:
            query += " AND OPEN_ACCESS:Y"
        params = urlencode({
            "query": f"({query}) sort_date:y", "format": "json", "resultType": "core",
            "pageSize": config["max_results"],
        })
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + params
        response = _api_document(http, url)
        records = _object(response.get("resultList")).get("result")
        if records is None and response.get("hitCount") == 0:
            records = []
        return _paper_results(
            "europe_pmc", config, records, self._article, "Europe PMC · " + config["query"],
        )

    @staticmethod
    def _article(record):
        source = _squash(record.get("source"), 20)
        pmid = _squash(record.get("pmid"), 32)
        pid = _squash(record.get("id"), 160) or pmid
        doi = _doi_url(record.get("doi"))
        if source == "MED" and not pmid:
            pmid = pid
        if source and pid:
            url = f"https://europepmc.org/article/{quote(source, safe='')}/{quote(pid, safe='')}"
        else:
            url = doi or _url(record.get("fullTextUrl"))
        journal = _object(_object(record.get("journalInfo")).get("journal"))
        book = _object(record.get("bookOrReportDetails"))
        venue = journal.get("title") or book.get("publisher") or None
        if not venue and source == "PPR":
            venue = "Preprint"
        authors = _objects(_object(record.get("authorList")).get("author"))
        names = (
            author.get("fullName") or author.get("collectiveName") or " ".join(filter(None, (
                _squash(author.get("firstName"), 120), _squash(author.get("lastName"), 120),
            )))
            for author in authors
        )
        links = _objects(_object(record.get("fullTextUrlList")).get("fullTextUrl"))
        pdf = next((
            public for link in links if link.get("documentStyle") == "pdf"
            and link.get("availabilityCode") == "OA" and (public := _url(link.get("url")))
        ), None)
        extra = _citation_data(
            record.get("citedByCount"), record.get("isOpenAccess"), record.get("pmcid"),
        )
        return _entry(
            url, guid=url, title=record.get("title"), authors=names, venue=venue,
            content=record.get("abstractText"), depth="abstract", pdf_url=pdf,
            date=record.get("firstPublicationDate"), language=record.get("language"),
            identifiers=[doi, f"pmid:{pmid}"], metadata=extra,
        )


def _inverted_abstract(index) -> str:
    """Keep only bounded token positions. No allocation depends on the maximum index."""
    if not isinstance(index, dict):
        return ""
    words = {}
    for token, offsets in index.items():
        if not isinstance(offsets, list) or not isinstance(token, str):
            continue
        for position in offsets:
            # Even one code point per word exhausts the reading budget at this position.
            if type(position) is int and 0 <= position < MAX_CONTENT:
                words.setdefault(position, token)
    # Repeated occurrences can otherwise expand a single long token billions of times.
    parts = []
    remaining = MAX_CONTENT
    for position in sorted(words):
        token = words[position][:remaining].strip()
        if token:
            parts.append(token)
            remaining -= len(token) + 1
        if remaining <= 0:
            break
    return " ".join(parts)


class _OpenAlex:
    def normalize(self, config):
        sort_by = config.get("sort_by", config.get("sortBy", "date"))
        if sort_by not in ("date", "cited"):
            raise ValueError("Choose date or citation count for the sort order.")
        return {**_paper_config(config), "sort_by": sort_by}

    def fetch(self, config, http, *, discover=False):
        filters = "has_abstract:true" + (",is_oa:true" if config["open_access_only"] else "")
        params = urlencode({
            "search": config["query"], "filter": filters,
            "sort": (
                "cited_by_count:desc" if config["sort_by"] == "cited" else "publication_date:desc"
            ),
            "per-page": config["max_results"],
        })
        records = _api_document(http, "https://api.openalex.org/works?" + params).get("results")
        return _paper_results(
            "openalex", config, records, self._article, "OpenAlex · " + config["query"],
        )

    @staticmethod
    def _article(record):
        location = _object(record.get("primary_location"))
        best = _object(record.get("best_oa_location"))
        ids = _object(record.get("ids"))
        doi = _doi_url(record.get("doi")) or _doi_url(ids.get("doi"))
        url = _url(location.get("landing_page_url")) or doi or _url(record.get("id"))
        pmid = ids.get("pmid")
        if isinstance(pmid, str) and pmid.isascii() and pmid.isdigit():
            pmid = "pmid:" + pmid
        authors = (
            _object(row.get("author")).get("display_name")
            for row in _objects(record.get("authorships"))
        )
        abstract = _inverted_abstract(record.get("abstract_inverted_index"))
        extra = _citation_data(
            record.get("cited_by_count"), _object(record.get("open_access")).get("is_oa"),
            ids.get("pmcid"),
        )
        return _entry(
            url, guid=record.get("id"), title=record.get("title") or record.get("display_name"),
            venue=_object(location.get("source")).get("display_name"), authors=authors,
            content=escape(abstract), depth="abstract", identifiers=[doi, pmid], metadata=extra,
            date=record.get("publication_date"), language=record.get("language"),
            pdf_url=_url(location.get("pdf_url")) or _url(best.get("pdf_url")),
        )


def _normalize_sec_form(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r" +", " ", raw.strip()).upper()
    if not cleaned or not re.fullmatch(r"[A-Z0-9][A-Z0-9 /-]{0,19}", cleaned):
        return None
    return cleaned


class _SecEdgar:
    forms = ("10-K", "10-Q", "8-K", "20-F", "6-K")
    columns = (
        "accessionNumber", "filingDate", "form", "primaryDocument", "primaryDocDescription",
        "reportDate", "items",
    )

    def normalize(self, config):
        cik = config.get("cik")
        if not isinstance(cik, str) or not re.fullmatch(r"[0-9]{1,10}", cik) or int(cik) == 0:
            raise ValueError("Enter a nonzero SEC CIK of one to ten digits.")
        forms = config.get("forms", list(self.forms))
        if not isinstance(forms, list) or not forms:
            raise ValueError("Choose at least one SEC filing form.")
        selected = set()
        for raw in forms:
            normalized = _normalize_sec_form(raw)
            if normalized is None:
                raise ValueError("Enter valid SEC form codes.")
            selected.add(normalized)
        return {
            "cik": cik.zfill(10), "forms": sorted(selected), "max_results": _max_results(config),
        }

    def fetch(self, config, http, *, discover=False):
        cik = config["cik"]
        endpoint = f"https://data.sec.gov/submissions/CIK{cik}.json"
        response, final = http.get(endpoint, "application/json")
        if response is None:
            return FetchResult(not_modified=True, final_url=final)
        issuer = _json(response.body)
        returned = str(issuer.get("cik"))
        if not re.fullmatch(r"[0-9]{1,10}", returned) or returned.zfill(10) != cik:
            raise ValueError("The SEC returned a different CIK.")
        recent = _object(issuer.get("filings")).get("recent")
        if not isinstance(recent, dict):
            raise ValueError("The SEC returned no recent filing data.")
        columns = {name: recent[name] for name in self.columns if name in recent}
        if (
            not {"accessionNumber", "filingDate", "form"}.issubset(columns)
            or not all(isinstance(values, list) for values in columns.values())
            or len({len(values) for values in columns.values()}) != 1
        ):
            raise ValueError("SEC filing arrays have inconsistent lengths or missing columns.")
        name = _squash(issuer.get("name"), MAX_TITLE) or f"CIK {cik}"
        entries = []
        skipped = 0
        selected = {
            norm for item in config["forms"] if (norm := _normalize_sec_form(item)) is not None
        }
        for index, form in enumerate(columns["form"]):
            normalized_form = _normalize_sec_form(form)
            if normalized_form is None:
                skipped += 1
                continue
            if normalized_form not in selected:
                continue
            row = {key: column[index] for key, column in columns.items()}
            # Missing history is unsafe even when the corrupt row follows a full window.
            if not self._valid_filing(row):
                skipped += 1
                continue
            if len(entries) >= config["max_results"]:
                continue
            if filing := self._filing(row, issuer=name, cik=cik):
                entries.append(filing)
            else:
                skipped += 1
        result = FetchResult(
            entries=tuple(entries), title=name, skipped_count=skipped, incomplete=bool(skipped),
        )
        return _resolved(
            _validated(result, response, final), "sec_edgar", config, "sec_edgar",
            category="releases",
        )

    @staticmethod
    def _valid_filing(row):
        accession = row["accessionNumber"]
        if not isinstance(accession, str) or not re.fullmatch(
            r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession,
        ):
            return False
        date = row["filingDate"]
        if not isinstance(date, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
            return False
        try:
            datetime.fromisoformat(date)
        except ValueError:
            return False
        return True

    @staticmethod
    def _filing(row, *, issuer, cik):
        accession = row["accessionNumber"]
        date = row["filingDate"]
        folder = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
        document = row.get("primaryDocument")
        # EDGAR filenames are single path components. Never resolve publisher path syntax.
        if not isinstance(document, str) or not re.fullmatch(
            r"[A-Za-z0-9_-][A-Za-z0-9._-]*", document,
        ):
            document = accession + "-index.html"
        url = folder + document
        form = row["form"]
        report = _squash(row.get("reportDate"), 32)
        items = _squash(row.get("items"), MAX_TITLE)
        description = _squash(row.get("primaryDocDescription"), MAX_TITLE)
        title = f"{issuer} · {form} · {date}"
        metadata = {
            "cik": cik, "issuer": issuer, "form": form, "filingDate": date,
            "reportDate": report, "items": items, "accessionNumber": accession,
            "primaryDocument": document, "primaryDocDescription": description,
        }
        fields = [
            ("Issuer", issuer), ("Form", form), ("Filed", date), ("Report date", report),
            ("Items", items), ("Description", description), ("Accession", accession),
        ]
        rows = "".join(
            f"<tr><td>{escape(label)}</td><td>{escape(value)}</td></tr>"
            for label, value in fields if value
        )
        return _entry(
            _url(url), guid=accession, title=escape(title), date=date, venue=issuer,
            summary=" · ".join(value for _, value in fields if value),
            content=f"<table><tr><th>Field</th><th>Value</th></tr>{rows}</table>",
            depth="record", metadata={"filing": metadata}, language="en",
        )


class _WebWatch:
    def normalize(self, config):
        topic = config.get("topic", "general")
        if topic not in ("general", "news"):
            raise ValueError("Choose General or News for Web Watch.")
        domains = config.get("domains", [])
        if not isinstance(domains, list) or len(domains) > 10:
            raise ValueError("Enter up to 10 bare public domain names.")
        normalized = []
        for value in domains:
            if not isinstance(value, str) or not value or any(c in value for c in "/\\:@?#%"):
                raise ValueError("Enter bare public domain names without paths or ports.")
            if not (target := _url("https://" + value)):
                raise ValueError("Enter a public domain name.")
            host = urlsplit(target).hostname
            if re.fullmatch(r"[0-9.]+", host) or any(c.isspace() for c in value):
                raise ValueError("Enter a domain name without an IP address or whitespace.")
            normalized.append(host)
        result = {"query": _query(config, limit=400), "topic": topic}
        if normalized:
            result["domains"] = sorted(set(normalized))
        return result

    def fetch(self, config, http, *, discover=False):
        if not http.search or not http.search.available:
            raise ValueError("Set up web search in Settings → Search.")
        try:
            with _network_slot(TOTAL_TIMEOUT_SECONDS):
                scope = {"include_domains": config["domains"]} if config.get("domains") else {}
                result = http.search.search(
                    config["query"], topic=config["topic"], answer=False, **scope,
                )
        except (AttributeError, LookupError, TypeError, ValueError) as exc:
            raise ValueError("Web search returned a malformed response.") from exc
        if not isinstance(result, WebSearchOut) or not isinstance(result.sources, list):
            raise ValueError("Web search returned a malformed response.")
        if result.mode in {"failed", "not_configured"}:
            raise ValueError(result.message or "Web search failed.")

        def decode(source):
            if not isinstance(source, WebSearchSourceOut):
                raise ValueError("Web search returned a malformed result.")
            return _entry(
                _url(source.url), title=source.title, summary=_plain(source.snippet, 700),
                depth="snippet",
            )

        entries = _entries(result.sources, decode, title=config["query"][:160])
        return _resolved(entries, "web_watch", config, "web_watch")


GOOGLE_NEWS_EDITIONS: Mapping[str, Mapping[str, str]] = {
    "en-US": {"hl": "en-US", "gl": "US", "ceid": "US:en"},
    "zh-TW": {"hl": "zh-TW", "gl": "TW", "ceid": "TW:zh-Hant"},
    "zh-HK": {"hl": "zh-HK", "gl": "HK", "ceid": "HK:zh-Hant"},
    "zh-CN": {"hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans"},
}
GOOGLE_NEWS_TOPICS = ("BUSINESS", "TECHNOLOGY", "SCIENCE", "HEALTH")


class _GoogleNewsAdapter:
    _allowed_keys = frozenset({"mode", "topic", "query", "edition"})

    def normalize(self, config):
        if not isinstance(config, dict):
            raise ValueError("Enter valid Google News settings.")
        if config.keys() - self._allowed_keys:
            raise ValueError("Google News only accepts mode, topic, query and edition.")
        mode = config.get("mode")
        if not isinstance(mode, str) or mode not in {"topic", "search"}:
            raise ValueError("Choose topic or search mode for Google News.")
        edition = config.get("edition", "en-US")
        if not isinstance(edition, str) or edition not in GOOGLE_NEWS_EDITIONS:
            raise ValueError("Choose a supported Google News edition.")
        if mode == "topic":
            if config.get("query") not in (None, ""):
                raise ValueError("Topic mode does not accept a search query.")
            raw_topic = config.get("topic")
            if not isinstance(raw_topic, str):
                raise ValueError("Choose a Google News topic.")
            topic = raw_topic.strip().upper()
            if topic not in GOOGLE_NEWS_TOPICS:
                raise ValueError("Choose a supported Google News topic.")
            return {"mode": "topic", "topic": topic, "edition": edition}
        if config.get("topic") not in (None, ""):
            raise ValueError("Search mode does not accept a topic.")
        raw_query = config.get("query")
        if not isinstance(raw_query, str):
            raise ValueError("Enter a news watch query of 1 to 200 characters.")
        query = raw_query.strip()
        if not 1 <= len(query) <= 200:
            raise ValueError("Enter a news watch query of 1 to 200 characters.")
        return {"mode": "search", "query": query, "edition": edition}

    def fetch(self, config, http, *, discover=False):
        cfg = self.normalize(config)
        params = dict(GOOGLE_NEWS_EDITIONS[cfg["edition"]])
        if cfg["mode"] == "topic":
            url = (
                f"https://news.google.com/rss/headlines/section/topic/{cfg['topic']}"
                f"?{urlencode(params)}"
            )
            title = f"Google News · {cfg['topic'].title()}"
        else:
            url = f"https://news.google.com/rss/search?{urlencode({'q': cfg['query'], **params})}"
            title = f"News watch · {cfg['query']}"

        def decode(response, final, _requested):
            decoded = _decode_feed(response.body, final)
            validated = _validated(replace(decoded, title=title[:160]), response, final)
            return _resolved(validated, "google_news", cfg, "google_news", category="news")

        return _poll(url, http, decode)


def _optional_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _parse_traffic_int(raw: str | None) -> int | None:
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*([KMB])?\+?", raw.strip(), re.IGNORECASE)
    if not match:
        return None
    number = float(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").upper()
    multiplier = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[suffix]
    return int(number * multiplier)


def _trending_meta(
    *,
    rank: int | None,
    heat_label: str | None,
    heat_value: int | None,
    heat_kind: str | None,
    discussion_url: str | None = None,
    related_links: Sequence[dict[str, str]] = (),
) -> dict[str, Any]:
    links = []
    for item in related_links:
        if len(links) >= MAX_RELATED_LINKS:
            break
        if not isinstance(item, dict):
            continue
        link_url = _url(item.get("url"))
        if not link_url:
            continue
        links.append({
            "text": _squash(_plain(item.get("text"), MAX_TITLE), MAX_TITLE) or link_url,
            "url": link_url,
        })
    return {
        "rank": rank,
        "heat_label": _squash(heat_label, 120) or None if isinstance(heat_label, str) else None,
        "heat_value": heat_value,
        "heat_kind": heat_kind,
        "discussion_url": _url(discussion_url) if discussion_url else None,
        "related_links": links,
    }


def _epoch_iso(value) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return ""
    try:
        return datetime.fromtimestamp(value, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


def _parse_hacker_news(body: bytes, _cfg: dict, _final: str) -> FetchResult:
    data = _json(body)
    hits = data.get("hits")
    if not isinstance(hits, list):
        raise ValueError("Hacker News did not return a hit list.")
    entries = []
    skipped = 0
    for hit in _objects(hits):
        if len(entries) >= MAX_ENTRIES:
            break
        object_id = str(hit.get("objectID") or "").strip()
        if not object_id or not re.fullmatch(r"\d+", object_id):
            skipped += 1
            continue
        discussion_url = f"https://news.ycombinator.com/item?id={object_id}"
        url = _url(hit.get("url")) or discussion_url
        title = hit.get("title") or hit.get("story_title") or ""
        points = _optional_int(hit.get("points"))
        comments = _optional_int(hit.get("num_comments"))
        heat_parts = []
        if points is not None:
            heat_parts.append(f"{points} pts")
        if comments is not None:
            heat_parts.append(f"{comments} comments")
        author = hit.get("author")
        venue = urlsplit(url).hostname if url != discussion_url else "Hacker News"
        entry = _entry(
            url,
            guid=f"hn:{object_id}",
            title=title,
            authors=(author,) if isinstance(author, str) and author.strip() else (),
            venue=venue,
            date=_epoch_iso(hit.get("created_at_i")) or hit.get("created_at") or "",
            depth="link",
            metadata={"_trending": _trending_meta(
                rank=len(entries) + 1,
                heat_label=" · ".join(heat_parts) or None,
                heat_value=points,
                heat_kind="points" if points is not None else None,
                discussion_url=discussion_url,
            )},
        )
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(title="Hacker News", entries=tuple(entries), skipped_count=skipped)


def _parse_hf_papers(body: bytes, _cfg: dict, _final: str) -> FetchResult:
    rows = _json(body, allow_array=True)
    if not isinstance(rows, list):
        raise ValueError("Hugging Face daily papers did not return a list.")
    entries = []
    skipped = 0
    for row in _objects(rows):
        if len(entries) >= MAX_ENTRIES:
            break
        paper = _object(row.get("paper"))
        paper_id = _squash(paper.get("id"), 64)
        if not paper_id:
            skipped += 1
            continue
        is_arxiv = bool(ARXIV_NUMBER.fullmatch(paper_id))
        discussion_url = f"https://huggingface.co/papers/{quote(paper_id, safe='.')}"
        url = f"https://arxiv.org/abs/{paper_id}" if is_arxiv else discussion_url
        title = paper.get("title") or row.get("title") or ""
        summary = paper.get("summary") or row.get("summary") or ""
        upvotes = _optional_int(paper.get("upvotes"))
        authors = tuple(
            a.get("name") for a in _objects(paper.get("authors"))
            if isinstance(a.get("name"), str)
        )
        identifiers = (f"arxiv:{paper_id}",) if is_arxiv else ()
        date = row.get("publishedAt") or paper.get("publishedAt") or ""
        entry = _entry(
            url,
            guid=f"hf_papers:{paper_id}",
            title=title,
            summary=summary if isinstance(summary, str) else "",
            authors=authors,
            venue="Hugging Face Papers",
            date=date if isinstance(date, str) else "",
            identifiers=identifiers,
            depth="abstract" if summary else "link",
            metadata={"_trending": _trending_meta(
                rank=len(entries) + 1,
                heat_label=f"{upvotes} upvotes" if upvotes is not None else None,
                heat_value=upvotes,
                heat_kind="upvotes" if upvotes is not None else None,
                discussion_url=discussion_url,
            )},
        )
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(
        title="Hugging Face Daily Papers", entries=tuple(entries), skipped_count=skipped,
    )


def _parse_google_trends(body: bytes, cfg: dict, _final: str) -> FetchResult:
    root = _xml(body)
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise ValueError("Google Trends did not return an RSS document.")
    geo = cfg["geo"]
    entries = []
    skipped = 0
    for item in channel.iterfind("item"):
        if len(entries) >= MAX_ENTRIES:
            break
        title = _squash(_plain(_text(item, "title"), MAX_TITLE), MAX_TITLE)
        if not title:
            skipped += 1
            continue
        traffic = _squash(_text(item, GOOGLE_TRENDS_NS + "approx_traffic"), 64)
        heat_value = _parse_traffic_int(traffic)
        related_links: list[dict[str, str]] = []
        for news in item.findall(GOOGLE_TRENDS_NS + "news_item"):
            if len(related_links) >= MAX_RELATED_LINKS:
                break
            news_url = _url(_text(news, GOOGLE_TRENDS_NS + "news_item_url"))
            if not news_url:
                continue
            news_title = _squash(
                _plain(_text(news, GOOGLE_TRENDS_NS + "news_item_title"), MAX_TITLE), MAX_TITLE,
            )
            news_source = _squash(
                _plain(_text(news, GOOGLE_TRENDS_NS + "news_item_source"), 80), 80,
            )
            related_links.append({
                "text": news_title or news_source or news_url,
                "url": news_url,
            })
        explore_url = f"https://trends.google.com/trends/explore?q={quote(title)}&geo={geo}"
        url = related_links[0]["url"] if related_links else explore_url
        pub_date = _text(item, "pubDate")
        parsed_date = _date(pub_date) if pub_date else None
        raw_guid = _text(item, "guid")
        normalized_title = " ".join(title.split()).casefold()
        if raw_guid:
            guid = f"gtrends:{geo}:id:{raw_guid.strip()}"
        elif parsed_date:
            guid = f"gtrends:{geo}:dated:{parsed_date.date().isoformat()}:{normalized_title}"
        else:
            guid = f"gtrends:{geo}:undated:{normalized_title}"
        summary = related_links[0]["text"] if related_links else ""
        metadata: dict[str, Any] = {
            "_trending": _trending_meta(
                rank=len(entries) + 1,
                heat_label=f"{traffic} searches" if traffic else None,
                heat_value=heat_value,
                heat_kind="searches" if heat_value is not None else None,
                discussion_url=explore_url,
                related_links=related_links,
            ),
        }
        if parsed_date:
            metadata["_legacy_guid"] = (
                f"gtrends:{geo}:{parsed_date.date().isoformat()}:{normalized_title}"
            )
        entry = _entry(
            url,
            guid=guid,
            title=title,
            summary=summary,
            venue="Google Trends",
            date=pub_date,
            depth="link",
            metadata=metadata,
        )
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(
        title=f"Google Trends · {geo}", entries=tuple(entries), skipped_count=skipped,
    )


def _parse_lobsters(body: bytes, _cfg: dict, _final: str) -> FetchResult:
    rows = _json(body, allow_array=True)
    if not isinstance(rows, list):
        raise ValueError("Lobsters did not return a story list.")
    entries = []
    skipped = 0
    for row in _objects(rows):
        if len(entries) >= MAX_ENTRIES:
            break
        short_id = _squash(row.get("short_id"), 64)
        if not short_id:
            skipped += 1
            continue
        discussion_url = (
            _url(row.get("comments_url"))
            or f"https://lobste.rs/s/{quote(short_id, safe='')}"
        )
        url = _url(row.get("url")) or discussion_url
        score = _optional_int(row.get("score"))
        comments = _optional_int(row.get("comment_count"))
        heat_parts = []
        if score is not None:
            heat_parts.append(f"{score} pts")
        if comments is not None:
            heat_parts.append(f"{comments} comments")
        submitter = row.get("submitter_user")
        description = row.get("description_plain") or row.get("description") or ""
        venue = urlsplit(url).hostname if url != discussion_url else "Lobsters"
        entry = _entry(
            url,
            guid=f"lobsters:{short_id}",
            title=row.get("title") or "",
            summary=_plain(description) if isinstance(description, str) else "",
            authors=(submitter,) if isinstance(submitter, str) and submitter.strip() else (),
            venue=venue,
            date=row.get("created_at") if isinstance(row.get("created_at"), str) else "",
            depth="summary" if description else "link",
            metadata={"_trending": _trending_meta(
                rank=len(entries) + 1,
                heat_label=" · ".join(heat_parts) or None,
                heat_value=score,
                heat_kind="points" if score is not None else None,
                discussion_url=discussion_url,
            )},
        )
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(title="Lobsters", entries=tuple(entries), skipped_count=skipped)


def _parse_v2ex_hot(body: bytes, _cfg: dict, _final: str) -> FetchResult:
    rows = _json(body, allow_array=True)
    if not isinstance(rows, list):
        raise ValueError("V2EX did not return a topic list.")
    entries = []
    skipped = 0
    for row in _objects(rows):
        if len(entries) >= MAX_ENTRIES:
            break
        topic_id = row.get("id")
        if isinstance(topic_id, bool) or not isinstance(topic_id, int):
            skipped += 1
            continue
        url = _url(row.get("url")) or f"https://www.v2ex.com/t/{topic_id}"
        content = row.get("content") if isinstance(row.get("content"), str) else ""
        replies = _optional_int(row.get("replies"))
        member = _object(row.get("member"))
        author = member.get("username")
        node = _object(row.get("node"))
        venue = node.get("title") or "V2EX"
        entry = _entry(
            url,
            guid=f"v2ex:{topic_id}",
            title=row.get("title") or "",
            summary=_plain(content, MAX_SUMMARY) if content else "",
            content=escape(content[:MAX_CONTENT]) if content else "",
            authors=(author,) if isinstance(author, str) and author.strip() else (),
            venue=venue,
            date=_epoch_iso(row.get("created")),
            metadata={"_trending": _trending_meta(
                rank=len(entries) + 1,
                heat_label=f"{replies} replies" if replies is not None else None,
                heat_value=replies,
                heat_kind="replies" if replies is not None else None,
                discussion_url=url,
            )},
        )
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(title="V2EX Hot", entries=tuple(entries), skipped_count=skipped)


_WIKIMEDIA_SKIP_NAMESPACES = (
    "special:", "wikipedia:", "file:", "template:", "category:", "help:", "portal:", "talk:",
    "user:", "module:", "mediawiki:",
)


def _wikimedia_top_urls(cfg: dict) -> tuple[str, ...]:
    today = datetime.now(UTC).date()
    return tuple(
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
        f"{cfg['project']}/all-access/{d.year:04d}/{d.month:02d}/{d.day:02d}"
        for d in (today - timedelta(days=offset) for offset in range(1, 5))
    )


def _wikimedia_top_url(cfg: dict) -> str:
    return _wikimedia_top_urls(cfg)[0]


def _wikimedia_item_date(item: dict, final: str) -> str:
    year = item.get("year")
    month = item.get("month")
    day = item.get("day")
    if (
        isinstance(year, str | int)
        and isinstance(month, str | int)
        and isinstance(day, str | int)
        and not isinstance(year, bool)
        and not isinstance(month, bool)
        and not isinstance(day, bool)
    ):
        ys, ms, ds = str(year).strip(), str(month).strip(), str(day).strip()
        if ys.isdigit() and ms.isdigit() and ds.isdigit():
            try:
                return datetime(int(ys), int(ms), int(ds)).date().isoformat()
            except ValueError:
                pass
    match = re.search(r"/all-access/(\d{4})/(\d{2})/(\d{2})(?:/|$)", urlsplit(final).path)
    if match:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    return (datetime.now(UTC).date() - timedelta(days=1)).isoformat()


def _parse_wikimedia_top(body: bytes, cfg: dict, final: str) -> FetchResult:
    data = _json(body)
    items = data.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("Wikimedia did not return pageview items.")
    first_item = _object(items[0])
    articles = first_item.get("articles")
    if not isinstance(articles, list):
        raise ValueError("Wikimedia did not return an article list.")
    project = cfg["project"]
    item_date = _wikimedia_item_date(first_item, final)
    entries = []
    skipped = 0
    for row in _objects(articles):
        if len(entries) >= MAX_TRENDING_WIKIMEDIA:
            break
        article = row.get("article")
        if not isinstance(article, str) or not article.strip():
            skipped += 1
            continue
        cleaned = article.strip()
        if cleaned in {"Main_Page", "-"} or cleaned.casefold().startswith(
            _WIKIMEDIA_SKIP_NAMESPACES
        ):
            continue
        title = cleaned.replace("_", " ")
        url = f"https://{project}.org/wiki/{quote(cleaned, safe='(),-._~')}"
        views = _optional_int(row.get("views"))
        entry = _entry(
            url,
            guid=f"wikimedia:{project}:{cleaned}",
            title=title,
            venue=project,
            date=item_date,
            depth="link",
            metadata={"_trending": _trending_meta(
                rank=len(entries) + 1,
                heat_label=f"{views:,} views" if views is not None else None,
                heat_value=views,
                heat_kind="views" if views is not None else None,
            )},
        )
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(
        title=f"Wikipedia Top · {project}", entries=tuple(entries), skipped_count=skipped,
    )


@dataclass(frozen=True, slots=True)
class _TrendingSource:
    url: Callable[[dict], str]
    accept: str
    parser: Callable[[bytes, dict, str], FetchResult]


TRENDING_SOURCES: Mapping[str, _TrendingSource] = {
    "hacker_news": _TrendingSource(
        url=lambda _cfg: "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30",
        accept="application/json",
        parser=_parse_hacker_news,
    ),
    "hf_papers": _TrendingSource(
        url=lambda _cfg: "https://huggingface.co/api/daily_papers",
        accept="application/json",
        parser=_parse_hf_papers,
    ),
    "google_trends": _TrendingSource(
        url=lambda cfg: f"https://trends.google.com/trending/rss?geo={cfg['geo']}",
        accept="application/rss+xml, application/xml, text/xml",
        parser=_parse_google_trends,
    ),
    "lobsters": _TrendingSource(
        url=lambda _cfg: "https://lobste.rs/hottest.json",
        accept="application/json",
        parser=_parse_lobsters,
    ),
    "v2ex_hot": _TrendingSource(
        url=lambda _cfg: "https://www.v2ex.com/api/topics/hot.json",
        accept="application/json",
        parser=_parse_v2ex_hot,
    ),
    "wikimedia_top": _TrendingSource(
        url=_wikimedia_top_url,
        accept="application/json",
        parser=_parse_wikimedia_top,
    ),
}


class _TrendingAdapter:
    _allowed_keys = frozenset({"source", "geo", "project"})

    def normalize(self, config):
        if not isinstance(config, dict):
            raise ValueError("Enter valid trending source settings.")
        if config.keys() - self._allowed_keys:
            raise ValueError("Trending only accepts source, geo and project.")
        source = config.get("source")
        if not isinstance(source, str) or source not in TRENDING_SOURCES:
            raise ValueError("Choose a supported trending source.")
        if source == "google_trends":
            if config.get("project") not in (None, ""):
                raise ValueError("Google Trends does not accept a project.")
            raw_geo = config.get("geo", "US")
            if not isinstance(raw_geo, str):
                raise ValueError("Enter a 2-letter ISO country code.")
            geo = raw_geo.strip().upper()
            if not re.fullmatch(r"[A-Z]{2}", geo):
                raise ValueError("Enter a 2-letter ISO country code.")
            return {"source": source, "geo": geo}
        if source == "wikimedia_top":
            if config.get("geo") not in (None, ""):
                raise ValueError("Wikimedia top does not accept a geo code.")
            raw_project = config.get("project", "en.wikipedia")
            if not isinstance(raw_project, str):
                raise ValueError("Enter a valid Wikipedia project host (e.g. en.wikipedia).")
            project = raw_project.strip().lower()
            if not re.fullmatch(r"[a-z-]+\.wikipedia", project):
                raise ValueError("Enter a valid Wikipedia project host (e.g. en.wikipedia).")
            return {"source": source, "project": project}
        if config.get("geo") not in (None, "") or config.get("project") not in (None, ""):
            raise ValueError("This trending source does not accept geo or project.")
        return {"source": source}

    def fetch(self, config, http, *, discover=False):
        cfg = self.normalize(config)
        spec = TRENDING_SOURCES[cfg["source"]]

        def decode(response, final, _requested):
            parsed = spec.parser(response.body, cfg, final)
            validated = _validated(parsed, response, final)
            return _resolved(validated, "trending", cfg, "trending", category="trending")

        if cfg["source"] == "wikimedia_top":
            candidates = _wikimedia_top_urls(cfg)
            deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS
            for idx, candidate_url in enumerate(candidates):
                req_http = (
                    http
                    if http.final_url == candidate_url
                    else replace(http, final_url=None, etag=None, last_modified=None)
                )
                try:
                    response, final = req_http.get(
                        candidate_url, accept=spec.accept, deadline=deadline,
                    )
                    if response is None:
                        return FetchResult(final_url=final, not_modified=True)
                    return decode(response, final, candidate_url)
                except WebCaptureFetchError as exc:
                    if exc.status in {404, 410} and idx < len(candidates) - 1:
                        continue
                    raise
        url = spec.url(cfg)
        return _poll(url, http, decode)


ADAPTERS: Mapping[str, FeedAdapter] = {
    "auto": _Auto(), "rss_atom": _Syndication(), "page_links": _PageLinks(),
    "sitemap": _Sitemap(), "rsshub": _Rsshub(), "arxiv": _Arxiv(),
    "pubmed": _Pubmed(), "web_watch": _WebWatch(),
    "europe_pmc": _EuropePmc(), "openalex": _OpenAlex(), "sec_edgar": _SecEdgar(),
    "google_news": _GoogleNewsAdapter(), "trending": _TrendingAdapter(),
}
