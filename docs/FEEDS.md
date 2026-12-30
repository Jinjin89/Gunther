# Feeds

Feeds is a temporary browsing and signal-monitoring desk. Nothing enters Inbox or a library until you choose **Keep**, and unstarred read or dismissed entries clear automatically after 14 days absent from their stream.

## Two-surface workspace

- **Main Reading Desk**: focused reading and triage with persistent **Magazine** or **Split** layout (`FeedPreferences.viewMode`, hydrated synchronously before first paint), bilingual/translation controls, a quiet **+ Add** / **Sources** entry distinct from global **+ Capture**, and a collapsible **Groups** rail.
- **Configure Sources**: a dedicated full-height view replacing modal dialogs.
  - **Your Sources**: grouped stream cards showing a plain-language source kind badge, exact polled recipe (keywords, categories, SEC forms, URL or RSSHub route), cadence, retry state, inline config editing (with **Verify & replace** when changing stream identity), group creation/reordering/default Keep Library, and unified **Import** (Gunther Feeds Pack or OPML, with preview and selection before writing) and **Export** (Gunther pack for all sources or one group; OPML for external RSS apps).
  - **+ Add Sources**: organized by three user intents — **Curated Directory** (one-click **Follow** with domain/language filters), **Watch a Topic or Keyword** (Breaking & Industry News, Company SEC Filings highlighting `8-K`, Biomedical Literature, AI & Preprints, All-Discipline Academic, Web Search Watch), and **Website, Feed or RSSHub** — plus an optional plain-language **AI Source Setup** assistant.

## Groups

Groups (`feed_groups`, desktop-only) organize subscriptions into domain collections such as **Biology**, **Finance**, **AI & Chips**, or **Market Radar**:

- Selecting a group scopes the reading list, format counts, unread counter, **Refresh**, and **Mark read** to that group.
- Linking a group to a library sets its default **Keep** destination (`per-item pick → in-scope stream override → group default → Inbox`).
- Optional **Focus note** (`group.focus`) steers on-demand **Group Briefs** and **Signal Triage** without hiding or deleting items.
- Gunther Feeds Packs preserve group name, **Focus note**, all 12 adapter configurations, and portable source metadata; OPML exports and imports RSS/Atom subscriptions inside `<outline text="GroupName">` folders only.

## Import and export

