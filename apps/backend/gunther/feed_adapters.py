"""Bounded, metadata-only feeds. No adapter follows article links or loads media."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from io import BytesIO
from ipaddress import ip_address
from itertools import chain, islice
from threading import BoundedSemaphore, Lock
from typing import Protocol
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as safe_xml
from defusedxml.common import DefusedXmlException

from gunther.library_lookup import PUBMED_HOST, normalize_feed_identifiers
from gunther.online_search import OnlineSearchProvider
from gunther.schemas import WebSearchOut, WebSearchSourceOut
from gunther.web_capture import (
    TOTAL_TIMEOUT_SECONDS,
    PublicWebUrlPolicy,
    WebCaptureError,
    WebCaptureFetchError,
    WebCaptureTimeoutError,
    WebCaptureValidationError,
    WebFetcher,
    WebFetchResponse,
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
MAX_ENTRIES = 500
MAX_SUMMARY = 4000
MAX_TITLE = 500
# Bound parser allocations independently of the transport's byte limit.
MAX_DEPTH = 64
MAX_MEMBERS = 50_000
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


@dataclass
class _Host:
    lock: Lock = field(default_factory=Lock)
    next_start: float = 0
    retry_at: float = 0


_hosts: dict[str, _Host] = {}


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


@contextmanager
def _host_slot(host: str, deadline: float) -> Iterator[None]:
    with _hosts_lock:
        slot = _hosts.setdefault(host, _Host())
    if not slot.lock.acquire(timeout=max(0, deadline - time.monotonic())):
        raise WebCaptureTimeoutError("Timed out waiting for the publisher.")
    try:
        now = time.monotonic()
        if slot.retry_at > now:
            raise WebCaptureFetchError(
                "The publisher asked us to wait. Try refreshing later.",
                retry_after=str(int(slot.retry_at - now) + 1),
            )
        if slot.next_start >= deadline:
            raise WebCaptureTimeoutError("Timed out waiting for the publisher.")
        if slot.next_start > now:
            time.sleep(slot.next_start - now)
        if not _network_slots.acquire(timeout=max(0, deadline - time.monotonic())):
            raise WebCaptureTimeoutError("Timed out waiting for a feed request slot.")
        try:
            slot.next_start = time.monotonic() + HOST_INTERVAL
            yield
        except WebCaptureFetchError as exc:
            delay = _retry_seconds(exc.retry_after)
            if delay:
                slot.retry_at = time.monotonic() + delay
            raise
        finally:
            _network_slots.release()
    finally:
        slot.lock.release()


@dataclass(frozen=True, slots=True)
class FeedHttp:
    policy: PublicWebUrlPolicy
    fetcher: WebFetcher
    search: OnlineSearchProvider | None = None
    ncbi_api_key: str | None = None
    final_url: str | None = None
    etag: str | None = None
    last_modified: str | None = None

    def get(
        self, url: str, accept: str = ACCEPT, *, deadline: float | None = None,
    ) -> tuple[WebFetchResponse | None, str]:
        conditional = url == self.final_url
        response, chain = fetch_feed_url(
            url, self.policy, self.fetcher, accept=accept, deadline=deadline,
            etag=self.etag if conditional else None,
            last_modified=self.last_modified if conditional else None,
            request_slot=_host_slot,
        )
        return response, chain[-1]


class FeedAdapter(Protocol):
    def normalize(self, config: dict) -> dict: ...

    def fetch(self, config: dict, http: FeedHttp, *, discover: bool = False) -> FetchResult: ...


def _url(value, base: str = "") -> str | None:
    """Validate link syntax and literal IPs without resolving every article in a poll."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        target = normalize_web_url(urljoin(base, value.strip()))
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

    hidden = {"script", "style", "iframe", "svg", "form", "template", "noscript", "head"}
    blocks = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "section", "tr"}

    def __init__(self):
        super().__init__()
        self.skip = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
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


def _entry(
    url, *, title, guid="", summary="", authors=(), date="", identifiers=(),
    venue=None, pdf_url=None, categories=(),
) -> FeedEntry | None:
    if not url:
        return None
    raw_date = _squash(date, 160)
    names = tuple(filter(None, (_squash(_plain(a, 240), 240) for a in authors)))
    tags = list(dict.fromkeys(filter(None, (_squash(c, 160) for c in categories))))
    keys = normalize_feed_identifiers(
        [url, pdf_url] if pdf_url else [url],
        [v.strip() for v in identifiers if isinstance(v, str) and 0 < len(v) <= 4096],
    )
    local_id = guid.strip() if isinstance(guid, str) else ""
    return FeedEntry(
        guid=local_id or url,
        url=url, pdf_url=pdf_url, title=_squash(_plain(title, MAX_TITLE), MAX_TITLE) or url,
        summary=summary[:MAX_SUMMARY], authors=names,
        identifiers=tuple(key for key in keys if not key.startswith("url:")),
        venue=_squash(_plain(venue, MAX_TITLE), MAX_TITLE) or None,
        published_at=_date(raw_date) if raw_date else None, published_text=raw_date or None,
        extra={"categories": tags} if tags else {},
    )


