from __future__ import annotations

import asyncio
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import re
import socket
import ssl
import tempfile
import time
import urllib.request
import zlib
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from importlib.metadata import PackageNotFoundError, version
from inspect import Parameter, signature
from math import ceil
from pathlib import Path
from threading import Event, Lock
from typing import Protocol
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gunther import asset_service
from gunther.asset_service import (
    MAX_EXTRACTED_CHARACTERS,
    AssetService,
    AssetValidationError,
    _decode_text,
    _ReadableHtml,
)
from gunther.content import ParsedBlock
from gunther.database import session_scope
from gunther.documents import CHUNK_CHARS, MAX_ELEMENTS, ParsedDocument
from gunther.extraction import analysis_job_key
from gunther.knowledge_index import enqueue, enqueue_asset_parse
from gunther.llm import AnalysisNeedsModel
from gunther.models import (
    Asset,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    Revision,
    Source,
    WebSnapshot,
)
from gunther.portable_documents import IMAGE_LIMIT, html_document, image_type
from gunther.schemas import (
    AssetCaptureOut,
    CreateSourceInput,
    ImportCountsOut,
    ImportResultOut,
    WebCaptureInput,
    WebCaptureOut,
    WebSnapshotOut,
)
from gunther.service import KnowledgeService
from gunther.service_records import HOME_SCOPE
from gunther.source_identity import source_fingerprint

CONNECT_TIMEOUT_SECONDS = 5.0
TOTAL_TIMEOUT_SECONDS = 15.0
MAX_REDIRECTS = 5
MAX_WEB_URL_LENGTH = 4_096

try:
    _APP_VERSION = version("gunther-backend")
except PackageNotFoundError:
    _APP_VERSION = "0.1.5"

# The SEC fair-access policy requests an identifying User-Agent with a contact address.
_SEC_AGENT = f"Gunther/{_APP_VERSION} (local-first research workspace; contact@gunther.app)"
HOST_USER_AGENTS = {
    "data.sec.gov": _SEC_AGENT,
    "www.sec.gov": _SEC_AGENT,
}
MAX_WIRE_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
PDF_MEDIA_TYPE = "application/pdf"
PDF_HEADER = b"%PDF-"
PDF_FALLBACK_NOTE = "Saved the web page; the linked PDF needed separate access."
ALLOWED_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
DATA_TYPES = {"text/csv": ".csv", "application/json": ".json", "text/tab-separated-values": ".tsv"}
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CAPTURE_REUSED = "web_capture_reused"
_CAPTURE_PDF_FALLBACK = "web_capture_pdf_fallback"
_CAPTURE_REQUEST_CONFLICT = (
    "clientCaptureId is already associated with a different web capture request"
)
_RESERVED_HOST_SUFFIXES = (
    ".internal",
    ".invalid",
    ".local",
    ".localhost",
    ".onion",
    ".test",
    ".example",
    ".home.arpa",
)
_BLOCKED_IPV6_TRANSITION_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "::ffff:0:0/96",  # IPv4-mapped addresses can acquire IPv4 socket semantics.
        "64:ff9b::/96",  # Well-known NAT64 prefix.
        "64:ff9b:1::/48",  # Local-use NAT64 prefix.
        "2001::/32",  # Teredo embeds an IPv4 endpoint in an IPv6 address.
        "2002::/16",  # 6to4 embeds an IPv4 destination in an IPv6 address.
    )
)
# RFC 2544 benchmarking range used by local TUN Fake-IP resolvers (e.g. Clash/Surge/Mihomo).
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
# IPv6 ULA companion prefix paired with IPv4 Fake-IP by dual-stack TUN resolvers.
_ULA_IPV6_NETWORK = ipaddress.ip_network("fc00::/7")
_PROXY_SCHEMES = frozenset({"http", "https"})
_SOCKS_PROXY_SCHEMES = frozenset({"socks", "socks4", "socks4a", "socks5", "socks5h"})
_UNSUPPORTED_SOCKS_MESSAGE = (
    "System SOCKS proxy is configured, but SOCKS proxy support is unavailable. "
    "Enable HTTP proxy mode."
)
_NUMERIC_OR_HEX_LABEL = re.compile(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)")
_capture_locks_guard = Lock()
_capture_locks: dict[str, tuple[Lock, int]] = {}
_RequestSlot = Callable[[str, float], AbstractContextManager[None]]


class WebCaptureError(RuntimeError):
    pass


class WebCaptureValidationError(WebCaptureError):
    pass


class WebCaptureTooLargeError(WebCaptureValidationError):
    pass


class WebCaptureTimeoutError(WebCaptureError):
    pass


