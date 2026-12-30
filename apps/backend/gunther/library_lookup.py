"""Search provenance and live library matches for web and feed evidence."""

import json
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import unquote, urlsplit

from sqlalchemy import func, or_, select, union_all
from sqlalchemy.orm import Session

from gunther.evidence import Evidence, EvidenceKey, KeyResultRefs, Tool
from gunther.models import (
    FeedItem,
    FeedItemKey,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    Source,
    SourcePaper,
    WebSnapshot,
    Work,
)
from gunther.online_search import SNIPPET_LIMIT
from gunther.papers import DOI, _clean_doi
from gunther.schemas import ConversationCitationOut, SearchedHitOut, UsedKeyResultOut
from gunther.service_records import HOME_SCOPE

MAX_SEARCHED = 20
MAX_SEARCHED_WEB = 12
# Only registered resolver routes can establish paper identity from a URL.
_DOI_HOSTS = {"doi.org", "dx.doi.org"}  # Current and legacy DOI resolvers.
_ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}  # Work resolver routes.
ARXIV_NUMBER = re.compile(
    r"(?P<work>[0-9]{4}\.[0-9]{4,5}|[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})(?:v[0-9]+)?",
    re.ASCII | re.IGNORECASE,
)
PUBMED_HOST = "pubmed.ncbi.nlm.nih.gov"  # The article path is the PMID.


def _canonical_url(url: str) -> str | None:
    # Web capture depends on the service that uses this lookup.
    from gunther.web_capture import WebCaptureValidationError, normalize_web_url

    try:
        return normalize_web_url(url).url
    except WebCaptureValidationError:
        return None


def _pmid(number: str) -> str | None:
    return f"pmid:{number}" if number.isascii() and number.isdecimal() else None


def _paper_identifier(value: str) -> str | None:
    """Parse a complete identifier field. A bare number has no namespace."""
    value = value.strip().casefold()
    if match := DOI.fullmatch(value.removeprefix("doi:").strip()):
        return f"doi:{_clean_doi(match[1])}"
    if match := ARXIV_NUMBER.fullmatch(value.removeprefix("arxiv:")):
        return f"arxiv:{match['work']}"
    if value.startswith("pmid:"):
        return _pmid(value[5:].strip())
    return None


def arxiv_resolver_number(url: str) -> str | None:
    """Keep the publisher's version and archive spelling for a validated resolver route."""
    parsed = urlsplit(url)
    if parsed.hostname not in _ARXIV_HOSTS:
        return None
    route, _, number = unquote(parsed.path.removeprefix("/")).removesuffix("/").partition("/")
    if route == "pdf":
        number = number.removesuffix(".pdf")
    if route in {"abs", "pdf", "html"} and ARXIV_NUMBER.fullmatch(number):
        return number
    return None


def _resolver_identifier(url: str) -> str | None:
    """Only an identifier resolver's own routes confer identity on a URL."""
    parsed = urlsplit(url)
    path = unquote(parsed.path.removeprefix("/"))
    if parsed.hostname in _DOI_HOSTS:
        return _paper_identifier(f"doi:{path}")
    if number := arxiv_resolver_number(url):
        return _paper_identifier(f"arxiv:{number}")
    if parsed.hostname == PUBMED_HOST:
        return _pmid(path.removesuffix("/"))
    return None


def normalize_feed_identifiers(urls: Sequence[str], identifiers: Sequence[str]) -> tuple[str, ...]:
    """Keep exact URL, DOI, arXiv and PMID matches in that order of preference."""
    keys: dict[str, None] = {}
    for value in urls:
        if value and (url := _canonical_url(value)):
            keys[f"url:{url}"] = None
    for value in identifiers:
        if not value:
            continue
        if key := _paper_identifier(value):
            keys[key] = None
        elif url := _canonical_url(value.removeprefix("url:")):
            keys[f"url:{url}"] = None
    for key in tuple(keys):
        if key.startswith("url:") and (identifier := _resolver_identifier(key[4:])):
            keys[identifier] = None
    return tuple(
        key for prefix in ("url:", "doi:", "arxiv:", "pmid:") for key in keys
        if key.startswith(prefix)
    )


def _identifiers(values: tuple[str | None, ...]) -> tuple[str, ...]:
    return normalize_feed_identifiers(
        [values[0]] if values and values[0] else [], [v for v in values[1:] if v],
    )


