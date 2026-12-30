"""Feed protocol and reading regressions. Every request uses a deterministic offline transport."""

import json
from dataclasses import replace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from gunther import feed_adapters as feeds
from gunther.feed_adapters import (
    ADAPTERS,
    FeedBridgeConfig,
    FeedHttp,
    arxiv_html_url,
    discover_and_preview,
    extract_html_lang,
    extract_jats_blocks,
    extract_jats_document,
    extract_structured_blocks_ex,
    filter_block_resources,
    pmc_fulltext_url,
    reader_capability_for,
)
from gunther.feed_catalog import catalog_by_id, load_catalog
from gunther.library_lookup import normalize_feed_identifiers
from gunther.online_search import TavilySearch
from gunther.schemas import FeedContentBlockOut
from gunther.web_capture import (
    HOST_USER_AGENTS,
    PublicWebUrlPolicy,
    WebCaptureValidationError,
    WebFetchResponse,
)

BASE = "https://reading.example.org"
BRIDGE = "http://127.0.0.1:1200"


class Transport:
    def __init__(self):
        self.targets = []
        self.responses = []

    def resolve(self, host, port):
        return ["93.184.216.34"]

    def fetch(self, target, **kwargs):
        self.targets.append(target)
        return self.responses.pop(0)

    def respond(self, data):
        if isinstance(data, dict):
            data = json.dumps(data)
        if isinstance(data, str):
            data = data.encode()
        self.responses.append(WebFetchResponse(200, {}, data))

    @property
    def params(self):
        return parse_qs(urlsplit(self.targets[-1].url).query)


@pytest.fixture
def http(monkeypatch):
    transport = Transport()
    monkeypatch.setattr(feeds, "HOST_INTERVAL", 0)
    monkeypatch.setattr(feeds, "_hosts", {})
    return FeedHttp(PublicWebUrlPolicy(transport), transport)


def poll(http, adapter, **config):
    source = ADAPTERS[adapter]
    return source.fetch(source.normalize(config), http)


@pytest.mark.parametrize(("fixture", "channel", "reference"), [
    ("bioRxiv", "Biology", "dc"), ("NEJM", "Clinical reports", "prism"),
    ("BIS", "Working papers", "about"),
])
def test_rss1_named_fields_and_identity(http, fixture, channel, reference):
    destination = BASE + "/papers/42"
    link = "" if reference == "about" else "<link>/papers/42</link>"
    publisher = "<dc:publisher>" + fixture + "</dc:publisher>" if reference == "dc" else ""
    http.fetcher.respond(f"""<rdf:RDF
        xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        xmlns="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/"
        xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/"
        xmlns:content="http://purl.org/rss/1.0/modules/content/">
      <channel rdf:about="{BASE}/feed"><title>{channel}</title><link>/</link></channel>
      <item rdf:about="{destination}">{link}<title>Results</title>
        <description>Short summary</description>
        <content:encoded><![CDATA[<p>First section</p><p>Second section</p>]]></content:encoded>
        <dc:creator>One</dc:creator><dc:creator>Two</dc:creator>{publisher}
        <dc:language>eng</dc:language><dc:identifier>10.1234/item</dc:identifier>
        <prism:publicationName>{fixture}</prism:publicationName>
        <prism:doi>10.1234/item</prism:doi><prism:url>https://doi.org/10.1234/second</prism:url>
        <prism:publicationDate>2026-01-02</prism:publicationDate>
      </item></rdf:RDF>""")
    result = discover_and_preview(BASE + "/feed", http)
    entry, = result.entries
    assert result.title == channel and entry.url == destination
    assert entry.authors == ("One", "Two") and entry.venue == fixture
    assert entry.published_at.date().isoformat() == "2026-01-02"
    assert {"doi:10.1234/item", "doi:10.1234/second"} <= set(entry.identifiers)
    assert entry.summary == "Short summary" and entry.language == "en" and entry.depth == "body"
    assert [b["text"] for b in entry.blocks] == ["First section", "Second section"]


@pytest.mark.parametrize("limit", [1, 2])
def test_rdf_joins_bases_and_orders_subjects_before_limit(http, monkeypatch, limit):
    monkeypatch.setattr(feeds, "MAX_ENTRIES", limit)
    http.fetcher.respond(f"""<rdf:RDF
        xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        xmlns="http://purl.org/rss/1.0/" xml:base="{BASE}/site/">
      <channel xml:base="orders/"><title>Channel</title>
        <items xml:base="../"><rdf:Seq xml:base="papers/">
          <rdf:li rdf:resource="index#two"/><rdf:li xml:base="index" rdf:resource="#one"/>
        </rdf:Seq></items>
      </channel>
      <item xml:base="papers/index" rdf:about="#one">
        <title>First</title><link>one</link>
      </item>
      <item rdf:about="papers/index#two"><title>Second</title><link>papers/two</link></item>
    </rdf:RDF>""")
    result = discover_and_preview(BASE + "/feed", http)
    assert [e.title for e in result.entries] == ["Second", "First"][:limit]
    assert [e.guid for e in result.entries] == [
        BASE + "/site/papers/index#two", BASE + "/site/papers/index#one",
    ][:limit]
    assert result.incomplete == (limit == 1)