_XML_PREAMBLE = rb"(?:\xef\xbb\xbf)?\s*(?:<\?xml\s+[^?]*\?>\s*)?"
_EXTERNAL_ID = rb'''(?:"[^"<>\[\]]*"|'[^'<>\[\]]*')'''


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

    depth = elements = attributes = 0
    try:
        events = safe_xml.iterparse(
            BytesIO(body), events=("start", "end"),
            forbid_dtd=True, forbid_entities=True, forbid_external=True,
        )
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


def _json(body: bytes) -> dict:
    _check_json_depth(body)
    try:
        value = json.loads(body.decode("utf-8-sig"))
    except (RecursionError, ValueError) as exc:
        raise ValueError("The publisher returned malformed JSON.") from exc
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object.")
    return value


def _text(node: ET.Element, path: str) -> str:
    found = node.find(path)
    if found is None:
        return ""
    return "".join(found.itertext()).strip()


def _content(node: ET.Element, path: str) -> str:
    found = node.find(path)
    if found is None:
        return ""
    if not len(found):
        return _plain(found.text)
    # Preserve block separation and suppress active elements in inline XHTML too.
    def visible(part):
        tag = part.tag.rpartition("}")[2].casefold()
        if tag in _Text.hidden:
            return
        if tag in _Text.blocks:
            yield "\n"
        yield part.text or ""
        for child in part:
            yield from visible(child)
            yield child.tail or ""
        if tag in _Text.blocks:
            yield "\n"

    return _plain("".join(visible(found)))


def _entries(items, decode, **metadata) -> FetchResult:
    entries = []
    skipped = 0
    for item in islice(items, MAX_ENTRIES):
        entry = decode(item)
        if entry is None:
            skipped += 1
        else:
            entries.append(entry)
    return FetchResult(entries=tuple(entries), skipped_count=skipped, **metadata)


class _Discovery(HTMLParser):
    def __init__(self, base: str):
        super().__init__()
        self.base = base
        self.links = {}

    def handle_starttag(self, tag, attrs):
        if tag != "link" or len(self.links) >= 16:
            return
        fields = {key: value or "" for key, value in attrs}
        media = fields.get("type", "").partition(";")[0].strip().lower()
        if media not in FEED_TYPES or "alternate" not in fields.get("rel", "").lower().split():
            return
        if url := _url(fields.get("href"), self.base):
            self.links[url] = {
                "url": url, "title": _squash(_plain(fields.get("title"), 160), 160) or url,
                "media_type": media,
            }


def _discover(body, final, http, deadline):
    parser = _Discovery(final)
    try:
        parser.feed(body[:512 * 1024].decode("utf-8", errors="replace"))
        parser.close()
    except (AssertionError, ValueError) as exc:
        raise ValueError("The website could not be read.") from exc
    public = public_feed_urls(parser.links, http.policy, deadline=deadline)
    links = [parser.links[url] for url in public]
    if not links:
        raise ValueError("The website did not declare a public RSS, Atom or JSON feed.")
    return FetchResult(
        title=urlsplit(final).hostname or final, site_url=final, final_url=final,
        discovered_feeds=tuple(links),
    )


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


def _atom(root, final):
    base = _base(final, root)

    def decode(item):
        guid = _text(item, ATOM + "id")
        entry_base = _base(base, item)
        url = _atom_link(item, entry_base) or _url(guid)
        return _entry(
            url, guid=guid, title=_content(item, ATOM + "title"),
            summary=_content(item, ATOM + "summary") or _content(item, ATOM + "content"),
            date=_text(item, ATOM + "published") or _text(item, ATOM + "updated"),
            authors=(_text(a, ATOM + "name") for a in item.findall(ATOM + "author")),
            venue=_text(item, ARXIV + "journal_ref") or _text(item, DC + "publisher"),
            categories=(c.get("term") for c in item.findall(ATOM + "category")),
            pdf_url=_atom_link(item, entry_base, pdf=True),
            identifiers=chain((guid,), _explicit(item)),
        )

    return _entries(
        root.iterfind(ATOM + "entry"), decode,
        title=_squash(_content(root, ATOM + "title"), 160),
        site_url=_atom_link(root, base),
    )


def _rss(root, channel, final):
    base = _base(_base(final, root), channel)

    def decode(item):
        permalink = item.find("guid")
        guid = _text(item, "guid")
        url = _url(_text(item, "link"), _base(base, item))
        if not url and permalink is not None and permalink.get("isPermaLink", "true") == "true":
            url = _url(guid)
        return _entry(
            url, guid=guid, title=_content(item, "title"),
            summary=_content(item, "description") or _content(
                item, "{http://purl.org/rss/1.0/modules/content/}encoded",
            ),
            date=_text(item, "pubDate") or _text(item, DC + "date"),
            authors=(a.text for a in item if a.tag in {"author", DC + "creator"}),
            categories=(c.text for c in item.findall("category")),
            venue=_text(item, DC + "publisher") or _text(item, "{*}publicationName"),
            identifiers=_explicit(item),
        )

    return _entries(
        channel.iterfind("item"), decode, title=_squash(_content(channel, "title"), 160),
        site_url=_url(_text(channel, "link"), base),
    )