@dataclass(frozen=True, slots=True)
class _Placement:
    source_id: str
    library_id: str | None
    title: str | None
    keys: tuple[str, ...]


def _matches_by_key(
    session: Session, wanted: set[str], *, base_id: str | None = None,
) -> dict[str, list[_Placement]]:
    """Resolve a page of identifiers and their live placements in one SQL statement."""
    # Trash imports the artifact reader, which also uses this lookup.
    from gunther.trash import live_membership_source_ids

    if not wanted:
        return {}
    urls = {key[4:] for key in wanted if key.startswith("url:")}
    paper_keys = {key for key in wanted if not key.startswith("url:")}
    # A captured PubMed page can have no parsed paper metadata. Its canonical
    # landing URL still identifies it when the feed only supplies a PMID.
    for key in paper_keys:
        if key.startswith("pmid:"):
            for scheme in ("https", "http"):
                page = f"{scheme}://{PUBMED_HOST}/{key[5:]}"
                urls.update((page, page + "/"))

    candidates = []
    if urls:
        for column in (WebSnapshot.original_url, WebSnapshot.final_url):
            candidates.append(select(WebSnapshot.source_id).where(column.in_(urls)))
    if paper_keys:
        # The work index can find copies whose stored identifiers still need
        # normalization. A title can also group distinct papers into that work.
        candidates.append(
            select(SourcePaper.source_id)
            .join(Work, SourcePaper.work_id == Work.id)
            .where(Work.identifier.in_(paper_keys))
        )
        for prefix, field in (("doi:", SourcePaper.doi), ("arxiv:", SourcePaper.arxiv_id)):
            values = {key[len(prefix):] for key in paper_keys if key.startswith(prefix)}
            if values:
                candidates.append(
                    select(SourcePaper.source_id).where(func.lower(field).in_(values))
                )

    # Filter before the outer join so a restored source with only trashed
    # libraries receives exactly one unfiled row, just as it does in Inbox.
    live = live_membership_source_ids().add_columns(
        KnowledgeBaseSource.knowledge_base_id, KnowledgeBaseSource.created_at,
    ).subquery()
    query = (
        select(
            Source.id, live.c.knowledge_base_id, KnowledgeBaseRecord.title,
            WebSnapshot.original_url, WebSnapshot.final_url, SourcePaper.doi, SourcePaper.arxiv_id,
        )
        .select_from(Source)
        .outerjoin(WebSnapshot, WebSnapshot.source_id == Source.id)
        .outerjoin(SourcePaper, SourcePaper.source_id == Source.id)
        .outerjoin(live, live.c.source_id == Source.id)
        .outerjoin(KnowledgeBaseRecord, KnowledgeBaseRecord.id == live.c.knowledge_base_id)
        .where(
            Source.id.in_(union_all(*candidates)),
            Source.trashed_at.is_(None),
            or_(live.c.knowledge_base_id.is_(None), KnowledgeBaseRecord.id.is_not(None)),
        )
        .order_by(live.c.created_at, Source.id, live.c.knowledge_base_id)
    )
    if base_id is not None:
        query = query.where(live.c.knowledge_base_id == base_id)
    matches = defaultdict(list)
    for source_id, library_id, title, original, final, doi, arxiv in session.execute(query):
        # Only evidence from the source itself can establish a match.
        keys = normalize_feed_identifiers([original or "", final or ""], [doi or "", arxiv or ""])
        placement = _Placement(source_id, library_id, title, keys)
        for key in keys:
            if key in wanted:
                matches[key].append(placement)
    return matches


def _ranked_placements(
    keys: tuple[str, ...], matches: Mapping[str, list[_Placement]], receipts: Mapping[str, str],
) -> list[_Placement]:
    """Prefer the landing URL, then source-confirmed IDs. A contradiction vetoes either."""
    requested = set(keys)
    families = {key.partition(":")[0] for key in keys if not key.startswith("url:")}
    landing = keys[0] if keys and keys[0].startswith("url:") else None
    scores = {}
    candidates = {row: True for key in keys for row in matches.get(key, ())}
    # An attachment can confirm its exact capture, never another copy at that URL.
    for source_id, key in receipts.items():
        for row in matches.get(key, ()):
            if row.source_id == source_id:
                candidates.setdefault(row, False)
    for row, direct in candidates.items():
        comparable = {key for key in row.keys if key.partition(":")[0] in families}
        if comparable <= requested:
            scores[row] = (direct, landing in row.keys, len(comparable))
    return sorted(scores, key=scores.__getitem__, reverse=True)