def test_rdf_sequence_accepts_unqualified_resources_and_prefers_qualified_values(http):
    http.fetcher.respond(f"""<rdf:RDF xmlns="http://purl.org/rss/1.0/"
      xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xml:base="{BASE}/">
      <channel><title>Reports</title><items><rdf:Seq>
        <rdf:li resource="second"/>
        <rdf:li rdf:resource="first" resource="second"/>
      </rdf:Seq></items></channel>
      <item rdf:about="first"><title>First</title></item>
      <item rdf:about="second"><title>Second</title></item>
    </rdf:RDF>""")
    result = discover_and_preview(BASE + "/feed", http)
    assert [item.url for item in result.entries] == [BASE + "/second", BASE + "/first"]
    assert result.skipped_count == 0


def test_rdf_without_a_sequence_preserves_document_order(http):
    http.fetcher.respond(f"""<rdf:RDF xmlns="http://purl.org/rss/1.0/"
      xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xml:base="{BASE}/">
      <channel><title>Reports</title></channel>
      <item rdf:about="z"><title>Z</title></item>
      <item rdf:about="a"><title>A</title></item>
    </rdf:RDF>""")
    result = discover_and_preview(BASE + "/feed", http)
    assert [e.guid for e in result.entries] == [BASE + "/z", BASE + "/a"]


def test_rdf_bridge_strips_reflections_before_resolving_rdf_about(http):
    client = replace(http, bridge=FeedBridgeConfig(BRIDGE, "demo-key"))
    http.fetcher.respond(f"""<rdf:RDF
        xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        xmlns="http://purl.org/rss/1.0/">
      <channel><title>Results</title></channel>
      <item rdf:about="{BASE}/demo%2Dkey"><title>Private</title></item>
      <item rdf:about="{BASE}/visible"><title>Visible</title>
      <description><![CDATA[<p>demo-<b>key</b></p>]]></description></item>
    </rdf:RDF>""")
    result = discover_and_preview("rsshub://papers", client)
    entry, = result.entries
    assert entry.url == BASE + "/visible" and result.skipped_count == 1
    assert "demo" not in repr(result)


@pytest.mark.parametrize(("scope", "clause"), [
    ("all", ""), ("preprints", " AND SRC:PPR"), ("exclude_preprints", " AND NOT SRC:PPR"),
    ("peer_reviewed", " AND NOT SRC:PPR"),
])
def test_europe_pmc_search_and_oa_metadata(http, scope, clause):
    record = {
        "id": "1122", "source": "MED", "title": "Clinical trial",
        "abstractText": "<h3>Methods</h3><p>Two groups.</p><h3>Findings</h3><p>More data.</p>",
        "authorList": {"author": [{"fullName": "One"}, {"firstName": "Two", "lastName": "B"}]},
        "journalInfo": {"journal": {"title": "Journal"}},
        "firstPublicationDate": "2026-01-01", "doi": "10.1234/STUDY",
        "pmid": "1122", "pmcid": "PMC1122", "isOpenAccess": "Y", "language": "eng",
        "citedByCount": 13, "fullTextUrlList": {"fullTextUrl": [
            {"documentStyle": "pdf", "availabilityCode": "OA", "url": "http://127.0.0.1/x"},
            {"documentStyle": "pdf", "availabilityCode": "OA", "url": BASE + "/paper.pdf"},
        ]},
    }
    http.fetcher.respond({"resultList": {"result": [record]}})
    result = poll(
        http, "europe_pmc", query="test OR trial", scope=scope, openAccessOnly=True, max_results=31,
    )
    args = http.fetcher.params
    assert args["query"] == ["((test OR trial)" + clause + " AND OPEN_ACCESS:Y) sort_date:y"]
    assert "sort_date" not in args
    expected = "exclude_preprints" if scope == "peer_reviewed" else scope
    assert result.resolved_config["scope"] == expected
    assert args["pageSize"] == ["30"] and args["resultType"] == ["core"]
    entry, = result.entries
    assert result.suggested_category == "papers" and entry.venue == "Journal"
    assert entry.language == "en" and entry.depth == "abstract"
    assert entry.authors == ("One", "Two B") and entry.pdf_url == BASE + "/paper.pdf"
    assert entry.extra == {"pmcid": "PMC1122", "openAccess": True, "citedByCount": 13}
    assert {"pmcid:PMC1122", "pmid:1122", "doi:10.1234/study"} <= set(entry.identifiers)
    assert [b["kind"] for b in entry.blocks] == ["heading", "paragraph", "heading", "paragraph"]


