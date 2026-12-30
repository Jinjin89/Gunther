# Ask

Home opens in **Search**. Press Enter to find matches in your workspace. Choose **Ask**, press Cmd/Ctrl+Enter or pick a `/` skill to switch to a question. Review your draft and press Enter to send it. Use `@` to limit a search or question to selected libraries.

In Ask, open the **Capabilities** popover beside Scope to toggle **Web search**, **Feeds** (with a Feed group selector), **Tools & Python** (with folder and MCP server checkboxes), and **Permissions** (**Ask first** or **Auto**). On Home, Web and Tools turn off after you send; Library Chat remembers its own Web setting. **Permissions** is remembered on this desktop device (`gunther:ask-approval-mode`), defaulting to **Ask first**. When **Auto** is enabled, a dedicated **Auto** pill appears in the composer as a one-click brake back to **Ask first**.

Ask a follow-up below the answer. **Back to Home** leaves the conversation, and **New** starts a fresh question. Reopen a chat from **Continue** or choose **File in a library** to move it into a library. Library Chat opens between Library and the Inspector. Chats in the same library share the source ticks in the Library column. You can branch at an answer or archive a chat there.

Library chats live in the **Chats** section at the top of the Library column. Search there by title or summary, pin or unpin a chat, and open the archived list. The Chat actions menu starts a new chat, renames the current chat, exports it as Markdown with citations, or archives it. An archived chat stays readable. Restore it to send more questions.

Empty Chat shows the library overview and up to three suggested questions when available. Choose one to send it with the current Sources ticks. While the overview is unavailable, Chat shows the library's guiding question, description and source count. Follow the Models link to set up Analysis, or use Retry if the overview failed.

Before an answer is selected, Evidence shows the current **Scope**, including the count by source kind and whether Web is on. Choose **Change** to open and focus Sources in the Library column.

## Conversation Brief

The **Brief** card in the Inspector's Evidence tab keeps the goal, constraints, settled conclusions and open questions across turns. It opens expanded and remembers when you collapse it. A long Settled list starts with its newest three conclusions. Choose **Show all** to see the rest. Source numbers open the saved passages, including citations from earlier answers. The card quotes your agreement when Gunther recorded it and offers **Retry** if a Brief update failed.

An empty Brief explains what it keeps. Choose **Edit** to add the first goal, constraint, conclusion or open question.

For the latest answer included in the Brief, **After the last answer** summarizes the changes, even when the card is collapsed. **New** marks added lines and an updated goal. Open includes a **Closed** list for questions that answer closed. Select an earlier answer to see its conclusions marked **from this answer** and kept visible alongside the newest three.

Choose **Edit**, then select a line or use the add button in its stage. Enter or leaving the field saves your text, and Shift+Enter adds a line break while drafting. Escape cancels the active edit. Press Escape again or choose **Done** to return to reading. Use the check beside an open question to move it to Settled and phrase the conclusion. In read mode, **Ask →** puts an open question in the composer for you to review and send.

## Ask a question

Select the model and effort in the composer. Use All sources or tick individual sources and sections. An empty selection disables Send. Opening another chat keeps the current ticks. The **Capabilities** popover groups **Web search** (disabled with a Settings link when Tavily is not configured), **Feeds** (shown whenever enabled subscriptions exist, defaulting to **All feeds** and optionally narrowed to one Feed group or turned **Off** per conversation without binding any group to a library, searching locally cached Feeds cards via `search_feeds` and reading cached text via `read_source` with zero network requests), **Tools & Python** (with authorized folders and enabled MCP servers), and **Permissions** (**Ask first** vs **Auto**). Compare and Research are explicit methods loaded as unified skill prompts. Ask runs a single append-only native tool-calling loop behind the model gateway (`search_library`, `search_feeds`, `outline`, `read_source`, `look_figure`, `run_python`, `search_web`, `plan`, `ask_user`, and `web_fetch`), injecting the server clock per turn and keeping the wire prefix stable across turns for prompt-cache reuse.

Ask needs a configured language model. The composer links to Settings when a model or key is needed. A model failure leaves a retryable question. Reconnect runs the same startup reads as opening the page. Chats, models and Ask settings each have their own Retry. Send requires a usable model, request settings and a reachable service.