def _json_feed(body, final):
    data = _json(body)
    version = data.get("version")
    title = _squash(_plain(data.get("title"), 160), 160)
    items = data.get("items")
    versioned = isinstance(version, str) and version.startswith("https://jsonfeed.org/version/")
    if not isinstance(items, list) or not (
        versioned or (title and all(isinstance(item, dict) for item in items))
    ):
        raise ValueError("Expected a JSON Feed with a version or title and a list of items.")

    def decode(item):
        if not isinstance(item, dict):
            return None
        authors = item.get("authors")
        guid = item.get("id")
        if not isinstance(guid, str) or not guid.strip():
            return None
        return _entry(
            _url(item.get("url"), final) or _url(item.get("external_url"), final),
            guid=guid, title=item.get("title"),
            summary=_plain(item.get("content_text") or item.get("summary")
                           or item.get("content_html")),
            authors=(a.get("name") for a in authors if isinstance(a, dict))
            if isinstance(authors, list) else (),
            date=item.get("date_published"), identifiers=[guid],
        )

    return _entries(
        items, decode, title=title,
        site_url=_url(data.get("home_page_url"), final),
    )


_HTML_ROOT = re.compile(
    _XML_PREAMBLE + rb"(?:<!--(?>.*?-->)\s*)*(?:<!doctype\s+html[\s>]|<html[\s/>])",
    re.IGNORECASE | re.DOTALL,
)


def _read_feed(url, http, *, discover, deadline):
    response, final = http.get(url, deadline=deadline)
    if response is None:
        return FetchResult(final_url=final, not_modified=True)
    body = response.body
    # Publishers sometimes serve their XML feed as text/html. Only a real
    # HTML document in an explicit preview can initiate link discovery.
    if re.match(rb"(?:\xef\xbb\xbf)?\s*\{", body):
        result = _json_feed(body, final)
    elif _HTML_ROOT.match(body):
        if discover:
            return _discover(body, final, http, deadline)
        raise ValueError("The publisher returned a website instead of a feed.")
    else:
        root = _xml(body)
        if root.tag == ATOM + "feed":
            result = _atom(root, final)
        elif root.tag == "rss" and (channel := root.find("channel")) is not None:
            result = _rss(root, channel, final)
        elif discover and root.tag in {"html", "{http://www.w3.org/1999/xhtml}html"}:
            return _discover(body, final, http, deadline)
        else:
            raise ValueError("Expected RSS 2.0, Atom 1.0 or a JSON Feed.")
    etag, modified = feed_validators(response.header("ETag"), response.header("Last-Modified"))
    return replace(
        result, title=result.title or urlsplit(final).hostname or final, final_url=final,
        etag=etag, last_modified=modified,
    )


def _fetch_feed(url: str, http: FeedHttp, *, discover: bool = False) -> FetchResult:
    deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS
    effective = http.final_url
    if (
        effective and effective != url and not discover
        and (not url.startswith("https:") or effective.startswith("https:"))
    ):
        try:
            return _read_feed(effective, http, discover=False, deadline=deadline)
        except (WebCaptureError, ValueError) as exc:
            # A temporary redirect may have expired. Retry the original without
            # validators, respecting the same deadline and publisher cooldown.
            if getattr(exc, "retry_after", None) or time.monotonic() >= deadline:
                raise
    return _read_feed(url, http, discover=discover, deadline=deadline)


def _query(config, *, optional=False, limit=2000):
    value = config.get("query", "")
    if not isinstance(value, str) or len(value) > limit or (not optional and not value.strip()):
        raise ValueError(f"Enter a search query of up to {limit} characters.")
    return value.strip()


class _Syndication:
    def normalize(self, config):
        url = _url(config.get("url"))
        if not url:
            raise ValueError("Enter a public HTTP or HTTPS feed URL.")
        return {"url": url}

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
        return replace(result, title="arXiv · " + label[:140])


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
    for section in article.findall("Abstract/AbstractText"):
        label = _squash(_plain(section.get("Label"), 160), 160)
        text = _plain("".join(section.itertext()))
        if text:
            sections.append(f"#### {label}\n\n{text}" if label else text)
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
            return FetchResult(title=title)
        root = _xml(
            request("efetch", "xml", id=",".join(ids[:limit])),
            allow_external_doctype_root="PubmedArticleSet",
        )
        if root.tag != "PubmedArticleSet" or root.find("ERROR") is not None:
            raise ValueError("PubMed did not return an article set.")
        return _entries(root.iterfind("PubmedArticle"), _pubmed_article, title=title)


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
            with _network_slots:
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

        return _entries(result.sources, decode, title=config["query"][:160])


ADAPTERS: Mapping[str, FeedAdapter] = {
    "rss_atom": _Syndication(), "arxiv": _Arxiv(), "pubmed": _Pubmed(), "web_watch": _WebWatch(),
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