@dataclass(frozen=True)
class FeedReference:
    item_id: str | None
    version: str | None
    identifiers: tuple[str, ...] = ()


def _feed_identities(session: Session, ids: set[str]):
    """Project just the card identity, aliases and capture receipts in one query."""
    if not ids:
        return {}
    aliases = select(func.json_group_array(FeedItemKey.key)).where(
        FeedItemKey.item_id == FeedItem.id,
    ).scalar_subquery()
    extra = func.iif(func.json_valid(FeedItem.extra_json), FeedItem.extra_json, "{}")
    identifiers = FeedItem.identifiers_json
    rows = select(
        FeedItem.id, FeedItem.version_digest, FeedItem.url, FeedItem.canonical_url,
        func.iif(func.json_valid(identifiers), identifiers, "[]").label("identifiers"),
        aliases.label("aliases"),
        func.json_quote(func.json_extract(extra, "$._captures")).label("captures"),
    ).where(FeedItem.id.in_(ids))
    return {row.id: row for row in session.execute(rows)}


def batch_library_matches(
    session: Session, references: Mapping[str, FeedReference], *, base_id: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Rank live placements for each reference, keeping historical versions separate."""
    live = _feed_identities(session, {r.item_id for r in references.values() if r.item_id})
    keys, receipts = {}, {}
    for ref, saved in references.items():
        fields = list(saved.identifiers)
        receipts[ref] = {}
        row = live.get(saved.item_id)
        if row and (saved.version is None or saved.version == row.version_digest):
            fields.extend((row.url, row.canonical_url, *json.loads(row.aliases)))
            identifiers = json.loads(row.identifiers)
            if isinstance(identifiers, list):
                fields.extend(value for value in identifiers if isinstance(value, str))
            captures = json.loads(row.captures)
            if isinstance(captures, dict):
                receipts[ref] = {
                    source: f"url:{url}" for source, value in captures.items()
                    if isinstance(value, str) and (url := _canonical_url(value))
                }
        keys[ref] = normalize_feed_identifiers((), fields)
    wanted = {key for group in keys.values() for key in group}
    wanted.update(key for group in receipts.values() for key in group.values())
    matches = _matches_by_key(session, wanted, base_id=base_id)
    result = {}
    for ref, group in keys.items():
        result[ref] = [
            {
                "source_id": row.source_id,
                "knowledge_base_id": row.library_id,
                "library_title": row.title,
                "in_inbox": row.library_id is None,
            }
            for row in _ranked_placements(group, matches, receipts[ref])
        ]
    return result


def resolve_library_sources(
    session: Session, base_id: str, item_identifiers: Iterable[tuple[str | None, ...]],
) -> dict[tuple[str | None, ...], str]:
    """Batch live matches for items given as a URL followed by explicit identifiers."""
    if base_id == HOME_SCOPE:
        return {}
    requests = {values: _identifiers(values) for values in dict.fromkeys(item_identifiers)}
    wanted = {key for keys in requests.values() for key in keys}
    matches = _matches_by_key(session, wanted, base_id=base_id)
    result = {}
    for values, keys in requests.items():
        for key in keys:
            if key in matches:
                result[values] = matches[key][0].source_id
                break
    return result


def annotate_library_sources(
    session: Session, base_id: str, items: Iterable[ConversationCitationOut | SearchedHitOut],
) -> None:
    """Enrich deserialized evidence for the API without changing its stored payload."""
    web, feeds = [], []
    references = {}
    for item in items:
        if item.kind not in {"web", "feed"}:
            continue
        item.library_source_id = None
        if base_id == HOME_SCOPE:
            continue
        fields: list[object] = []
        if isinstance(item, ConversationCitationOut):
            metadata = item.source_metadata
            fields.append(item.work_identifier)
            fields.extend(metadata.get(key) for key in (
                "work_identifier", "doi", "arxiv_id", "arxivId",
            ))
            version = metadata.get("feedVersion")
        else:
            version = item.feed_version
        identifiers = tuple(field for field in fields if isinstance(field, str) and field)
        if item.kind == "web":
            web.append((item, (item.url, *identifiers)))
        else:
            ref = str(len(feeds))
            references[ref] = FeedReference(
                item.feed_item_id, version if isinstance(version, str) else None,
                (item.url or "", *identifiers),
            )
            feeds.append((item, ref))
    matches = resolve_library_sources(session, base_id, (values for _, values in web))
    for item, values in web:
        item.library_source_id = matches.get(values)
    placements = batch_library_matches(session, references, base_id=base_id)
    for item, ref in feeds:
        if placements[ref]:
            item.library_source_id = placements[ref][0]["source_id"]


@dataclass(frozen=True)
class SearchHit:
    item: Evidence
    query: str
    # When the search has no grading decision, use membership in the run's pool.
    kept: bool | None = None


def track_search(tool: Tool, searched: list[SearchHit]) -> Tool:
    """Record the tool's discoveries without changing what the caller sees."""

    def run(query: str) -> list[Evidence]:
        found = tool.run(query)
        searched.extend(SearchHit(item, query) for item in found)
        return found

    return replace(tool, run=run)


def _hit_key(item: Evidence) -> EvidenceKey:
    if item.kind == "feed" and (item_id := getattr(item.citation, "feed_item_id", None)):
        return ("feed", item_id, "")
    if item.kind == "web" and item.url:
        return (item.kind, _canonical_url(item.url) or item.url, "")
    source = getattr(item.citation, "source_id", None)
    block = getattr(item.citation, "block_id", None)
    return (item.kind, source, block) if source and block else item.key


def pack_searched(
    hits: Iterable[SearchHit], cited: Iterable[Evidence], kept_keys: Collection[EvidenceKey] = (),
) -> list[SearchedHitOut]:
    """Keep external discoveries in search order, then fill remaining slots from the library."""
    from gunther.web_capture import MAX_WEB_URL_LENGTH

    used = {_hit_key(item) for item in cited}
    distinct: dict[EvidenceKey, tuple[SearchHit, bool]] = {}
    for hit in hits:
        key = _hit_key(hit.item)
        if key in used:
            continue
        kept = hit.kept if hit.kept is not None else hit.item.key in kept_keys
        previous = distinct.get(key)
        # A lookup's query and decision take precedence over a whole-source reading.
        if previous is None or (bool(hit.query), kept) > (bool(previous[0].query), previous[1]):
            distinct[key] = (hit, kept)
    external, library = [], []
    web_count = 0
    for pair in distinct.values():
        kind = pair[0].item.kind
        if kind == "library":
            library.append(pair)
        elif kind == "feed":
            external.append(pair)
        elif kind == "web" and web_count < MAX_SEARCHED_WEB:
            web_count += 1
            external.append(pair)
    packed = []
    for hit, kept in [*external, *library][:MAX_SEARCHED]:
        item = hit.item
        url = item.url
        source_id = getattr(item.citation, "source_id", None) or None
        feed_id = version = None
        if item.kind == "feed":
            from gunther.feed_adapters import _url

            url = _url(url)
            source_id = None
            feed_id = getattr(item.citation, "feed_item_id", None)
            metadata = getattr(item.citation, "source_metadata", None)
            if isinstance(metadata, Mapping):
                version = metadata.get("feedVersion")
        # Keep the same text bounds as web search and Studio passage locators.
        packed.append(
            SearchedHitOut(
                kind=item.kind, title=item.title[:200],
                url=url if url and len(url) <= MAX_WEB_URL_LENGTH else None,
                source_id=source_id, feed_item_id=feed_id,
                feed_version=version if isinstance(version, str) else None,
                locator=item.locator[:240], snippet=item.text[:SNIPPET_LIMIT],
                query=hit.query[:400], kept=kept,
            )
        )
    return packed


def pack_key_results(results: KeyResultRefs, cited: Iterable[Evidence]) -> list[UsedKeyResultOut]:
    reading = {item.key: number for number, item in enumerate(cited, 1)}
    return [
        UsedKeyResultOut(
            id=result_id, text=text, refs=sorted(reading[key] for key in refs if key in reading),
        )
        for result_id, (text, refs) in results.items()
    ]