def test_openalex_rebuilds_abstract_in_position_order_and_keeps_provenance(http):
    http.fetcher.respond({"results": [{
        "id": "https://openalex.org/W1", "title": "A paper", "doi": "https://doi.org/10.1234/ABC",
        "abstract_inverted_index": {"test": [1, 3], "A": [0], "second": [2]},
        "primary_location": {
            "source": {"display_name": "Review"}, "landing_page_url": BASE + "/study",
        },
        "authorships": [{"author": {"display_name": "First"}}], "language": "zh-CN",
        "publication_date": "2026-02-03", "open_access": {"is_oa": True},
        "cited_by_count": 42, "best_oa_location": {"pdf_url": BASE + "/open.pdf"},
    }]})
    result = poll(http, "openalex", query="growth", openAccessOnly=True, sortBy="cited")
    assert http.fetcher.params["filter"] == ["has_abstract:true,is_oa:true"]
    assert http.fetcher.params["sort"] == ["cited_by_count:desc"]
    entry, = result.entries
    assert entry.summary == "A test second test" and entry.blocks[0]["text"] == entry.summary
    assert entry.pdf_url == BASE + "/open.pdf" and entry.venue == "Review"
    assert entry.language == "zh" and entry.authors == ("First",)
    assert entry.extra["citedByCount"] == 42 and entry.extra["openAccess"]
    assert "doi:10.1234/abc" in entry.identifiers and entry.depth == "abstract"


def test_openalex_nested_ids_and_public_work_fallback(http):
    work = "https://openalex.org/W42"
    http.fetcher.respond({"results": [
        {"id": work, "ids": {
            "pmcid": "PMC42", "pmid": "https://pubmed.ncbi.nlm.nih.gov/42/",
            "doi": "https://doi.org/10.1234/Work",
        }},
        {"id": work + "1", "ids": {"pmid": "99", "pmcid": "PMC9?token=x"}},
        {"id": "http://127.0.0.1/work", "ids": {"pmcid": "PMC42"}},
    ]})
    result = poll(http, "openalex", query="biology")
    first, second = result.entries
    assert first.url == "https://doi.org/10.1234/work"
    assert first.extra["pmcid"] == "PMC42"
    assert set(first.identifiers) == {"pmid:42", "pmcid:PMC42", "doi:10.1234/work"}
    assert second.url == work + "1" and second.identifiers == ("pmid:99",)
    assert "pmcid" not in second.extra and result.skipped_count == 1


def test_openalex_ignores_hostile_offsets_without_expanding_gaps(http):
    http.fetcher.respond({"results": [{
        "doi": "10.1234/safe", "abstract_inverted_index": {
            "safe": [0], "reading": [2], "junk": [True, -1, 1.5, "3", 10**14], "ignored": None,
        },
    }]})
    entry, = poll(http, "openalex", query="sample").entries
    assert entry.summary == "safe reading" and entry.url == "https://doi.org/10.1234/safe"
    assert len(feeds._inverted_abstract({"a" * 1000: list(range(100))})) <= feeds.MAX_CONTENT


@pytest.mark.parametrize(("key", "value"), [
    ("cik", ""), ("cik", "0"), ("cik", "１２"), ("cik", "12345678901"),
    ("forms", ["10-K", "8\nK"]), ("forms", []), ("forms", ["../../x"]),
])
def test_sec_rejects_invalid_row_selectors(key, value):
    with pytest.raises(ValueError):
        ADAPTERS["sec_edgar"].normalize({"cik": "42", key: value})


def submissions():
    return {"cik": 42, "name": "Example Group", "filings": {"recent": {
        "accessionNumber": ["0000000042-25-000001", "0000000042-25-000002"],
        "form": ["4", "10-Q"], "filingDate": ["2025-05-11", "2025-05-12"],
        "reportDate": ["", "2025-03-31"], "primaryDocument": ["one.htm", "two.htm"],
        "primaryDocDescription": ["Ownership", "Quarterly report"], "items": ["", "1.01"],
    }}}


@pytest.mark.parametrize("document", ["two.htm", "../other.htm", None])
def test_edgar_joins_rows_and_filters_forms_before_limiting(http, document):
    record = submissions()
    record["filings"]["recent"]["primaryDocument"][1] = document
    http.fetcher.respond(record)
    result = poll(http, "sec_edgar", cik="42", forms=["10-q", "10-Q"], max_results=1)
    assert result.resolved_config["cik"] == "0000000042"
    assert result.resolved_config["forms"] == ["10-Q"]
    assert http.fetcher.targets[0].url.endswith("/submissions/CIK0000000042.json")
    entry, = result.entries
    document = "two.htm" if document == "two.htm" else "0000000042-25-000002-index.html"
    assert entry.url == "https://www.sec.gov/Archives/edgar/data/42/000000004225000002/" + document
    assert entry.depth == "record" and entry.language == "en"
    assert result.suggested_category == "releases"
    assert entry.extra["filing"]["reportDate"] == "2025-03-31"
    assert entry.blocks[0]["kind"] == "table" and ["Items", "1.01"] in entry.blocks[0]["rows"]


def test_edgar_allows_normalized_internal_spaces_in_forms(http):
    record = submissions()
    record["filings"]["recent"]["form"] = ["SC 13G", "sc  13d/a"]
    http.fetcher.respond(record)
    result = poll(http, "sec_edgar", cik="42", forms=["sc  13g", "SC 13D/A"], max_results=5)
    assert result.resolved_config["forms"] == ["SC 13D/A", "SC 13G"]
    assert len(result.entries) == 2