Small scopes are preloaded once into the opening user turn when they fit within 35% of the remaining input budget. Larger scopes send a compact catalog and use `search_library`, `search_feeds`, `outline`, `read_source` and `look_figure`. Feed hits enter through the shared external-provenance boundary (`external_seen` only when `search_feeds` actually admits hits; mixed `search_feeds` + `search_web` batches require a separate reviewed Web step in **Ask first** mode), carry publisher/date citations (`kind: "feed"`), and support one-click **Add to library** / **Save to Inbox** from the evidence panel.

Permission modes apply strictly within enabled capabilities and budgets:
- **Ask first** (default) keeps the conservative review policy: clean `search_web`, directly pasted `web_url`, clean read-only `mcp_call`, and clean `packages_lookup` run directly, while tainted or side-effect calls pause for review with one approval card (and optional **Search & switch to Auto** / **Approve & switch to Auto** secondary action for auto-eligible kinds, which approves the current action and switches both the resumed turn and future desktop sends to **Auto**).
- **Auto** (desktop-only; paired mobile devices receive HTTP 403 and require desktop confirmation) runs `web_search` (when **Web** is on), `web_url` (when **Web** is on, still validated through public-URL policy and pinned fetch), read-only `mcp_call` (`write == false` on enabled MCP servers), and `packages_lookup` (when **Tools** is on) without approval cards. Package installation (`packages`), `command`, `export_folder`, write `mcp_call` (`write == true`), `save_library`, and `organize` still pause for confirmation.

Exact `search_web` queries and `web_fetch` URLs appear live beneath their step rows (both while running and once complete) and remain inspectable in **Evidence & checks → Process**. Unticking or editing a source that entered context cuts the transcript epoch cleanly and resets derived Conversation Brief entries while preserving user-authored Brief edits.

## Answer format

Gunther saves answers as Markdown. Answers, notes and reports share the rendering rules below.