- **Two formats, one offline pipeline**: **Export** produces a deterministic **Gunther Feeds Pack** (`format: "gunther.feeds.pack"`, `schemaVersion: 1`, for all sources or a single group) or standard **OPML** (`rss_atom` only, for external RSS readers). **Import** auto-detects either format from file contents, runs an offline preview (nothing is written until you confirm), and lets you select individual sources or groups before committing in one atomic transaction.
- **Portable, privacy-safe projection**: packs contain only group declarations (`name`, `focus`) and allowlisted subscription settings (`adapter`, `title`, `group`, `category`, `domain`, `catalogId`, `readerPolicy`, `refreshIntervalMinutes`, `enabled`, canonical `config`). Runtime state, internal IDs, library bindings, ETags, errors, cached items, bridge origins/URLs, API keys, and `_`-prefixed internal config keys are never exported or accepted. Note that packs still include your watch definitions (feed URLs, search queries, domains, SEC CIKs, and RSSHub routes), so review them before sharing publicly.
- **Merge, duplicates & limits**: groups match by normalized name (`NFKC` + casefold), are created only when at least one new subscription lands in them, and preserve existing local focus notes (filling blank focus only once). Imported sources start without a local library binding (you can assign a group's default **Keep** library afterward in **Configure Sources**). Enabled sources with a positive refresh cadence participate in background refresh on their schedule; manual (`0`) and paused sources do not. Duplicate subscriptions across the workspace (including disabled rows) are skipped; for duplicate entries within the same file, deselecting the earlier copy lets you select and import the later copy. Packs and OPML are capped at 2 MiB UTF-8, 100 groups, and 200 subscriptions. `rsshub` entries export route-only and require a locally configured RSSHub bridge to import; preview and import perform zero outbound network requests.

## Breaking & Trending Radar

- **Google News (`google_news`)**: server-built topic (`BUSINESS`, `TECHNOLOGY`, `SCIENCE`, `HEALTH`) and keyword/entity search feeds across supported editions (`en-US`, `zh-CN`, `zh-TW`, `zh-HK`), extracting real publisher names from RSS `<source>` tags.
- **Trending (`trending`)**: closed data-driven registry for zero-CAPTCHA public heatboards — Hacker News Front Page (Algolia), Hugging Face Daily Papers, Google Trends Daily RSS (by region), Lobsters Hottest, V2EX Hot, and Wikimedia Top Pageviews (with multi-day UTC fallback).
- **RSSHub bridge presets**: optional bridge-backed channels (e.g. CLS Telegraph, Sina Finance, Caixin, Weibo Hot Search, Zhihu Hot, Baidu Hot, Bilibili Hot, GitHub Trending, X Trends) isolated cleanly on direct local transport.
- **Per-stream snapshot retention**: rank and heat metadata (`FeedTrendingOut`) live per stream entry and do not churn translations or reader caches; items leaving a complete trending snapshot auto-mark read on transition only if no other active stream holds them.

## Networking, full-text reading & external links

- **System network**: public web capture and feeds honor OS/environment HTTP(S) proxies (`urllib.request.getproxies()` + `NO_PROXY`) and allow RFC 2544 `198.18.0.0/15` TUN Fake-IP DNS answers for validated non-literal public domain names, while continuing to reject localhost, private LAN/metadata ranges, legacy hex/octal IP literals, and non-80/443 ports. When a system HTTP(S) proxy is configured, the proxy controls final hostname resolution for proxied requests; local RSSHub bridges (`BridgeHttp`) stay direct and isolated from system proxies.
- **Retry classification**: only origin rate limits (`429`/`503`/`Retry-After`) set `retryKind = "publisher"`; automatic/network errors allow immediate manual refresh.
- **Read full & clickable references**: PMC JATS falls back to web extraction on missing or malformed bodies; arXiv HTML preserves real network/rate-limit errors; failed reads display a persistent inline recovery banner (**Open on publisher ↗**, **Open PDF ↗**, **Retry**) while keeping summaries readable. DOI, arXiv (including legacy slash IDs), PMID, PMCID, PDF, Source URL, and plain-text URLs/`doi:` references open directly in the system browser (including `⌘+Click` in Tauri), and desktop exports (Gunther Feeds Pack, OPML, workbooks, decks, documents, audio, deliverables) write directly via native Tauri save dialogs.

## On-demand AI intelligence (Analysis role)

All AI features in Feeds are strictly click-triggered (zero background spend), desktop-only, reuse `ModelGateway.for_role("analysis")` with structured checked JSON, redact private polling endpoints before sending, and degrade cleanly when no Analysis model is configured:

- **Group Brief** (`GET/POST /api/feeds/groups/{groupId}/brief`): clusters up to 25 eligible items from the last 7 days into grounded themes with clickable `[n]` item citations and per-cluster **Investigate in Ask** (cached in `feed_briefs`).
- **AI Source Setup** (`POST /api/feeds/setup-plan`): turns a plain-language goal into an editable plan restricted to verified catalog presets and normalized watch schemas (zero arbitrary URLs). Applying a plan commits per source so already-succeeded sources remain followed and any failed sources stay selectable for retry.
- **Focus Signal Triage** (`POST /api/feeds/groups/{groupId}/triage`): scores up to 25 visible items against `group.focus` into `high` / `normal` / `low` (cached in `feed_signal_scores`), lighting up a non-destructive **All | High signal** filter without hiding or removing items from **All**.
- **Investigate in Ask** (`POST /api/feeds/items/ask`): builds bounded, redacted, untrusted `feedContext` server-side (desktop-only, never injected into user-authorized `given_urls`, persisting across Turn 2 Web/model switches).
- **Loosely-coupled Ask search (`search_feeds`)**: Feeds maintains a synchronous transactional SQLite FTS5 card index (`feed_search.py`, Migration 47) over title, summary, bibliographic metadata, work identifiers, and digest-matched card translations, stripping private polling/bridge URLs and secrets upstream of the model. Both Home Ask and Library Chat expose an adaptive **Feeds** pill (default **All feeds** when enabled subscriptions exist, optional single-group filter, or **Off**, never hard-bound to a library) so Ask can query recent updates or timelines locally, read cached text offline via `read_source`, and cite Feed cards with one-click **Keep** into a library or Inbox.