@pytest.mark.parametrize(("field", "invalid"), [
    ("accessionNumber", "broken"), ("filingDate", "2025-02-29"),
    ("filingDate", None), ("form", None),
])
def test_edgar_corrupt_rows_cannot_displace_valid_filings_or_age_out_history(http, field, invalid):
    record = submissions()
    recent = record["filings"]["recent"]
    recent["form"][0] = "10-Q"
    recent[field][0] = invalid
    http.fetcher.respond(record)
    result = poll(http, "sec_edgar", cik="42", forms=["10-Q"], max_results=1)
    latest, = result.entries
    assert latest.guid == recent["accessionNumber"][1]
    assert result.skipped_count == 1 and result.incomplete


def test_edgar_corruption_beyond_the_selected_window_marks_the_snapshot_incomplete(http):
    record = submissions()
    recent = record["filings"]["recent"]
    recent["form"][0] = "10-Q"
    recent["filingDate"][1] = "unknown"
    http.fetcher.respond(record)
    result = poll(http, "sec_edgar", cik="42", forms=["10-Q"], max_results=1)
    entry, = result.entries
    assert entry.guid == recent["accessionNumber"][0]
    assert result.skipped_count == 1 and result.incomplete


def test_sec_rejects_wrong_issuer_and_misaligned_filing_columns(http):
    record = submissions()
    http.fetcher.respond({**record, "cik": "43"})
    with pytest.raises(ValueError, match="CIK"):
        poll(http, "sec_edgar", cik="42")
    record["filings"]["recent"]["items"].pop()
    http.fetcher.respond(record)
    with pytest.raises(ValueError, match="length"):
        poll(http, "sec_edgar", cik="42")


def test_sec_contact_is_confined_to_validated_https_origins(http):
    url = "https://data.sec.gov/feed"
    http.fetcher.responses.append(WebFetchResponse(302, {"Location": BASE + "/feed"}, b""))
    http.fetcher.respond("ok")
    http.get(url)
    http.fetcher.respond("ok")
    http.get("https://www.sec.gov/press")
    for origin in ("http://data.sec.gov", "https://data.sec.gov.example.org"):
        http.fetcher.respond("ok")
        http.get(origin + "/list")
    first, redirected, approved, cleartext, similar = http.fetcher.targets
    assert first.user_agent == approved.user_agent and "contact@gunther.app" in first.user_agent
    assert redirected.user_agent is cleartext.user_agent is similar.user_agent is None
    for invalid in ("A\r\nInjected: unsafe", "bad\x7f", "non-ASCII 中文"):
        with pytest.raises(WebCaptureValidationError):
            replace(first, user_agent=invalid)


def test_sec_contact_policy_is_resolved_on_every_validated_redirect(http):
    origins = [BASE, "https://data.sec.gov", "https://www.sec.gov", BASE]
    for origin in origins[1:]:
        http.fetcher.responses.append(WebFetchResponse(302, {"Location": origin + "/next"}, b""))
    http.fetcher.respond("ok")
    http.get(BASE + "/start")
    initial, data, publisher, final = http.fetcher.targets
    assert initial.user_agent is final.user_agent is None
    assert data.user_agent == publisher.user_agent == HOST_USER_AGENTS["data.sec.gov"]
    assert data.user_agent.startswith("Gunther/") and "contact@gunther.app" in data.user_agent


def test_web_watch_forwards_only_valid_public_domains_and_keeps_snippets_out_of_blocks(http):
    search = Mock(available=True)
    search.search.return_value = feeds.WebSearchOut(
        query="topic", answer="", mode="tavily", sources=[
            feeds.WebSearchSourceOut(title="Source", url=BASE + "/source", snippet="Snippet."),
        ],
    )
    entry, = poll(
        replace(http, search=search), "web_watch", query="topic", domains=["EXAMPLE.org"],
    ).entries
    search.search.assert_called_once_with(
        "topic", topic="general", answer=False, include_domains=["example.org"],
    )
    assert entry.depth == "snippet" and entry.summary == "Snippet." and not entry.blocks
    for invalid in ("127.0.0.1", "localhost", "http://host.org", "host.org/path", "*.example.org"):
        with pytest.raises(ValueError):
            ADAPTERS["web_watch"].normalize({"query": "q", "domains": [invalid]})


def test_tavily_request_includes_at_most_ten_domains(monkeypatch):
    search = TavilySearch("offline")
    post = Mock(return_value=httpx.Response(200, json={"results": []}))
    monkeypatch.setattr(search, "_post", post)
    scope = [f"d{i}.example.org" for i in range(12)]
    search.search("test", include_domains=scope)
    assert post.call_args.args[0]["include_domains"] == scope[:10]
    search.search("general")
    assert "include_domains" not in post.call_args.args[0]


def test_arxiv_atom_preserves_publication_and_verified_version(http):
    http.fetcher.respond("""<feed xmlns="http://www.w3.org/2005/Atom"><title>Collection</title>
      <entry><id>https://arxiv.org/abs/2501.12345v2</id><title>Study</title>
        <published>2025-01-01T10:00:00Z</published><updated>2025-02-10T10:00:00Z</updated>
        <summary>Text</summary>
      </entry></feed>""")
    entry, = poll(http, "arxiv", categories=["cs.LG"]).entries
    assert entry.depth == "abstract" and entry.language is None
    assert entry.published_at.month == 1 and entry.extra["updatedAt"].startswith("2025-02")
    assert "arxiv:2501.12345" in entry.identifiers
    assert entry.extra["arxivVersion"] == "2501.12345v2"
    assert arxiv_html_url(entry.identifiers, entry.extra) == "https://arxiv.org/html/2501.12345v2"