Markdown tables and fenced `` ```visual ``, `` ```svg `` and `` ```mermaid `` blocks are optional. The model chooses whether and how to use them, and the renderer validates each block without executing scripts or loading external resources.

| For | Write | Gunther shows |
| --- | --- | --- |
| Code | A fenced block with a language, such as `` ```python `` or `` ~~~python `` | Code with a language label and Copy. Supported languages get syntax colours. Long blocks can be expanded. |
| Visual | A `` ```visual `` block with declarative static inline HTML/CSS/SVG and an optional attribute-free leading passive `<style>` (allowlisted tag, `.class`, and combinator rules; `@media` blocks skipped) | Compiled into checked inline properties so no author stylesheet enters the `ShadowRoot`, rendered inside `PictureCard` with **Visual \| Code**, **Copy source**, **Expand** (`VisualLightbox`) and synchronous light-theme print. No **Save SVG** button is shown for `visual`. |
| Diagram | A `` ```mermaid `` block | Rendered in strict mode as a local `blob:` `<img>` inside `PictureCard` with **Picture \| Code**, **Copy source**, **Save SVG** and **Expand** (`ImageLightbox`). |
| Spatial drawing | A `` ```svg `` block with one self-contained, unprefixed `<svg>` root and a `viewBox` (explicit `width` and `height` also work) | Sanitized and rendered as a local `blob:` `<img>` inside `PictureCard` with **Picture \| Code**, **Copy source**, **Save SVG**, **Expand** (`ImageLightbox`) and synchronous light-theme print. |
| Math | `$$…$$` inline, opening and closing `$$` on separate lines for a display formula, or a `` ```math `` block for display | KaTeX typesets the formula. Wide display formulas scroll sideways. |
| Other fence | A fenced block with any other language label (including `` ```html ``) or with the label left blank | A code block that preserves the source. |

A single `$` stays a dollar sign, so `$5 and $10` display as prices. Citations (`[n]`) and Checker marks such as `[?]` stay in prose or tables and are skipped inside protected blocks (`code`, `math`, `visual`, `svg`, `mermaid`). Visual blocks add no new claims. When `run_python` is offered for calculations, cite the run and inputs separately and never present hand-drawn data as computed.

Theme tokens differ by render path:

- `` ```visual `` blocks expose Margin light/dark semantic tokens (`--bg`, `--surface`, `--card`, `--line`, `--ink`, `--muted`, `--edge`, `--accent`, `--accent-soft`, `--blue`, `--blue-soft`, `--green`, `--green-soft`, `--amber`, `--amber-soft`, `--font-sans`, `--font-serif`, `--font-mono`) and all 13 `--d-*` aliases.
- Standalone `` ```svg `` drawings resolve the 13 `--d-*` aliases (`--d-bg`, `--d-surface`, `--d-card`, `--d-line`, `--d-ink`, `--d-muted`, `--d-edge`, `--d-accent`, `--d-accent-soft`, `--d-blue`, `--d-blue-soft`, `--d-green`, `--d-green-soft`).
- `` ```mermaid `` diagrams use the renderer's light/dark `themeVariables` palette.
- Designed Slides (`"slide"` profile of `staticFragment.ts`) use their own slide style variables (`--bg`, `--text`, `--panel`, `--accent`, `--font-head`, etc.).

In dark mode, unthemed literal-light visuals and SVGs sit on a paper mat (`data-diagram-surface="paper"`) with light default ink. **Save SVG** exports standalone `svg` and `mermaid` drawings with concrete colours using the light palette (Mermaid diagrams include an opaque background).

One shared static fragment sanitizer (`staticFragment.ts`, used with `"visual"` for Ask/Notes/Reports and `"slide"` for Designed Slides) performs inert `<template>` parsing, isolated DOMPurify sanitization, `@csstools/css-tokenizer` positive CSS property/value validation, and per-instance SVG `defs` ID scoping. For `visual`, an optional leading passive stylesheet (allowlisted tag, `.class`, and combinator rules; `@media` blocks skipped) is compiled into checked inline properties and stripped before mounting, so no author stylesheet enters the `ShadowRoot`. Mermaid runs in strict mode, standalone SVGs are sanitized and mounted as local `blob:` images, and KaTeX disables commands that can load resources or add HTML.

Use fenced `` ```visual ``, `` ```svg `` or `` ```mermaid `` for new visuals and drawings. Older standalone HTML blocks containing one valid, unprefixed `<svg>` remain readable through the legacy converter. Other HTML displays as text. Read-aloud (`tts_narration.py`) classifies `visual`, `svg` and `mermaid` fences as visuals and describes them in words without reading raw markup or code.

The desktop shares the Markdown components across answer, note and report views. The backend uses the same format in its writer instructions, citation checks and narration. [Desktop Markdown](../apps/desktop/src/components/markdown/rich) · [Static fragment sanitizer](../apps/desktop/src/design/staticFragment.ts) · [Writer instructions](../apps/backend/gunther/agent.py) · [Markup parser](../apps/backend/gunther/markup.py) · [Citations](../apps/backend/gunther/citations.py) · [Read-aloud](../apps/backend/gunther/tts_narration.py)

## Evidence and checking

1. Ask runs one native tool-calling trajectory per epoch, appending tool calls and tool observations in order without rewriting earlier previews. Library search returns rich excerpts with section paths and checked Key Result leads; `read_source` expands pinned passages and tables with stable `row_id`s, and `look_figure` inspects figures. A repeated source keeps its number in the conversation pool.
2. When the final answer draft completes, Gunther runs one private shared-prefix verification fork (`report_checks`) over the exact generation prefix without mutating the durable transcript. The verifier supplies verbatim typed support (`quote`, `table_cell`, or `computed` from verified Python stdout/output previews) before classifying each claim, and checks every skill checklist bullet. Unsupported or unverified wording and missing evidence are annotated in place (`[i:n]`, `[p:n]`, `[d:n]`, `[?]`) with zero automatic prose rewrites. Flagged answers offer an explicit **Fix them** button that sends a cached follow-up repair turn (`fixMessageId`) on the same prefix.
3. The answer stores the source revision, block or region and supporting text with its citations. Hover over or tab to a citation number for its source title, location and a short quote, then activate it to open the passage in the Library Inspector. The source count below an answer opens its Evidence list, where you can choose a citation and step between passages. Selecting an answer updates that list without switching away from Studio; choosing Evidence, a source count or a citation opens Evidence explicitly. The answer may read a pinned revision through the verified reader. Search and new reads respect current library membership and Trash.
4. A saved answer with a library citation queues key results for Analysis, and refreshes the Conversation Brief asynchronously on the configured Analysis model. When the answer's verification coverage is complete, Analysis receives only non-computed supported library claims and their original pinned passages. Filing a Home chat queues its eligible answers in the destination library. Research clarification turns, computed-only claims, and answers that cite only live web search results are skipped.

On Home, choose **Evidence & checks** below an answer to open its evidence panel. Review **Answer check**, cited sources and the conversation **Brief**. Expand **Also searched** when available to see uncited results. Select a citation to read its passage. For a web citation, choose **Capture page to Inbox** beside the source or in the passage view to save the page for later filing.

For the selected library answer, **Answer check** summarizes the saved claim verdicts. Expand the summary when there are flagged claims to read what the Checker found. Open **Process** for the search and reading steps and the saved research plan, when available. **Cited** shows each source's kind, location and excerpt beside its number in the answer. A citation card marks partial support or a dispute when the Checker linked that verdict to its source.

An open citation shows the source kind and location when available. Press `[` or `]` outside a text field to step through citations, or `Esc` to return to the overview. When several passages are grouped, choose a chip for two to five passages or use the menu for six or more. Choose **Original** to view an available PDF at the cited page.

Choose **Show in answer** on a numbered **Cited** card or in its detail header to scroll to the first matching number in the selected answer and briefly outline it. In a narrow workspace it also closes the Inspector slide-over and focuses the citation.

The answer actions show **Checking key results…** while Analysis works and a kept count when it finds supported results. Undo removes that answer's contribution. A failed job offers Retry, and a job waiting for Analysis links to Models settings. Open the library's Key results group to inspect the original passages. [Key results](LIBRARY.md#key-results)

Each saved answer keeps up to 20 uncited search hits, starting with up to 12 web hits and filling the remaining slots with library hits. It records the query, a short excerpt and whether the result was kept during gathering. It also records the checked key results that pointed to passages the answer cites, using the citation numbers in the answer. The saved search list stays out of later model prompts.

In Evidence, expand **Key results used** to see the checked sentences and open their numbered passages. **Also searched** counts uncited web and library hits, with web hits first. The cards show the saved query and mark hits excluded during gathering as **Filtered**. Library excerpts open as passages. **Earlier in this conversation** shows citations from previous answers. Each section appears when it has entries.

On a web card or in its passage view, **+ Add to library** captures the page or its PDF through the library's web capture flow. Use **Add all cited** to import missing cited web sources in order. A blocked page shows the server error with **Retry** and a link to open the page in your browser. When the page is saved in place of a linked PDF, the app shows the capture notice. [Capture guide](CAPTURE.md)

Choose **In library · Open** to view the matching source in the reader. The service matches live sources by URL, DOI or arXiv ID. Trash clears the match and Restore brings it back. A Home chat can use the library actions after it is filed.

## Streaming and trace

Ask uses `POST /api/sessions/{id}/messages/stream`. Attach to existing work at `GET /api/sessions/{id}/answer/stream`, or stop it with `POST /api/sessions/{id}/answer/stop`. Home and Library share the answer listener. The stream reports steps and text, then a stored answer or a terminal failure. Terminal events follow persistence and the Activity update. Clients parse SSE on CR, LF and CRLF line breaks.

Turn handling is in [ask_turns.py](../apps/backend/gunther/ask_turns.py) and [ask_api.py](../apps/backend/gunther/ask_api.py). The [agent](../apps/backend/gunther/agent.py) uses [evidence readers](../apps/backend/gunther/evidence_reader.py), [citations](../apps/backend/gunther/citations.py) and [claim checks](../apps/backend/gunther/claim_checks.py). The [Ask exam](../apps/backend/evals/README.md) runs its fixture turns through the same streaming path.

Enable Keep how answers are made in Developer settings and choose **Trace** below a library answer or in its **Answer check** card. Trace opens in the Inspector with the plan, searches, results, grading, writing and checks, with recorded model requests, replies and timing. Back to evidence or Escape returns to the Evidence overview. Saved answers with local provenance remain readable as stored. [Developer settings](SETTINGS.md#developer)