class WebCaptureFetchError(WebCaptureError):
    def __init__(
        self, message: str = "", *, status: int | None = None, retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class WebCaptureConflictError(WebCaptureError):
    pass


@dataclass(frozen=True, slots=True)
class ResolvedWebTarget:
    """One validated URL with its TCP destinations pinned in resolver order."""

    url: str
    scheme: str
    host: str
    port: int
    address: str
    request_target: str
    host_header: str
    allow_pdf: bool = False
    stop_event: Event | None = None
    max_wire_bytes: int | None = None
    max_response_bytes: int | None = None
    user_agent: str | None = None
    addresses: tuple[str, ...] = ()
    via_proxy: bool = False

    def __post_init__(self):
        if self.user_agent is not None and (
            not isinstance(self.user_agent, str)
            or not self.user_agent.isascii() or not self.user_agent.isprintable()
        ):
            raise WebCaptureValidationError("Invalid User-Agent header value")


@dataclass(frozen=True, slots=True)
class _NormalizedWebUrl:
    url: str
    scheme: str
    host: str
    port: int
    request_target: str
    host_header: str


@dataclass(frozen=True, slots=True)
class _WebCaptureIntent:
    normalized_url: str
    title: str | None
    notes: str
    knowledge_base_id: str | None
    fingerprint: str


@dataclass(frozen=True, slots=True)
class WebFetchResponse:
    """One response with the transfer and content encodings decoded."""

    status: int
    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        wanted = name.casefold()
        return next(
            (value for key, value in self.headers.items() if key.casefold() == wanted),
            None,
        )


@dataclass(frozen=True, slots=True)
class _PageReading:
    decoded: str
    text: str
    title: str | None
    pdf_url: str | None = None


class WebResolver(Protocol):
    def resolve(self, host: str, port: int) -> Sequence[str]: ...


class WebFetcher(Protocol):
    def fetch(
        self,
        target: ResolvedWebTarget,
        *,
        timeout_seconds: float,
        accept: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> WebFetchResponse: ...


class SystemWebResolver:
    """Resolve once; the resulting IP is passed explicitly to the connection."""

    def resolve(self, host: str, port: int) -> Sequence[str]:
        addresses: list[str] = []
        for _family, _type, _proto, _canonical, socket_address in socket.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM,
        ):
            address = str(socket_address[0])
            if address not in addresses:
                addresses.append(address)
        return addresses


def is_blocked_ipv6(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Reject deprecated site-local addresses and IPv4 transition mechanisms."""
    return isinstance(address, ipaddress.IPv6Address) and (
        address.is_site_local
        or any(address in network for network in _BLOCKED_IPV6_TRANSITION_NETWORKS)
    )


def _socks_proxy_supported() -> bool:
    return importlib.util.find_spec("socksio") is not None


def _is_legacy_ip_literal(host: str) -> bool:
    """Detect hex, octal, shorthand or integer IPv4/numeric literals rejected by ipaddress."""
    labels = host.split(".")
    if all(_NUMERIC_OR_HEX_LABEL.fullmatch(label) for label in labels):
        return True
    with suppress(OSError):
        socket.inet_aton(host)
        return True
    with suppress(OSError):
        socket.getaddrinfo(host, None, flags=socket.AI_NUMERICHOST)
        return True
    return False


def system_proxy_for(scheme: str, host: str) -> str | None:
    """Return the OS or environment proxy URL for a public scheme and host, if usable."""
    normalized_scheme = scheme.casefold()
    normalized_host = host.rstrip(".").casefold()
    if normalized_scheme not in {"http", "https"} or not normalized_host:
        return None
    if urllib.request.proxy_bypass(normalized_host):
        return None
    raw_proxies = urllib.request.getproxies()
    if not raw_proxies:
        return None
    proxies = {str(key).casefold(): value for key, value in raw_proxies.items()}
    # Check scheme and catch-all before macOS _scproxy's separate "socks" key so
    # HTTP/HTTPS mixed-port setups never trip the SOCKS-only error.
    keys = ("https", "all", "socks") if normalized_scheme == "https" else ("http", "all", "socks")
    saw_socks = False
    for key in keys:
        candidate = proxies.get(key)
        if not isinstance(candidate, str):
            continue
        candidate = candidate.strip()
        if not candidate:
            continue
        if key == "socks" and "://" not in candidate:
            candidate = f"socks5h://{candidate}"
        try:
            parts = urlsplit(candidate)
            proxy_scheme = parts.scheme.casefold()
            has_host = bool(parts.hostname)
            _ = parts.port
        except ValueError:
            continue
        if not has_host:
            continue
        if key == "socks" or proxy_scheme in _SOCKS_PROXY_SCHEMES:
            saw_socks = True
            if _socks_proxy_supported():
                if proxy_scheme in {"socks5", "socks5h"}:
                    return candidate
                if key == "socks" and proxy_scheme == "http":
                    return f"socks5h://{parts.netloc}"
            continue
        if proxy_scheme in _PROXY_SCHEMES:
            return candidate
    if saw_socks:
        raise WebCaptureValidationError(_UNSUPPORTED_SOCKS_MESSAGE)
    return None


def _public_address(value: str, *, allow_fake_ip: bool = False) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as error:
        raise WebCaptureValidationError("The URL resolved to an invalid address") from error
    if (
        allow_fake_ip
        and isinstance(address, ipaddress.IPv4Address)
        and address in _FAKE_IP_NETWORK
    ):
        return str(address)
    if (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or is_blocked_ipv6(address)
    ):
        raise WebCaptureValidationError(
            "Web capture only connects to publicly routable addresses"
        )
    return str(address)


def normalize_web_url(raw_url: str) -> _NormalizedWebUrl:
    """Canonicalize the request URL without doing DNS or making a network request."""

    value = raw_url.strip()
    if (
        not value
        or len(value) > MAX_WEB_URL_LENGTH
        or any(ord(character) < 32 for character in value)
    ):
        raise WebCaptureValidationError("The web URL is invalid")
    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.casefold()
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise WebCaptureValidationError("The web URL is invalid") from error
    if scheme not in {"http", "https"}:
        raise WebCaptureValidationError("Only http and https URLs can be captured")
    if parsed.username is not None or parsed.password is not None:
        raise WebCaptureValidationError("URLs containing user information are not allowed")
    if not host:
        raise WebCaptureValidationError("The web URL must contain a host")
    if "%" in host:
        raise WebCaptureValidationError("Scoped or encoded host addresses are not allowed")

    normalized_host = host.rstrip(".").casefold()
    try:
        literal_address = ipaddress.ip_address(normalized_host)
    except ValueError:
        try:
            normalized_host = normalized_host.encode("idna").decode("ascii")
        except UnicodeError as error:
            raise WebCaptureValidationError("The web URL host is invalid") from error
        labels = normalized_host.split(".")
        if (
            len(labels) < 2
            or len(normalized_host) > 253
            or _is_legacy_ip_literal(normalized_host)
            or any(
                not label
                or len(label) > 63
                or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) is None
                for label in labels
            )
        ):
            raise WebCaptureValidationError("The web URL host is invalid") from None
        if (
            normalized_host in {"home.arpa", "localhost"}
            or normalized_host.endswith(_RESERVED_HOST_SUFFIXES)
        ):
            raise WebCaptureValidationError("Reserved host names cannot be captured") from None
    else:
        normalized_host = str(literal_address)

    expected_port = 443 if scheme == "https" else 80
    if port is not None and port != expected_port:
        raise WebCaptureValidationError("Only the standard HTTP and HTTPS ports are allowed")

    encoded_path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    encoded_query = quote(parsed.query, safe="=&?/:@!$'()*+,;%-._~")
    display_host = f"[{normalized_host}]" if ":" in normalized_host else normalized_host
    canonical_url = urlunsplit((scheme, display_host, encoded_path, encoded_query, ""))
    return _NormalizedWebUrl(
        url=canonical_url,
        scheme=scheme,
        host=normalized_host,
        port=expected_port,
        request_target=f"{encoded_path}?{encoded_query}" if encoded_query else encoded_path,
        host_header=display_host,
    )


def _capture_intent(payload: WebCaptureInput) -> _WebCaptureIntent:
    normalized_url = normalize_web_url(payload.requested_url).url
    title = payload.title.strip() if payload.title and payload.title.strip() else None
    notes = payload.notes.strip()
    knowledge_base_id = (
        payload.knowledge_base_id.strip()
        if payload.knowledge_base_id and payload.knowledge_base_id.strip()
        else None
    )
    canonical = json.dumps(
        {
            "knowledgeBaseId": knowledge_base_id,
            "notes": notes,
            "title": title,
            "url": normalized_url,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return _WebCaptureIntent(
        normalized_url=normalized_url,
        title=title,
        notes=notes,
        knowledge_base_id=knowledge_base_id,
        fingerprint=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    )


def _resolve_domain_addresses(raw_addresses: Sequence[str]) -> list[str]:
    """Validate domain DNS answers, dropping IPv6 ULA companions in dual-stack Fake-IP TUN mode."""
    parsed: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for raw in raw_addresses:
        try:
            parsed.append(ipaddress.ip_address(raw))
        except ValueError as error:
            raise WebCaptureValidationError("The URL resolved to an invalid address") from error
    fake_v4 = [
        str(addr)
        for addr in parsed
        if isinstance(addr, ipaddress.IPv4Address) and addr in _FAKE_IP_NETWORK
    ]
    ula_v6_count = sum(
        1
        for addr in parsed
        if isinstance(addr, ipaddress.IPv6Address) and addr in _ULA_IPV6_NETWORK
    )
    if fake_v4 and len(fake_v4) + ula_v6_count == len(parsed):
        return fake_v4
    return [_public_address(raw, allow_fake_ip=True) for raw in raw_addresses]


class PublicWebUrlPolicy:
    """Validate the URL and every resolved address before a network connection."""

    def __init__(self, resolver: WebResolver, *, use_system_proxy: bool = True) -> None:
        self.resolver = resolver
        self.use_system_proxy = use_system_proxy

    def resolve(self, raw_url: str) -> ResolvedWebTarget:
        normalized = normalize_web_url(raw_url)
        try:
            literal_address = ipaddress.ip_address(normalized.host)
        except ValueError:
            literal_address = None

        if literal_address is not None:
            addresses = [_public_address(str(literal_address), allow_fake_ip=False)]
        else:
            if self.use_system_proxy and system_proxy_for(normalized.scheme, normalized.host):
                return ResolvedWebTarget(
                    url=normalized.url,
                    scheme=normalized.scheme,
                    host=normalized.host,
                    port=normalized.port,
                    address="",
                    addresses=(),
                    request_target=normalized.request_target,
                    host_header=normalized.host_header,
                    via_proxy=True,
                )
            try:
                addresses = list(self.resolver.resolve(normalized.host, normalized.port))
            except WebCaptureError:
                raise
            except TimeoutError as error:
                raise WebCaptureTimeoutError("The web host lookup timed out") from error
            except OSError as error:
                raise WebCaptureFetchError("The web host could not be resolved") from error
            if not addresses:
                raise WebCaptureFetchError("The web host did not resolve to an address")
            addresses = _resolve_domain_addresses(addresses)
        return ResolvedWebTarget(
            url=normalized.url,
            scheme=normalized.scheme,
            host=normalized.host,
            port=normalized.port,
            address=addresses[0],
            addresses=tuple(dict.fromkeys(addresses)),
            request_target=normalized.request_target,
            host_header=normalized.host_header,
        )


class _PinnedHttpsConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        target: ResolvedWebTarget,
        *,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(target.host, target.port, timeout=timeout, context=context)
        self._pinned_address = target.address

    def connect(self) -> None:
        self.sock = socket.create_connection(
            (self._pinned_address, self.port),
            self.timeout,
            self.source_address,
        )
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def _media_type(content_type: str) -> str:
    return content_type.partition(";")[0].strip().casefold()


def _fixed_body_length(status: int, header: Callable[[str], str | None]) -> int | None:
    if 100 <= status < 200 or status in (204, 304):
        return 0
    transfer = header("Transfer-Encoding")
    if transfer is not None:
        if transfer.lower() != "chunked":
            raise WebCaptureFetchError("The response uses an unsupported Transfer-Encoding")
        # The HTTP decoder checks chunked framing and ignores Content-Length.
        return None
    declared = header("Content-Length")
    if declared is None:
        return None
    try:
        size = int(declared)
    except ValueError as error:
        raise WebCaptureFetchError("The response Content-Length is invalid") from error
    if size < 0:
        raise WebCaptureFetchError("The response Content-Length is invalid")
    return size


def _check_body_length(expected: int | None, received: int) -> None:
    if expected is not None and received != expected:
        raise WebCaptureFetchError("The web response did not match its Content-Length")


def _content_encoding(header: str | None) -> str:
    return (header or "").strip().casefold() or "identity"


def _decode_transfer_body(
    response: http.client.HTTPResponse,
    connection: http.client.HTTPConnection,
    *,
    deadline: float,
    allow_pdf: bool = False,
    stop_event: Event | None = None,
    max_wire_bytes: int | None = None,
    max_response_bytes: int | None = None,
) -> bytes:
    if max_wire_bytes is None:
        max_wire_bytes = MAX_WIRE_BYTES
    if max_response_bytes is None:
        max_response_bytes = MAX_RESPONSE_BYTES
    pdf_limit = asset_service.MAX_PDF_INPUT_BYTES
    is_pdf = allow_pdf and _media_type(response.getheader("Content-Type") or "") == PDF_MEDIA_TYPE
    sniffing = allow_pdf and not is_pdf
    declared_size = _fixed_body_length(response.status, response.getheader)
    wire_limit = pdf_limit if is_pdf else max_wire_bytes
    if sniffing:
        wire_limit = max(wire_limit, pdf_limit)
    if declared_size is not None and declared_size > wire_limit:
        raise WebCaptureTooLargeError("The compressed web response is too large")

    encoding = _content_encoding(response.getheader("Content-Encoding"))
    if encoding == "identity":
        decompressor = None
    elif encoding == "gzip":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decompressor = zlib.decompressobj(zlib.MAX_WBITS)
    else:
        raise WebCaptureValidationError("The response uses an unsupported content encoding")

    wire_size = 0
    decoded = bytearray()
    while True:
        if stop_event and stop_event.is_set():
            raise WebCaptureFetchError("Web request stopped")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WebCaptureTimeoutError("The web response timed out")
        if connection.sock is not None:
            connection.sock.settimeout(max(0.001, remaining))
        chunk = response.read(min(READ_CHUNK_BYTES, wire_limit - wire_size + 1))
        finished = not chunk
        wire_size += len(chunk)

        # Read only enough decoded bytes to distinguish a PDF with a generic Content-Type.
        if sniffing and chunk:
            needed = len(PDF_HEADER) - len(decoded)
            if decompressor is None:
                decoded.extend(chunk[:needed])
                chunk = chunk[needed:]
            else:
                decoded.extend(decompressor.decompress(chunk, needed))
                chunk = decompressor.unconsumed_tail
            is_pdf = decoded.startswith(PDF_HEADER)
            sniffing = not is_pdf and PDF_HEADER.startswith(decoded)

        wire_limit = pdf_limit if is_pdf else max_wire_bytes
        if sniffing and not finished:
            wire_limit = max(wire_limit, pdf_limit)
        if max(wire_size, declared_size or 0) > wire_limit:
            raise WebCaptureTooLargeError("The compressed web response is too large")
        decoded_limit = pdf_limit if is_pdf else max_response_bytes
        if finished:
            break
        if decompressor is None:
            decoded.extend(chunk)
        else:
            budget = decoded_limit - len(decoded)
            decoded.extend(decompressor.decompress(chunk, max(1, budget + 1)))
            if decompressor.unconsumed_tail:
                raise WebCaptureTooLargeError("The expanded web response is too large")
        if len(decoded) > decoded_limit:
            raise WebCaptureTooLargeError("The expanded web response is too large")

    _check_body_length(declared_size, wire_size)
    if decompressor is not None:
        budget = decoded_limit - len(decoded)
        decoded.extend(decompressor.flush(budget + 1))
        if len(decoded) > decoded_limit:
            raise WebCaptureTooLargeError("The expanded web response is too large")
        if not decompressor.eof or decompressor.unused_data:
            raise WebCaptureFetchError("The compressed web response is malformed")
    return bytes(decoded)


def _valid_validator(name: str, value: str | None) -> bool:
    if not isinstance(value, str) or not value or len(value) > 256:
        return False
    if name == "if-none-match":
        # A single strong or weak opaque tag. A wildcard could mask every change.
        return re.fullmatch(r'(?:W/)?"[\x21\x23-\x7e\xa0-\xff]*"', value) is not None
    if name == "if-modified-since":
        try:
            return format_datetime(parsedate_to_datetime(value), usegmt=True) == value
        except (ValueError, TypeError, OverflowError, IndexError):
            return False
    return False


def feed_validators(
    etag: str | None, last_modified: str | None,
) -> tuple[str | None, str | None]:
    """Discard unusable validators independently, including on replay of old records."""
    return (
        etag if _valid_validator("if-none-match", etag) else None,
        last_modified if _valid_validator("if-modified-since", last_modified) else None,
    )


def _check_request_headers(accept: str | None, headers: Mapping[str, str] | None) -> None:
    # The transport owns Host, framing and credentials. Callers can supply validators.
    for name, value in (headers or {}).items():
        if not _valid_validator(name.casefold(), value):
            raise WebCaptureValidationError("Invalid web request validator")
    if accept is not None and (
        not isinstance(accept, str) or any(
            ord(char) < 32 or 127 <= ord(char) <= 159 or ord(char) > 255 for char in accept
        )
    ):
        raise WebCaptureValidationError("Invalid Accept header value")


class _HttpxRawStream:
    """Adapt uncoalesced httpx raw chunks to _decode_transfer_body's reader interface."""

    def __init__(
        self,
        response: httpx.Response,
        raw_iter: Iterable[bytes],
        *,
        deadline: float | None = None,
        stop_event: Event | None = None,
    ) -> None:
        self.status = response.status_code
        self._response = response
        self._headers = response.headers
        self._chunks = iter(raw_iter)
        self._buffer = bytearray()
        self._deadline = deadline
        self._stop_event = stop_event

    def getheader(self, name: str) -> str | None:
        values = self._headers.get_list(name)
        return ", ".join(values) if values else None

    def _check_active(self) -> None:
        if self._stop_event and self._stop_event.is_set():
            self._response.close()
            raise WebCaptureFetchError("Web request stopped")
        if self._deadline is not None and time.monotonic() >= self._deadline:
            self._response.close()
            raise WebCaptureTimeoutError("The web response timed out")

    def read(self, size: int) -> bytes:
        self._check_active()
        while not self._buffer:
            self._check_active()
            try:
                chunk = next(self._chunks)
            except StopIteration:
                break
            if chunk:
                self._buffer.extend(chunk)
        out = bytes(self._buffer[:size])
        del self._buffer[:size]
        return out


class _NullSocketConnection:
    sock = None


class PinnedHttpFetcher:
    """Connect to policy-approved IPs while keeping Host and TLS SNI intact."""

    def __init__(
        self,
        ssl_context: ssl.SSLContext | None = None,
        *,
        use_system_proxy: bool = True,
    ) -> None:
        self.ssl_context = ssl_context or ssl.create_default_context()
        self.use_system_proxy = use_system_proxy

    def _connect(self, target: ResolvedWebTarget, deadline: float) -> http.client.HTTPConnection:
        addresses = target.addresses or (target.address,)
        for attempt, address in enumerate(addresses, start=1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if target.stop_event and target.stop_event.is_set():
                raise WebCaptureFetchError("Web request stopped")
            timeout = min(CONNECT_TIMEOUT_SECONDS, remaining)
            connection: http.client.HTTPConnection
            if target.scheme == "https":
                connection = _PinnedHttpsConnection(
                    replace(target, address=address), timeout=timeout, context=self.ssl_context,
                )
            else:
                connection = http.client.HTTPConnection(address, target.port, timeout=timeout)
            # Connect explicitly: HTTPConnection.request would otherwise perform
            # the handshake and send the request within the same call.
            try:
                connection.connect()
                return connection
            except OSError:
                connection.close()
                if attempt == len(addresses):
                    raise
        raise WebCaptureTimeoutError("The web connection timed out")

    def _fetch_via_proxy(
        self,
        target: ResolvedWebTarget,
        *,
        proxy_url: str,
        deadline: float,
        accept: str,
        headers: Mapping[str, str] | None,
    ) -> WebFetchResponse:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WebCaptureTimeoutError("The web connection timed out")
        if target.stop_event and target.stop_event.is_set():
            raise WebCaptureFetchError("Web request stopped")
        request_headers = {
            "User-Agent": target.user_agent or "Gunther-WebCapture/1.0",
            "Accept": accept,
            "Accept-Encoding": "gzip, deflate",
            "Connection": "close",
            **(headers or {}),
        }
        timeout = httpx.Timeout(
            connect=min(CONNECT_TIMEOUT_SECONDS, remaining),
            read=remaining,
            write=remaining,
            pool=remaining,
        )
        try:
            with httpx.Client(
                proxy=proxy_url,
                follow_redirects=False,
                trust_env=False,
                verify=self.ssl_context,
                timeout=timeout,
            ) as client, client.stream("GET", target.url, headers=request_headers) as response:
                response_headers: dict[str, str] = {}
                for name, value in response.headers.raw:
                    key = name.decode("latin-1").casefold()
                    decoded_value = value.decode("latin-1")
                    if key in response_headers:
                        decoded_value = f"{response_headers[key]}, {decoded_value}"
                    response_headers[key] = decoded_value
                if not 200 <= response.status_code < 300:
                    return WebFetchResponse(
                        status=response.status_code, headers=response_headers, body=b"",
                    )
                adapter = _HttpxRawStream(
                    response,
                    response.iter_raw(),
                    deadline=deadline,
                    stop_event=target.stop_event,
                )
                body = _decode_transfer_body(
                    adapter, _NullSocketConnection(),  # type: ignore[arg-type]
                    deadline=deadline,
                    allow_pdf=target.allow_pdf,
                    stop_event=target.stop_event,
                    max_wire_bytes=target.max_wire_bytes,
                    max_response_bytes=target.max_response_bytes,
                )
                return WebFetchResponse(
                    status=response.status_code, headers=response_headers, body=body,
                )
        except WebCaptureError:
            raise
        except (httpx.TimeoutException, TimeoutError) as error:
            raise WebCaptureTimeoutError("The web response timed out") from error
        except (httpx.HTTPError, OSError, ssl.SSLError, zlib.error) as error:
            raise WebCaptureFetchError("The web page could not be fetched") from error

    def fetch(
        self,
        target: ResolvedWebTarget,
        *,
        timeout_seconds: float,
        accept: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> WebFetchResponse:
        deadline = time.monotonic() + timeout_seconds
        _check_request_headers(accept, headers)
        if accept is None:
            accept = "text/html, application/xhtml+xml, text/plain;q=0.9"
            if target.allow_pdf:
                accept += f", {PDF_MEDIA_TYPE}"
        if target.via_proxy:
            if not self.use_system_proxy:
                raise WebCaptureFetchError("System proxy is disabled for this request")
            proxy_url = system_proxy_for(target.scheme, target.host)
            if not proxy_url:
                raise WebCaptureFetchError("The configured system proxy is unavailable")
            return self._fetch_via_proxy(
                target, proxy_url=proxy_url, deadline=deadline, accept=accept, headers=headers,
            )
        connection = None
        try:
            connection = self._connect(target, deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WebCaptureTimeoutError("The web connection timed out")
            if target.stop_event and target.stop_event.is_set():
                raise WebCaptureFetchError("Web request stopped")
            if connection.sock is not None:
                connection.sock.settimeout(min(CONNECT_TIMEOUT_SECONDS, remaining))
            connection.request(
                "GET",
                target.request_target,
                headers={
                    "Host": target.host_header,
                    "User-Agent": target.user_agent or "Gunther-WebCapture/1.0",
                    "Accept": accept,
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "close",
                    **(headers or {}),
                },
            )
            response = connection.getresponse()
            response_headers: dict[str, str] = {}
            for name, value in response.getheaders():
                key = name.casefold()
                if key in response_headers:
                    value = f"{response_headers[key]}, {value}"
                response_headers[key] = value
            # Redirects, 304 and failures need only headers. Never inflate an error
            # document or let its body mask the server's Retry-After instruction.
            if not 200 <= response.status < 300:
                return WebFetchResponse(status=response.status, headers=response_headers, body=b"")
            body = _decode_transfer_body(
                response, connection, deadline=deadline, allow_pdf=target.allow_pdf,
                stop_event=target.stop_event,
                max_wire_bytes=target.max_wire_bytes,
                max_response_bytes=target.max_response_bytes,
            )
            return WebFetchResponse(status=response.status, headers=response_headers, body=body)
        except WebCaptureError:
            raise
        except TimeoutError as error:
            raise WebCaptureTimeoutError("The web response timed out") from error
        except (http.client.HTTPException, OSError, ssl.SSLError, zlib.error) as error:
            raise WebCaptureFetchError("The web page could not be fetched") from error
        finally:
            if connection is not None:
                connection.close()


class _HtmlMetadata(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.parts: list[str] = []
        self.pdf_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self.depth += 1
        if self.pdf_url is not None or tag not in {"meta", "link"}:
            return
        attributes = dict(attrs)
        if tag == "meta" and (attributes.get("name") or "").casefold() == "citation_pdf_url":
            self.pdf_url = (attributes.get("content") or "").strip() or None
        if (
            tag == "link"
            and "alternate" in (attributes.get("rel") or "").casefold().split()
            and _media_type(attributes.get("type") or "") == PDF_MEDIA_TYPE
        ):
            self.pdf_url = (attributes.get("href") or "").strip() or None

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "title" and self.depth:
            self.depth -= 1

    def handle_data(self, data: str) -> None:
        if self.depth:
            self.parts.append(data)

    def title(self) -> str:
        return " ".join(" ".join(self.parts).split())


def _redirect_url(
    target: ResolvedWebTarget, response: WebFetchResponse, redirect_count: int
) -> str | None:
    """Where a redirect response points, or None when the response is not a redirect."""

    if response.status not in REDIRECT_STATUSES:
        return None
    if redirect_count == MAX_REDIRECTS:
        raise WebCaptureValidationError("The web page redirected too many times")
    location = (response.header("location") or "").strip()
    if not location:
        raise WebCaptureFetchError("The redirect response has no Location header")
    try:
        redirected_url = urljoin(target.url, location)
    except ValueError as error:
        raise WebCaptureValidationError("The redirect URL is invalid") from error
    if len(redirected_url) > MAX_WEB_URL_LENGTH:
        raise WebCaptureValidationError("The redirect URL is too long")
    return redirected_url


def _checked_response_type(
    response: WebFetchResponse, *, allow_pdf: bool = False,
) -> tuple[str, str]:
    if not 200 <= response.status < 300:
        raise WebCaptureFetchError(f"The web page returned HTTP status {response.status}")
    content_type = (response.header("content-type") or "").strip()
    if len(content_type) > 160:
        raise WebCaptureValidationError("The response Content-Type is too long")
    if any(ord(character) < 32 for character in content_type):
        raise WebCaptureValidationError("The response Content-Type is invalid")
    if not response.body:
        raise WebCaptureValidationError("The web response is empty")
    media_type = (
        PDF_MEDIA_TYPE if response.body.startswith(PDF_HEADER) else _media_type(content_type)
    )
    if allow_pdf and media_type == PDF_MEDIA_TYPE:
        if response.status == 206 or response.header("Content-Range") is not None:
            raise WebCaptureFetchError("The web server returned a partial PDF")
        if len(response.body) > asset_service.MAX_PDF_INPUT_BYTES:
            raise WebCaptureTooLargeError("The PDF response is too large")
    elif len(response.body) > MAX_RESPONSE_BYTES:
        raise WebCaptureTooLargeError("The expanded web response is too large")
    return content_type or media_type, media_type


def _read_page(
    response: WebFetchResponse, content_type: str, media_type: str, *, allow_data_types=False,
) -> _PageReading:
    if media_type not in ALLOWED_CONTENT_TYPES and not (
        allow_data_types and media_type in DATA_TYPES
    ):
        raise WebCaptureValidationError("Only HTML, XHTML, and plain-text pages can be read")
    match = re.search(r"(?:^|;)\s*charset\s*=\s*[\"']?([^;\s\"']+)", content_type, re.I)
    charset = match[1] if match and len(match[1]) <= 40 else None
    decoded, _ = _decode_text(response.body, declared_encoding=charset)
    if media_type == "text/plain" or media_type in DATA_TYPES:
        return _PageReading(decoded, decoded.strip(), None)
    metadata = _HtmlMetadata()
    with suppress(AssertionError, ValueError):
        metadata.feed(decoded)
        metadata.close()
    readable_parser = _ReadableHtml()
    with suppress(AssertionError, ValueError):
        readable_parser.feed(decoded)
        readable_parser.close()
    return _PageReading(
        decoded, readable_parser.text().strip(), metadata.title() or None, metadata.pdf_url,
    )


def _fetch_response(
    url: str,
    policy: PublicWebUrlPolicy,
    fetcher: WebFetcher,
    *,
    deadline: float,
    allow_pdf: bool = False,
    chain: list[str] | None = None,
    stop_event: Event | None = None,
    accept: str | None = None,
    headers: Mapping[str, str] | None = None,
    max_wire_bytes: int | None = None,
    max_response_bytes: int | None = None,
    allow_downgrade: bool = True,
    request_slot: _RequestSlot | None = None,
    user_agent: str | None = None,
) -> tuple[ResolvedWebTarget, WebFetchResponse]:
    _check_request_headers(accept, headers)
    options = {}
    if accept is not None:
        options["accept"] = accept
    if headers is not None:
        options["headers"] = dict(headers)
    if options:
        # Existing injected transports can implement the original timeout-only
        # protocol. Determine support before sending, never retry a failed GET.
        params = signature(fetcher.fetch).parameters
        if not any(p.kind == Parameter.VAR_KEYWORD for p in params.values()):
            options = {name: value for name, value in options.items() if name in params}
    for redirect_count in range(MAX_REDIRECTS + 1):
        if time.monotonic() >= deadline:
            raise WebCaptureTimeoutError("The web page timed out")
        target = policy.resolve(url)
        contact = HOST_USER_AGENTS.get(target.host) if target.scheme == "https" else None
        target = replace(
            target, allow_pdf=allow_pdf, stop_event=stop_event,
            max_wire_bytes=max_wire_bytes, max_response_bytes=max_response_bytes,
            user_agent=contact or user_agent,
        )
        if stop_event and stop_event.is_set():
            raise WebCaptureFetchError("Web request stopped")
        if chain is not None:
            chain.append(target.url)
        # Hold only the current validated host's slot, including when a redirect
        # changes host. Record a cooldown before another request can enter it.
        with request_slot(target.host, deadline) if request_slot else nullcontext():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (stop_event and stop_event.is_set()):
                raise WebCaptureTimeoutError("The web page timed out")
            try:
                response = fetcher.fetch(target, timeout_seconds=remaining, **options)
            except WebCaptureError:
                raise
            except TimeoutError as error:
                raise WebCaptureTimeoutError("The web page timed out") from error
            except Exception as error:
                raise WebCaptureFetchError("The web page could not be fetched") from error
            if response.status in {429, 503}:
                raise WebCaptureFetchError(
                    f"The web page returned HTTP status {response.status}",
                    status=response.status, retry_after=response.header("Retry-After"),
                )
            if response.status == 304 and headers is not None and not options.get("headers"):
                raise WebCaptureFetchError("The publisher returned an unexpected 304 response")
        if stop_event and stop_event.is_set():
            raise WebCaptureFetchError("Web request stopped")
        if time.monotonic() >= deadline:
            raise WebCaptureTimeoutError("The web page timed out")
        redirected = _redirect_url(target, response, redirect_count)
        if redirected is not None:
            if (
                not allow_downgrade and target.scheme == "https"
                and normalize_web_url(redirected).scheme != "https"
            ):
                raise WebCaptureValidationError("A feed cannot redirect from HTTPS to HTTP")
            # A caller override belongs to its origin. The next hop gets its own policy.
            if user_agent:
                next_url = normalize_web_url(redirected)
                if (next_url.scheme, next_url.host) != (target.scheme, target.host):
                    user_agent = None
            # Validators belong exclusively to the first URL, even on the same host.
            if "headers" in options:
                options["headers"] = {}
            url = redirected
            continue
        if 200 <= response.status < 300:
            # Also enforce the contract on injected fetchers that return decoded bytes.
            declared = _fixed_body_length(response.status, response.header)
            identity = _content_encoding(response.header("Content-Encoding")) == "identity"
            wire_size = max(declared or 0, len(response.body) if identity else 0)
            if max_wire_bytes is not None and wire_size > max_wire_bytes:
                raise WebCaptureTooLargeError("The compressed web response is too large")
            if max_response_bytes is not None and len(response.body) > max_response_bytes:
                raise WebCaptureTooLargeError("The expanded web response is too large")
            if identity:
                _check_body_length(declared, len(response.body))
        return target, response
    raise WebCaptureValidationError("The web page redirected too many times")


# DNS and HTTP header reads can outlast a socket timeout. Match the two feed
# worker slots and keep a late resolver in its slot until the system call ends.
_feed_fetches = ThreadPoolExecutor(max_workers=2, thread_name_prefix="feed-http")


def public_feed_urls(
    urls: Iterable[str], policy: PublicWebUrlPolicy, *, deadline: float,
) -> list[str]:
    """Check discovery candidates once per endpoint within the preview deadline."""
    public = {}
    accepted = []
    for url in urls:
        target = normalize_web_url(url)
        endpoint = (target.host, target.port)
        if endpoint not in public:
            if time.monotonic() >= deadline:
                break
            pending = _feed_fetches.submit(policy.resolve, target.url)
            try:
                pending.result(timeout=max(0, deadline - time.monotonic()))
            except TimeoutError:
                pending.cancel()
                break
            except WebCaptureError:
                public[endpoint] = False
            else:
                public[endpoint] = True
        if public[endpoint]:
            accepted.append(url)
    return accepted


def fetch_feed_url(
    url: str,
    policy: PublicWebUrlPolicy,
    fetcher: WebFetcher,
    *,
    accept: str,
    etag: str | None = None,
    last_modified: str | None = None,
    max_wire_bytes: int = 2 * 1024 * 1024,
    max_response_bytes: int = 4 * 1024 * 1024,
    request_slot: _RequestSlot | None = None,
    deadline: float | None = None,
    user_agent: str | None = None,
) -> tuple[WebFetchResponse | None, list[str]]:
    """Fetch one bounded feed representation and its validated redirect chain."""
    if max_wire_bytes <= 0 or max_response_bytes <= 0:
        raise WebCaptureValidationError("Feed byte limits must be positive")
    etag, last_modified = feed_validators(etag, last_modified)
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    chain: list[str] = []
    timeout = time.monotonic() + TOTAL_TIMEOUT_SECONDS
    deadline = min(deadline, timeout) if deadline is not None else timeout
    stop = Event()
    pending = _feed_fetches.submit(
        _fetch_response, url, policy, fetcher, deadline=deadline, chain=chain, stop_event=stop,
        accept=accept, headers=headers, allow_downgrade=False, request_slot=request_slot,
        user_agent=user_agent,
        max_wire_bytes=max_wire_bytes, max_response_bytes=max_response_bytes,
    )
    try:
        _, response = pending.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError as error:
        stop.set()
        pending.cancel()
        raise WebCaptureTimeoutError("The feed request timed out") from error
    if response.status == 304:
        return None, chain
    if response.status != 200:
        raise WebCaptureFetchError(
            f"The feed returned HTTP status {response.status}", status=response.status,
        )
    if response.header("Content-Range") is not None or not response.body:
        raise WebCaptureFetchError("The feed response is partial or empty")
    return response, chain


@dataclass(frozen=True, slots=True)
class StagedWebPage:
    original_url: str
    final_url: str
    status: int
    content_type: str
    raw_bytes: bytes
    content_hash: str
    extracted_text: str
    title: str
    media_kind: str
    warnings: tuple[str, ...] = ()
    url_chain: tuple[str, ...] = ()
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC).replace(tzinfo=None))


def stage_web_page(
    url: str, policy: PublicWebUrlPolicy, fetcher: WebFetcher, *, allow_data_types: bool = True,
    stop_event: Event | None = None,
) -> StagedWebPage:
    """Acquire just the requested resource. Publishing it never follows secondary links."""
    chain = []
    target, response = _fetch_response(
        url, policy, fetcher, deadline=time.monotonic() + TOTAL_TIMEOUT_SECONDS,
        allow_pdf=True, chain=chain, stop_event=stop_event,
    )
    content_type, media = _checked_response_type(response, allow_pdf=True)
    warnings = ()
    if media == PDF_MEDIA_TYPE:
        if not response.body.startswith(PDF_HEADER):
            raise WebCaptureValidationError("The PDF header is missing")
        title = Path(_asset_file_name(target.url, media)).stem
        text = ""
        warnings = ("PDF text extraction is deferred until this file is saved.",)
    else:
        reading = _read_page(response, content_type, media, allow_data_types=allow_data_types)
        title, text = reading.title or target.host, reading.text
    return StagedWebPage(
        chain[0], target.url, response.status, content_type, response.body,
        hashlib.sha256(response.body).hexdigest(), text, title[:160], media,
        warnings, tuple(chain),
    )


def fetch_public_page(
    url: str,
    policy: PublicWebUrlPolicy,
    fetcher: WebFetcher,
    *,
    timeout: float = TOTAL_TIMEOUT_SECONDS,
) -> tuple[str, str | None]:
    """Read the text and title of a public page for Ask."""

    _, response = _fetch_response(url, policy, fetcher, deadline=time.monotonic() + timeout)
    page = _read_page(response, *_checked_response_type(response))
    return page.text, page.title


def _asset_file_name(final_url: str, media_type: str) -> str:
    candidate = Path(unquote(urlsplit(final_url).path)).name.strip() or "snapshot"
    if media_type == PDF_MEDIA_TYPE:
        return candidate if Path(candidate).suffix.casefold() == ".pdf" else f"{candidate}.pdf"
    desired_suffix = ".txt" if media_type == "text/plain" else ".html"
    if not Path(candidate).suffix:
        candidate += desired_suffix
    return candidate


def _timestamp(value: datetime) -> str:
    return f"{value.isoformat(timespec='milliseconds')}Z"


def _grouped_text_document(content: str) -> ParsedDocument:
    """Keep entire adjacent lines and their separators at exact source offsets."""
    # Every group except the last covers at least one passage and its share of
    # the element budget. Very long lines are split later by ParsedDocument.chunks.
    target = max(CHUNK_CHARS, ceil(len(content) / MAX_ELEMENTS))
    elements = []
    start = 0
    while start < len(content):
        newline = content.find("\n", start + target - 1)
        stop = len(content) if newline < 0 else newline + 1
        elements.append(ParsedBlock(
            content[start:stop], anchor={"charStart": start, "charEnd": stop},
        ))
        start = stop
    return ParsedDocument(
        elements, manifest={"schema": 1, "method": "local-text", "images": "unavailable"},
    )


async def _acquire_capture_lock(capture_id: str) -> Lock:
    with _capture_locks_guard:
        lock, users = _capture_locks.get(capture_id, (Lock(), 0))
        _capture_locks[capture_id] = (lock, users + 1)
    try:
        while not lock.acquire(blocking=False):
            await asyncio.sleep(0.01)
        return lock
    except BaseException:
        _drop_capture_lock_user(capture_id, lock)
        raise


def _drop_capture_lock_user(capture_id: str, lock: Lock) -> None:
    with _capture_locks_guard:
        active = _capture_locks.get(capture_id)
        if active is None:
            return
        active_lock, users = active
        if active_lock is not lock:
            raise RuntimeError("Web capture lock identity changed unexpectedly")
        if users == 1:
            del _capture_locks[capture_id]
        else:
            _capture_locks[capture_id] = (active_lock, users - 1)


def _release_capture_lock(capture_id: str, lock: Lock) -> None:
    lock.release()
    _drop_capture_lock_user(capture_id, lock)


@asynccontextmanager
async def _capture_lock(key: str | None) -> AsyncIterator[None]:
    if key is None:
        yield
        return
    lock = await _acquire_capture_lock(key)
    try:
        yield
    finally:
        _release_capture_lock(key, lock)


def _record_snapshot_event(
    session: Session, snapshot: WebSnapshot, *, action: str, key: str, reason: str,
) -> None:
    session.add(Revision(
        id=f"{action}:{key}",
        target_type="web_snapshot",
        target_id=snapshot.id,
        action=action,
        actor="user",
        reason=reason,
    ))


class WebCaptureService:
    def __init__(
        self,
        assets: AssetService,
        knowledge: KnowledgeService,
        resolver: WebResolver,
        fetcher: WebFetcher,
    ) -> None:
        self.assets = assets
        self.knowledge = knowledge
        self.policy = PublicWebUrlPolicy(resolver)
        self.fetcher = fetcher

    @staticmethod
    def _snapshot_out(snapshot: WebSnapshot) -> WebSnapshotOut:
        return WebSnapshotOut(
            original_url=snapshot.original_url,
            final_url=snapshot.final_url,
            captured_at=_timestamp(snapshot.captured_at),
            status=snapshot.status,
            content_type=snapshot.content_type,
            content_hash=snapshot.content_hash,
            asset_id=snapshot.asset_id,
        )

    @staticmethod
    def _receipt(session, client_capture_id):
        snapshot = session.scalar(select(WebSnapshot).where(
            WebSnapshot.client_capture_id == client_capture_id
        ))
        if snapshot is not None:
            return snapshot, snapshot.request_fingerprint
        alias = session.get(Revision, f"{_CAPTURE_REUSED}:{client_capture_id}")
        if alias is None:
            return None
        snapshot = session.get(WebSnapshot, alias.target_id)
        if snapshot is None:
            raise WebCaptureConflictError("clientCaptureId belongs to a deleted web capture")
        if alias.reason is None:
            raise WebCaptureFetchError("The stored web capture receipt is incomplete")
        return snapshot, alias.reason

    def _reuse_library_snapshot(
        self, intent: _WebCaptureIntent, client_capture_id: str | None, *urls: str,
        session: Session | None = None, content_hash: str | None = None,
    ) -> WebCaptureOut | None:
        base = intent.knowledge_base_id
        if session is None:
            if base is None:
                return None
            with session_scope(self.knowledge.sessions) as db:
                if client_capture_id is not None:
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                return self._reuse_library_snapshot(
                    intent, client_capture_id, *urls, session=db, content_hash=content_hash,
                )
        memberships = select(KnowledgeBaseSource.source_id)
        if base is None:
            # Staged Home captures belong to the unfiled Inbox.
            eligible = Source.id.not_in(memberships)
        else:
            library = session.get(KnowledgeBaseRecord, base)
            if library is None or library.trashed_at is not None:
                raise LookupError(f"Knowledge Base {base} was not found")
            eligible = Source.id.in_(memberships.where(
                KnowledgeBaseSource.knowledge_base_id == base,
            ))
        matches = [WebSnapshot.original_url.in_(urls), WebSnapshot.final_url.in_(urls)]
        if content_hash:
            matches.append(WebSnapshot.content_hash == content_hash)
        snapshot = session.scalar(
            select(WebSnapshot).join(Source)
            .where(eligible, Source.trashed_at.is_(None), or_(*matches))
            .order_by(WebSnapshot.captured_at, WebSnapshot.id)
            .limit(1)
        )
        if snapshot is None:
            return None
        if client_capture_id is not None:
            _record_snapshot_event(
                session, snapshot, action=_CAPTURE_REUSED,
                key=client_capture_id, reason=intent.fingerprint,
            )
            session.flush()
            if session.scalar(select(WebSnapshot.id).where(
                WebSnapshot.client_capture_id == client_capture_id,
            )) is not None:
                raise WebCaptureConflictError(_CAPTURE_REQUEST_CONFLICT)
        return self._duplicate_result(session, snapshot)

    def _replay(
        self, client_capture_id: str, intent: _WebCaptureIntent,
    ) -> WebCaptureOut | None:
        with session_scope(self.knowledge.sessions) as session:
            receipt = self._receipt(session, client_capture_id)
            if receipt is None:
                return None
            snapshot, fingerprint = receipt
            # v8 predates request fingerprints. Only the original URL is available.
            same_request = (
                normalize_web_url(snapshot.original_url).url == intent.normalized_url
                if fingerprint is None else fingerprint == intent.fingerprint
            )
            if not same_request:
                raise WebCaptureConflictError(_CAPTURE_REQUEST_CONFLICT)
            return self._duplicate_result(session, snapshot, idempotent_replay=True)

    def _duplicate_result(
        self, session: Session, snapshot: WebSnapshot, *, idempotent_replay: bool = False,
    ) -> WebCaptureOut:
        asset = session.get(Asset, snapshot.asset_id)
        source = session.get(Source, snapshot.source_id)
        if asset is None or source is None:
            raise WebCaptureFetchError("The stored web capture is incomplete")
        fallback = session.get(Revision, f"{_CAPTURE_PDF_FALLBACK}:{snapshot.id}")
        return WebCaptureOut(
            asset=self.assets._out(asset),
            import_result=ImportResultOut(
                source=self.knowledge._source_summary(session, source),
                created=ImportCountsOut(entities=0, assertions=0),
                extraction_mode=self.knowledge.extraction_mode,
                duplicate=True,
            ),
            snapshot=self._snapshot_out(snapshot),
            idempotent_replay=idempotent_replay,
            note=fallback.reason if fallback else None,
        )

    async def _fetch(
        self, url: str, *, deadline: float, allow_pdf: bool = False,
    ) -> tuple[ResolvedWebTarget, WebFetchResponse]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WebCaptureTimeoutError("The web capture timed out")
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    _fetch_response, url, self.policy, self.fetcher,
                    deadline=deadline, allow_pdf=allow_pdf,
                ),
                timeout=remaining,
            )
        except TimeoutError as error:
            raise WebCaptureTimeoutError("The web capture timed out") from error

    @staticmethod
    def _source_content(snapshot: WebSnapshot, readable: str, notes: str) -> str:
        metadata = (
            "# Web snapshot\n\n"
            f"Original URL: {snapshot.original_url}\n"
            f"Final URL: {snapshot.final_url}\n"
            f"Captured at: {_timestamp(snapshot.captured_at)}\n"
            f"HTTP status: {snapshot.status}\n"
            f"Content type: {snapshot.content_type}\n"
            f"SHA-256: {snapshot.content_hash}\n"
            f"Snapshot ID: {snapshot.id}"
        )
        sections = [metadata]
        if notes.strip():
            sections.append(f"## Your context\n\n{notes.strip()}")
        if readable.strip():
            available = max(0, MAX_EXTRACTED_CHARACTERS - len(metadata) - len(notes) - 64)
            sections.append(f"## Captured content\n\n{readable.strip()[:available]}")
        return "\n\n".join(sections)[:1_000_000]

    @staticmethod
    def _link_snapshot(
        session: Session, source: Source, snapshot: WebSnapshot, *, note: str | None = None,
    ) -> None:
        if source.asset_id is None:
            raise RuntimeError("The captured Source is missing its Asset")
        # Source creation holds the write transaction, which serializes this check with reuse.
        if snapshot.client_capture_id and session.get(
            Revision, f"{_CAPTURE_REUSED}:{snapshot.client_capture_id}",
        ) is not None:
            raise WebCaptureConflictError(_CAPTURE_REQUEST_CONFLICT)
        snapshot.source_id = source.id
        snapshot.asset_id = source.asset_id
        session.add(snapshot)
        if note is not None:
            _record_snapshot_event(
                session, snapshot, action=_CAPTURE_PDF_FALLBACK, key=snapshot.id, reason=note,
            )

    async def _save_pdf(
        self,
        body: bytes,
        file_name: str,
        title: str,
        intent: _WebCaptureIntent,
        snapshot: WebSnapshot,
    ) -> AssetCaptureOut:
        async def stream() -> AsyncIterator[bytes]:
            yield body

        def initialize_source(session: Session, source: Source) -> None:
            self._link_snapshot(session, source, snapshot)

        # Web snapshots have their own source identity. Identical bytes still share an Asset.
        return await self.assets.capture(
            stream(),
            title=title,
            kind="file",
            file_name=file_name,
            media_type=PDF_MEDIA_TYPE,
            knowledge_base_id=intent.knowledge_base_id,
            notes=intent.notes,
            expected_size=len(body),
            fingerprint=source_fingerprint(title, "file", snapshot.id),
            initialize_source=initialize_source,
        )

    async def _save_page(
        self,
        response: WebFetchResponse,
        page: _PageReading,
        media_type: str,
        file_name: str,
        title: str,
        intent: _WebCaptureIntent,
        snapshot: WebSnapshot,
        *,
        note: str | None,
    ) -> AssetCaptureOut:
        # Malformed HTML or a document over the parser limits can still yield readable text.
        document = None
        if media_type != "text/plain":
            with suppress(AssertionError, ValueError):
                document = await asyncio.to_thread(html_document, page.decoded, snapshot.final_url)
        if document is not None:
            deadline = time.monotonic() + 10
            downloaded: dict[str, str] = {}
            attempted: set[str] = set()
            total = 0
            for element in (e for e in document.elements if e.kind == "figure"):
                url = str(element.payload.get("imageUrl", ""))
                if url in downloaded:
                    element.payload["imageAssetId"] = downloaded[url]
                    continue
                if url in attempted:
                    continue
                if len(attempted) >= 8 or time.monotonic() >= deadline:
                    break
                attempted.add(url)
                try:
                    _, fetched = await self._fetch(url, deadline=deadline)
                    if (
                        not 200 <= fetched.status < 300
                        or len(fetched.body) > IMAGE_LIMIT
                        or total + len(fetched.body) > IMAGE_LIMIT
                    ):
                        continue
                    media = await asyncio.to_thread(image_type, fetched.body)
                    if not media:
                        continue
                    total += len(fetched.body)
                    retained = await self.assets.preserve_bytes(
                        fetched.body,
                        file_name=f"article-figure-{len(downloaded)}.{media.split('/')[-1]}",
                        media_type=media,
                    )
                    downloaded[url] = retained.id
                    element.payload["imageAssetId"] = retained.id
                except (WebCaptureError, AssetValidationError, TimeoutError):
                    continue
            missing = sum(
                e.kind == "figure" and not e.payload.get("imageAssetId") for e in document.elements
            )
            document.manifest.update(
                parser="gunther-html-v1",
                images="partial" if missing else "preserved",
                missingImages=missing,
            )
        asset = await self.assets.preserve_bytes(
            response.body, file_name=file_name, media_type=snapshot.content_type,
        )

        def initialize_source(session: Session, source: Source) -> None:
            source.asset_id = asset.id
            self._link_snapshot(session, source, snapshot, note=note)
            if media_type == "text/plain":
                return
            if document is None:
                # Default text indexing may exceed the same element limit as the HTML parser.
                reading = _grouped_text_document(source.content)
                parser = "gunther-web-text-v1"
                warning = "The HTML layout could not be preserved. Saved the available text."
            else:
                reading = document
                parser = "gunther-html-v1"
                warning = (
                    "Some article images were unavailable; their positions were retained."
                    if document.manifest["missingImages"] else None
                )
            self.knowledge.index.publish(
                session, source, reading.chunks(), parser=parser, warning=warning, document=reading,
            )

        imported = await asyncio.to_thread(
            self.knowledge.import_source,
            CreateSourceInput(
                title=title,
                kind="link",
                content=self._source_content(snapshot, page.text, intent.notes),
                knowledge_base_id=intent.knowledge_base_id,
            ),
            initialize_source=initialize_source,
        )
        return AssetCaptureOut(asset=self.assets._out(asset), import_result=imported)

    async def _capture_unlocked(
        self, intent: _WebCaptureIntent, client_capture_id: str | None,
    ) -> WebCaptureOut:
        library_id = intent.knowledge_base_id
        requested_url = intent.normalized_url
        if existing := await asyncio.to_thread(
            self._reuse_library_snapshot, intent, client_capture_id, requested_url,
        ):
            return existing

        deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS
        target, response = await self._fetch(requested_url, deadline=deadline, allow_pdf=True)
        landing_url = target.url
        content_type, media_type = _checked_response_type(response, allow_pdf=True)
        page = None
        note = None
        if media_type != PDF_MEDIA_TYPE:
            page = await asyncio.to_thread(_read_page, response, content_type, media_type)
            if page.pdf_url:
                try:
                    pdf_target, pdf = await self._fetch(
                        urljoin(landing_url, page.pdf_url), deadline=deadline, allow_pdf=True,
                    )
                    pdf_type, pdf_media = _checked_response_type(pdf, allow_pdf=True)
                    if pdf.status == 200 and pdf.body.startswith(PDF_HEADER):
                        target, response = pdf_target, pdf
                        content_type, media_type = pdf_type, pdf_media
                except (ValueError, WebCaptureError):
                    pass
                if media_type != PDF_MEDIA_TYPE:
                    note = PDF_FALLBACK_NOTE

        # Network reads can overlap. Serialize the final library check and save so
        # captures arriving through different URLs can converge on the same source.
        async with _capture_lock(f"library:{library_id}" if library_id else None):
            if existing := await asyncio.to_thread(
                self._reuse_library_snapshot, intent, client_capture_id,
                requested_url, landing_url, target.url,
            ):
                return existing

            snapshot = WebSnapshot(
                id=f"wbs_{uuid4().hex}",
                client_capture_id=client_capture_id,
                request_fingerprint=intent.fingerprint,
                original_url=requested_url,
                final_url=target.url,
                captured_at=datetime.now(UTC).replace(tzinfo=None),
                status=response.status,
                content_type=content_type,
                content_hash=hashlib.sha256(response.body).hexdigest(),
            )
            file_name = _asset_file_name(target.url, media_type)
            title = intent.title or (page.title if page else None)
            if media_type == PDF_MEDIA_TYPE:
                title = (title or Path(file_name).stem or target.host).strip()[:160]
                captured = await self._save_pdf(response.body, file_name, title, intent, snapshot)
            else:
                assert page is not None
                title = (title or target.host).strip()[:160]
                captured = await self._save_page(
                    response, page, media_type, file_name, title, intent, snapshot, note=note,
                )
            return WebCaptureOut(
                asset=captured.asset,
                import_result=captured.import_result,
                snapshot=self._snapshot_out(snapshot),
                note=note,
            )

    async def capture(
        self, payload: WebCaptureInput, *, internal_capture_id: str | None = None,
    ) -> WebCaptureOut:
        intent = _capture_intent(payload)
        client_capture_id = payload.client_capture_id
        if internal_capture_id is not None:
            if client_capture_id is not None or not (
                8 <= len(internal_capture_id) <= 128
                and re.fullmatch(r"[A-Za-z0-9_-]+:[A-Za-z0-9_-]+", internal_capture_id)
            ):
                raise WebCaptureValidationError("Expected a single namespaced internal capture ID")
            client_capture_id = internal_capture_id
        if not client_capture_id:
            return await self._capture_unlocked(intent, None)
        # Namespaced request IDs must never collide with the nested library lock.
        async with _capture_lock(f"request:{client_capture_id}"):
            if replay := await asyncio.to_thread(self._replay, client_capture_id, intent):
                return replay
            try:
                return await self._capture_unlocked(intent, client_capture_id)
            except (IntegrityError, WebCaptureConflictError):
                if replay := await asyncio.to_thread(self._replay, client_capture_id, intent):
                    return replay
                raise


class PublishedWebPage(WebCaptureOut):
    """A staged save must distinguish existing sources from those owned by Undo."""

    reused: bool = False


def publish_staged_web_page(
    session: Session,
    knowledge_service: KnowledgeService,
    asset_service: AssetService,
    staged: StagedWebPage,
    *,
    knowledge_base_id: str | None = None,
    client_capture_id: str | None = None,
) -> PublishedWebPage:
    """Attach the reviewed bytes and the reading in the caller's transaction."""
    from gunther.actions_store import _store_asset
    from gunther.asset_service import _safe_name

    digest = hashlib.sha256(staged.raw_bytes).hexdigest()
    if digest != staged.content_hash:
        raise WebCaptureConflictError("The staged web file changed after review")
    if knowledge_base_id == HOME_SCOPE:
        knowledge_base_id = None
    intent = _capture_intent(WebCaptureInput(
        url=staged.original_url, knowledge_base_id=knowledge_base_id,
        client_capture_id=client_capture_id,
    ))
    service = WebCaptureService(
        asset_service, knowledge_service, SystemWebResolver(), PinnedHttpFetcher(),
    )
    if client_capture_id and (receipt := service._receipt(session, client_capture_id)):
        prior, fingerprint = receipt
        if fingerprint != intent.fingerprint or (
            prior.client_capture_id == client_capture_id and prior.content_hash != digest
        ):
            raise WebCaptureConflictError(_CAPTURE_REQUEST_CONFLICT)
        replay = service._duplicate_result(session, prior, idempotent_replay=True)
        return PublishedWebPage(**replay.model_dump(), reused=True)
    final_url = normalize_web_url(staged.final_url).url
    if existing := service._reuse_library_snapshot(
        intent, client_capture_id, intent.normalized_url, final_url,
        session=session, content_hash=digest,
    ):
        return PublishedWebPage(**existing.model_dump(), reused=True)
    suffix = DATA_TYPES.get(staged.media_kind)
    name = _safe_name(
        "snapshot" + suffix if suffix else _asset_file_name(staged.final_url, staged.media_kind)
    )
    with tempfile.TemporaryDirectory() as directory:
        file = Path(directory) / name
        file.write_bytes(staged.raw_bytes)
        asset = _store_asset(session, file, staged.media_kind, asset_service, expected_hash=digest)
    if asset.content_hash != digest:
        raise WebCaptureConflictError("The managed web snapshot failed verification")
    snapshot = WebSnapshot(
        id=f"wbs_{uuid4().hex}", client_capture_id=client_capture_id,
        request_fingerprint=intent.fingerprint, original_url=intent.normalized_url,
        final_url=final_url, captured_at=staged.captured_at, status=staged.status,
        content_type=staged.content_type, content_hash=digest,
    )
    pdf = staged.media_kind == PDF_MEDIA_TYPE
    kind = "file" if pdf else "link"
    source = Source(
        id=f"src_{uuid4().hex}", title=staged.title, kind=kind, asset_id=asset.id,
        content=WebCaptureService._source_content(snapshot, staged.extracted_text, ""),
        content_hash=source_fingerprint(staged.title, kind, snapshot.id),
    )
    session.add(source)
    session.flush()
    WebCaptureService._link_snapshot(session, source, snapshot)
    if knowledge_base_id:
        knowledge_service._ensure_source_memberships(session, knowledge_base_id, [source.id])
    if pdf:
        enqueue_asset_parse(session, source.id)
    else:
        knowledge_service.index.add_source(session, source)
        job = enqueue(
            session, source.id, "extract_assertions",
            analysis_job_key(source.id, source.content_hash),
        )
        if knowledge_service.extractor is None:
            job.state, job.error = "needs_model", str(AnalysisNeedsModel())
    session.flush()
    return PublishedWebPage(
        asset=asset_service._out(asset),
        import_result=ImportResultOut(
            source=knowledge_service._source_summary(session, source),
            created=ImportCountsOut(entities=0, assertions=0),
            extraction_mode=knowledge_service.extraction_mode, duplicate=False,
        ),
        snapshot=WebCaptureService._snapshot_out(snapshot),
    )