@pytest.mark.parametrize(("work", "version"), [
    ("hep-th/9901001", "v2"), ("math.AG/0212345", "v10"), ("2401.0123", "v1"),
])
@pytest.mark.parametrize("use_guid", [True, False])
def test_arxiv_resolver_keeps_the_version_and_indexes_the_work(http, work, version, use_guid):
    number = work + version
    link = f"https://arxiv.org/abs/{number}"
    guid = link if use_guid else "urn:record:42"
    http.fetcher.respond(f"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>{guid}</id><link href="{link}"/><title>Work</title></entry></feed>""")
    entry, = poll(http, "arxiv", categories=["cs.LG"]).entries
    key = "arxiv:" + work.casefold()
    assert entry.identifiers == (key,)
    assert entry.extra["arxivVersion"] == number
    assert arxiv_html_url(entry.identifiers, entry.extra) == "https://arxiv.org/html/" + number
    assert reader_capability_for("", entry.identifiers, entry.extra) == "arxiv_html"
    assert key in normalize_feed_identifiers([f"https://arxiv.org/pdf/{number}.pdf"], ())
    assert normalize_feed_identifiers((), ["arXiv:" + number]) == (key,)


def test_arxiv_legacy_identity_rejects_invalid_archives_and_wrong_work_versions():
    work = "hep-th/9901001"
    ids = ["arxiv:" + work]
    assert arxiv_html_url(ids, {"arxivVersion": "hep-th/9901002v2"}).endswith("/" + work)
    for value in ("../9901001", "hep-th/9901001/unsafe", "hep-th/9901001v2?bad", "a.b/9901001"):
        assert normalize_feed_identifiers((), ["arxiv:" + value]) == ()
        assert arxiv_html_url(["arxiv:" + value], {}) is None


def test_pubmed_keeps_abstract_sections_and_article_types(http):
    http.fetcher.respond({"esearchresult": {"idlist": ["42"]}})
    http.fetcher.respond("""<PubmedArticleSet><PubmedArticle>
       <MedlineCitation><PMID>42</PMID><Article><ArticleTitle>Study</ArticleTitle>
         <Language>eng</Language>
         <PublicationTypeList><PublicationType>Review</PublicationType></PublicationTypeList>
         <Abstract><AbstractText Label="Design">First section.</AbstractText>
           <AbstractText Label="Results">Second section.</AbstractText></Abstract>
       </Article></MedlineCitation>
       <PubmedData><ArticleIdList><ArticleId IdType="pmc">PMC42</ArticleId></ArticleIdList>
       </PubmedData></PubmedArticle></PubmedArticleSet>""")
    entry, = poll(http, "pubmed", query="sample").entries
    assert entry.depth == "abstract" and entry.language == "en"
    assert entry.extra["publicationTypes"] == ["Review"]
    assert entry.extra["pmcid"] == "PMC42" and "pmcid:PMC42" in entry.identifiers
    assert [b["text"] for b in entry.blocks] == [
        "Design", "First section.", "Results", "Second section.",
    ]


def test_reader_capabilities_pin_work_identity_and_reject_private_destinations():
    ids = ["arxiv:2501.12345", "pmcid:PMC42"]
    assert reader_capability_for(BASE, ids, {}) == "pmc_jats"
    assert pmc_fulltext_url(ids, {}) == (
        "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC42/fullTextXML"
    )
    assert reader_capability_for("", [], {"pmcid": "PMC42"}) == "pmc_jats"
    assert reader_capability_for("", ids[:1], {}) == "arxiv_html"
    assert reader_capability_for(BASE, [], {"pmcid": "PMC42?next=elsewhere"}) == "web"
    assert arxiv_html_url(ids, {"arxivVersion": "2501.11111v3"}).endswith("/2501.12345")
    assert arxiv_html_url(["arxiv:../../escape"], {}) is None
    assert arxiv_html_url([], {"arxivVersion": "2501.12345v1"}) is None
    for url in ("", "file:///data", "http://169.254.169.254/a", "https://user:pass@example.org"):
        assert reader_capability_for(url, [], {}) == "none"


def test_hidden_subtrees_with_implied_closes_leave_the_article_visible():
    html = """<body><nav><ul><li>Draft<li>Hidden</ul></nav>
      <article><aside><p>Menu</aside><p>Available text.</p>
      <div hidden><p>More hidden</div><p>Published.</p></article></body>"""
    blocks, _, text, *_ = extract_structured_blocks_ex(html, BASE)
    assert text == "Available text.\nPublished." and len(blocks) == 2


def test_atom_xhtml_uses_the_same_visibility_rules_for_summary_and_blocks(http):
    http.fetcher.respond(f"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>{BASE}/article</id><title>Entry</title>
        <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">
          <p>Before <b hidden="hidden">Draft</b>after
            <span aria-hidden="true">Preview</span>published.</p>
          <aside>Menu</aside><p role="navigation">Breadcrumbs</p>Done.
        </div></content></entry></feed>""")
    entry, = discover_and_preview(BASE + "/feed", http).entries
    assert " ".join(entry.summary.split()) == "Before after published. Done."
    assert [b["text"] for b in entry.blocks] == ["Before after published.", "Done."]


@pytest.mark.parametrize(("markup", "expected"), [
    ('<!DOCTYPE html><HTML LANG="zh-Hans"><body lang="en">Text</body>', "zh-Hans"),
    ('<!-- <html lang="es"> --><html xml:lang="en-GB">', "en-GB"),
    ('<html lang=" "><body lang="zh-CN"></body></html>', None),
    ('<script>const x = "<html lang=xx>"</script><p lang=en>hello</p>', None),
])
def test_root_language_follows_the_opening_tag(markup, expected):
    assert extract_html_lang(markup) == expected


def test_equal_runs_cannot_cross_unmarked_punctuation():
    html = """<p>x<sup>2</sup>+<sup>3</sup><sup>4</sup>
      <a href="/a">A</a>+<a href="/a">B</a></p>"""
    blocks, _, text, *_ = extract_structured_blocks_ex(html, BASE)
    assert text == "x2+34 A+B"
    assert [(text[r["start"]:r["end"]], r["marks"]) for r in blocks[0]["runs"]] == [
        ("2", ["sup"]), ("34", ["sup"]), ("A", []), ("B", []),
    ]
    assert [link["text"] for link in blocks[0]["links"]] == ["A", "B"]


def test_image_split_continues_marks_anchor_and_ordered_list_but_rejects_tracking_pixels():
    markup = """<p><strong>keep<img src="/tracker" height="1">going</strong></p>
        <ol><li><a href="/source"><em>before<img src="/photo">after</em></a></li>
          <li>next</li></ol>"""
    blocks, images, *_ = extract_structured_blocks_ex(markup, BASE)
    paragraph, first, image, rest = blocks
    assert paragraph["text"] == "keepgoing"
    assert paragraph["runs"] == [{"start": 0, "end": 9, "marks": ["strong"]}]
    assert (image,) == images and image["url"] == BASE + "/photo"
    assert first["ordered"] and rest["ordered"]
    assert first["items"] == ["before"] and rest["items"] == ["after", "next"]
    for group in (first, rest):
        run, = group["item_runs"][0]
        assert run["href"] == BASE + "/source" and run["marks"] == ["em"]
        FeedContentBlockOut.model_validate(group)
    assert rest["item_runs"][1] == []


def test_nested_link_and_marks_continue_after_image_in_paragraph():
    html = '<p><a href="/info"><strong>left<img src="/photo">right</strong></a> end</p>'
    blocks, *_ = extract_structured_blocks_ex(html, BASE)
    first, photo, last = blocks
    assert photo["kind"] == "image" and last["text"] == "right end"
    for paragraph, label in ((first, "left"), (last, "right")):
        run, = paragraph["runs"]
        assert run["href"] == BASE + "/info" and run["marks"] == ["strong"]
        assert paragraph["text"][run["start"]:run["end"]] == label


def test_scalar_offsets_nested_marks_visible_prose_and_safe_links():
    html = f"""<body><main><article><a href="/index">{"Contents " * 1000}</a></article>
      <article><nav>Menu</nav><p hidden>hidden</p><div aria-hidden="TRUE">noise</div>
      <aside>ad</aside><p role="complementary">more noise</p>
      <p>研究🙂 <b>一<em>二</em>三</b> <code>x</code> H<sub>2</sub>O<sup>+</sup>
        <a href="/read">阅读</a><a href="http://127.0.0.1/a">unsafe</a></p></article>
      </main></body>"""
    blocks, images, text, _, truncated = extract_structured_blocks_ex(html, BASE)
    block, = blocks
    assert text == "研究🙂 一二三 x H2O+ 阅读unsafe" and not truncated and not images
    assert [(text[r["start"]:r["end"]], r["marks"]) for r in block["runs"]] == [
        ("一", ["strong"]), ("二", ["strong", "em"]), ("三", ["strong"]),
        ("x", ["code"]), ("2", ["sub"]), ("+", ["sup"]), ("阅读", []),
    ]
    assert block["runs"][0]["start"] == 4
    assert block["runs"][-1]["href"] == BASE + "/read"
    assert "127.0.0.1" not in repr(block)
    FeedContentBlockOut.model_validate(block)


def test_tables_figure_captions_ordered_lists_and_definitions():
    body = """<p>Start</p><figure><img src="/image" alt="Diagram">
        <figcaption>A <em>short</em> caption.</figcaption></figure>
        <table><caption>Measurements</caption><thead><tr><th>Sample</th><th>Time</th></tr></thead>
        <tbody><tr><td>A</td><td>3</td></tr></tbody></table>
        <ol><li>First</li><li>See <a href="/details"><strong>next</strong></a>.</li></ol>
        <ul><li>Also</li></ul><dl><dt>Rate</dt><dd>Per hour</dd></dl><p>End</p>"""
    blocks, images, text, _, clipped = extract_structured_blocks_ex(body, BASE)
    assert not clipped and text.startswith("Start") and text.endswith("End")
    assert [b["kind"] for b in blocks] == [
        "paragraph", "image", "table", "list", "list", "list", "paragraph",
    ]
    assert blocks[1]["caption"] == "A short caption." and images[0]["url"] == blocks[1]["url"]
    assert blocks[2]["caption"] == "Measurements" and blocks[2]["headers"] == ["Sample", "Time"]
    assert blocks[2]["rows"] == [["A", "3"]]
    assert blocks[3]["ordered"] and not blocks[4]["ordered"]
    assert blocks[3]["item_runs"][1][0]["href"] == BASE + "/details"
    assert blocks[5]["items"] == ["Rate", "Per hour"]
    assert blocks[5]["item_runs"][0][0]["marks"] == ["strong"]
    for block in blocks:
        FeedContentBlockOut.model_validate(block)


def test_reader_limits_tables_and_listing_and_reader_have_separate_budgets():
    cells = "<td>Text</td>" * 20
    body = f"<table>{('<tr>' + cells + '</tr>') * 100}</table>"
    blocks, _, _, _, clipped = extract_structured_blocks_ex(body, BASE)
    assert clipped and len(blocks[0]["rows"]) == 60
    assert all(len(row) == 16 for row in blocks[0]["rows"])
    paragraphs = "<p>Reader text.</p>" * 300
    short = extract_structured_blocks_ex(paragraphs, BASE, max_blocks=2)
    full = extract_structured_blocks_ex(paragraphs, BASE, max_chars=96_000, max_blocks=320)
    assert len(short[0]) == 2 and short[-1]
    assert len(full[0]) == 300 and not full[-1]


def test_filter_resources_removes_credentials_from_runs_and_list_items_without_mutation():
    private = BASE + "/feed?token=secret"
    html = f"""<p><a href="{private}"><em>Text</em></a> <a href="/public">OK</a></p>
        <img src="{private}"><ol><li><a href="{private}">List link</a></li></ol>"""
    blocks, *_ = extract_structured_blocks_ex(html, BASE)
    filtered = filter_block_resources(blocks, lambda resource: resource["url"] != private)
    paragraph, ordered = filtered
    assert private in repr(blocks) and private not in repr(filtered)
    assert paragraph["runs"][0]["marks"] == ["em"] and "href" not in paragraph["runs"][0]
    assert paragraph["runs"][1]["href"] == BASE + "/public"
    assert ordered["items"] == ["List link"] and ordered["item_runs"] == [[]]


@pytest.mark.parametrize("jats", [False, True])
def test_table_spans_reserve_columns_for_later_rows_and_preserve_width(jats):
    table = """<table><tr><th rowspan="2">Group</th><th colspan="2">Samples</th></tr>
      <tr><td>First</td><td>Second</td></tr>
      <tr><td rowspan="2" colspan="2">A</td><td>3</td></tr>
      <tr><td>4</td></tr><tr><td colspan="0">B</td>
      <td rowspan="-1">5</td><td colspan="bad">6</td></tr></table>"""
    if jats:
        xml = f"<article><body><table-wrap>{table}</table-wrap></body></article>".encode()
        blocks, *_ = extract_jats_blocks(xml, BASE)
    else:
        blocks, *_ = extract_structured_blocks_ex(table, BASE)
    grid, = blocks
    assert grid["headers"] == ["Group", "Samples", ""]
    assert grid["rows"] == [
        ["", "First", "Second"], ["A", "", "3"], ["", "", "4"], ["B", "5", "6"],
    ]


def test_table_span_bounds_and_covered_rows_do_not_depend_on_untrusted_numbers():
    huge = "9" * 10_000
    table = f"""<table><tr><th colspan="{huge}">All</th></tr>
      <tr><td rowspan="{huge}">X</td><td>A</td></tr>
      <tr></tr><tr><td>B</td></tr></table>"""
    blocks, _, _, _, clipped = extract_structured_blocks_ex(table, BASE)
    grid, = blocks
    assert clipped and len(grid["headers"]) == 16
    assert all(len(row) == 16 for row in grid["rows"])
    assert [row[:2] for row in grid["rows"]] == [["X", "A"], ["", ""], ["", "B"]]


@pytest.mark.parametrize(("key", "value", "pmcid"), [
    ("pmc", "123", "PMC123"), ("pmcid", "PMC123", "PMC123"),
    ("pmc", "PMC123/other", None), ("pmid", "123", None),
])
def test_jats_reports_its_own_identity_language_and_readable_body(key, value, pmcid):
    xml = f"""<article xml:lang="zh-Hans"><front><article-meta>
      <article-id pub-id-type="{key}">{value}</article-id>
      <abstract><p>Abstract only.</p></abstract>
      </article-meta></front><body><sec><p>Body text.</p></sec></body></article>""".encode()
    doc = extract_jats_document(xml, BASE + "/PMC999/fullTextXML")
    assert doc.pmcid == pmcid and doc.language == "zh-Hans" and doc.has_body
    assert doc.text == "Abstract only.\nBody text."
    assert extract_jats_blocks(xml, BASE) == (
        doc.blocks, doc.images, doc.text, doc.reading_minutes, doc.truncated, doc.title,
        doc.authors,
    )
    limited = extract_jats_document(xml, BASE, max_blocks=1)
    assert limited.truncated and not limited.has_body and limited.text == "Abstract only."


@pytest.mark.parametrize("body", [
    "", "<body/>", "<body>  <sec/></body>", "<body><sec><title>Heading</title></sec></body>",
    '<body><fig><graphic href="graphic.jpg"/></fig></body>',
])
def test_jats_abstract_cannot_stand_in_for_fulltext(body):
    xml = f"""<article><front><article-meta><abstract><p>Summary</p></abstract>
      </article-meta></front>{body}</article>""".encode()
    doc = extract_jats_document(xml, BASE)
    assert not doc.has_body and doc.pmcid is None and "Summary" in doc.text


def test_jats_formulas_have_one_inert_representation_and_notes_follow_the_table():
    xml = b"""<article xmlns:mml="http://www.w3.org/1998/Math/MathML">
      <body><p>Use <inline-formula><alternatives><tex-math>x &lt; y</tex-math>
        <mml:math><mml:mi>duplicate</mml:mi></mml:math></alternatives></inline-formula> here.</p>
      <disp-formula><mml:math><mml:mi>z</mml:mi><mml:mo>=</mml:mo>
        <mml:mn>4</mml:mn></mml:math></disp-formula>
      <p>Label <inline-formula><italic>q</italic></inline-formula>.</p>
      <table-wrap><table><tr><td>Estimate</td></tr></table>
        <table-wrap-foot><fn><p>First note.</p></fn><fn><p>Second note.</p></fn></table-wrap-foot>
      </table-wrap><p>End.</p></body></article>"""
    doc = extract_jats_document(xml, BASE)
    assert doc.has_body and not doc.truncated
    assert doc.text.splitlines() == [
        "Use x < y here.", "z=4", "Label q.", "Estimate", "First note.", "Second note.", "End.",
    ]
    assert doc.blocks[3]["kind"] == "table" and "duplicate" not in doc.text


def test_jats_authors_sections_lists_tables_and_captions_share_the_reader_schema():
    xml = b"""<article xmlns:xlink="http://www.w3.org/1999/xlink">
      <front><article-meta><title-group><article-title>Full study</article-title></title-group>
        <contrib-group><contrib contrib-type="author"><name><surname>Li</surname>
          <given-names>Ping</given-names></name><xref>1</xref></contrib>
          <contrib><collab>Study group</collab></contrib></contrib-group>
        <abstract><p>Overview.</p></abstract></article-meta></front>
      <body><sec><title>Methods</title><p>Look at <bold>this</bold> report.</p>
        <list list-type="order"><list-item><p>Collect</p></list-item>
          <list-item><p>Compare</p></list-item></list>
        <table-wrap><caption><p>Results</p></caption><table>
          <tr><th>Year</th></tr><tr><td>2025</td></tr></table></table-wrap>
        <fig><caption><p>Regional totals</p></caption>
          <graphic xlink:href="private.jpg"/></fig></sec></body></article>"""
    blocks, images, text, _, clipped, title, authors = extract_jats_blocks(xml, BASE)
    assert title == "Full study" and tuple(authors) == ("Ping Li", "Study group")
    assert "Overview." in text and "Regional totals" in text and not clipped and not images
    assert [b["kind"] for b in blocks] == [
        "paragraph", "heading", "paragraph", "list", "table", "paragraph",
    ]
    assert blocks[3]["items"] == ["Collect", "Compare"] and blocks[3]["ordered"]
    assert blocks[4]["headers"] == ["Year"] and blocks[4]["caption"] == "Results"
    assert blocks[4]["rows"] == [["2025"]]
    for block in blocks:
        FeedContentBlockOut.model_validate(block)
    with pytest.raises(ValueError):
        extract_jats_blocks(b'<!DOCTYPE article [<!ENTITY x "x">]><article>&x;</article>', BASE)


@pytest.mark.parametrize(("content", "depth"), [
    ("", "link"), ("<p>One short paragraph.</p>", "summary"),
    ("<p>Opening</p><p>Next paragraph</p>", "body"),
])
def test_json_depth_follows_visible_content(http, content, depth):
    http.fetcher.respond({"title": "Posts", "items": [
        {"id": "one", "url": "/one", "content_html": content, "language": "zh-CN"},
    ]})
    entry, = discover_and_preview(BASE + "/feed", http).entries
    assert entry.depth == depth and entry.language == "zh"


def test_bundled_catalog_is_unique_bilingual_and_matches_the_registered_adapters():
    entries = load_catalog()
    assert entries and entries is load_catalog()
    assert len({entry.id for entry in entries}) == len(entries)
    assert {entry.domain for entry in entries} == {
        "medicine", "research_ai", "finance_macro", "chinese_finance_tech", "trending",
    }
    for entry in entries:
        assert catalog_by_id(entry.id) is entry
        assert entry.requires_bridge == (entry.adapter == "rsshub")
        assert entry.verified_at and entry.title_zh.strip() and entry.description_zh.strip()
        assert entry.title.strip() and entry.description.strip() and entry.reason.strip()
        assert ADAPTERS[entry.adapter].normalize(entry.config)
    assert catalog_by_id("missing") is None
