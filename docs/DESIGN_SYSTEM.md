# Gunther Design System

Margin gives Gunther a warm, near-white workspace, softly raised surfaces and dark ink for text and primary actions. Dark mode uses charcoal with light ink. Reserve clay for small points of emphasis and focus. Let symbols describe actions, tints identify libraries and status colours signal outcomes. Preserve the original colours in charts and documents.

## Composition and review

- Start with the whole window. Find the subject, the current location and the next action at a glance. Give the reading or writing column the most room. Align its title, first line, fields and actions. Use tighter gaps within a group and more space before a new thought.
- Use the Mac system face for interface titles and controls, with local Inter on other platforms. Set everyday controls in regular weight and use medium weight with slightly tighter spacing for headings. Keep Source Serif 4 for extended reading. Scale from `--gx-fs` and respect the Serif and Rounded choices in Settings → Appearance.
- Use spacing and surface changes to group related controls. Keep the toolbar slim and the sidebar distinct from the workspace. Show the current destination with a rounded fill. Give ordinary rows a quieter hover state and make keyboard focus visible in both states.
- Read from the first heading through the next decision, then follow the same path with Tab. Keep the action, any reason it is unavailable and the way forward together. Check empty, loading, filled, failed and saved states. Watch what moves as a count changes, a title wraps, a menu opens or a task finishes.
- Review adjacent pages and tabs together. Compare the full composition first, then inspect glyph centres, label baselines, chevrons, clipping, focus and scroll edges. Repeat with long names, a multi-digit Inbox, manual and automatic rails, narrow panes, 125% scale and the largest text setting. Check native WebKit as well as browser previews, both themes, keyboard navigation, forced colours and reduced motion and transparency.

## Desktop styles

| Files under [design](../apps/desktop/src/design/) | Own |
| --- | --- |
| `tokens.css` | Colours, typography, radius, motion and light/dark tokens |
| `primitives.css` | Native fields, buttons, segmented tabs, library glyphs, menus, banners, loading and empty states |
| `shell.css`, `home.css`, `pages.css` | Navigation, the Home composer and library and Inbox pages |
| `choices.css` | Library picker and composer suggestion menus |
| `legacy.css`, `services.css`, `typography.css` | Library details, Notebook, Settings, Account and typeface choices |
| `prose.css`, `item.css`, `capture.css` | Reading and editing, detail pages and capture surfaces |
| `shortcuts.css`, `BrandMark.tsx`, `LibraryGlyph.tsx` | Shortcut sheet, brand mark and library identity |

| Token | Light | Dark | Use |
| --- | --- | --- | --- |
| `--gx-chrome` | `#f3f2f0` | `#232323` | Toolbar and navigation frame |
| `--gx-canvas` | `#fbfaf8` | `#1b1b1c` | Main content |
| `--gx-sidebar` | `#f7f6f4` | `#202020` | Library dock |
| `--gx-surface` | `#fffefd` | `#2b2a2a` | Fields and raised surfaces |
| `--gx-surface-2` | `#f5f4f1` | `#242424` | Secondary controls and Inspector |
| `--gx-hover` / `--gx-active` | `#eeece9` / `#e7e4e0` | `#343333` / `#3f3c3a` | Hover and selection |
| `--gx-ink` / `--gx-on-ink` | `#26262a` / `#fffefd` | `#f4f2ef` / `#1b1b1c` | Main text, primary action fill and contrasting label |
| `--gx-ink-2` / `--gx-muted` | `#424143` / `#595654` | `#dfddda` / `#ccc9c5` | Supporting labels and secondary text |
| `--gx-faint` / `--gx-ghost` | `#676463` | `#bdb9b4` | Metadata, placeholders and hints |
| `--gx-brand` / `--gx-focus` | `#85564a` / `#775247` | `#e2b3a3` / `#e9b9aa` | Clay accents and keyboard focus |
| `--gx-control-border` | `#85817e` | `#94918e` | Text field lower edge |
| `--gx-id-green` / `--gx-danger` | `#3d6651` / `#a23833` | `#9fc8af` / `#f0a39b` | Success and destructive actions |

Apply Light, Dark or Match system before paint. Use [tokens.css](../apps/desktop/src/design/tokens.css) for colours, radii, motion and stacking order. Keep text contrast at least 4.5∶1 and functional cues and focus at least 3∶1 against adjacent surfaces. Check both themes over light and dark content. Text selection preserves the surrounding text colour.

Use translucent material only on floating menus, pickers and contextual popovers. Apply `background: var(--gx-glass-bg)`, `--gx-glass-border` and `--gx-glass-shadow` once on the outer surface. Use `--gx-glass-filter` for both standard and WebKit backdrop filters. The subtle highlight and warm shadow lift the menu above the page. Unsupported browsers, print, increased contrast, reduced transparency and forced colours use opaque surfaces.

Include each floating surface in the glass text rule in `tokens.css`. It strengthens secondary labels, accents and status colours locally. Check small menu text over black in light mode and over white in dark mode, including the brightest part of the reflection.

[Primitives](../apps/desktop/src/design/primitives.css) keep native fields at a 36px minimum that grows with text. A darker lower edge identifies text fields at rest. Single selects use paired chevrons with a native menu. Forced colours restore the platform indicator. Standard fields and clipped lists draw a 2px focus outline inside. Bordered actions hide their edge during keyboard focus. Regular actions start at 32px and compact actions at 28px. Use tabular figures for counts, charts and times.

Home and Chat composers keep their soft shadow and mark focus with an ink caret and a 1px lower edge in `--gx-control-border`. Compact searches and filters use a 2px inset line. Clear receives its own keyboard outline when focus leaves the input. Increased contrast and forced colours give focused fields a full inset outline.

The Inbox and recording tabs share a compact segmented track. The active segment lifts inside the track and retains a visible marker in increased contrast. Keep the track scrollable when labels grow.

The app sidebar collapses automatically at 1080px and below or inside a library. Pinning it open shows names and library actions. **Reset to automatic** appears only after a manual override. Both collapse paths share one rail layout. Centre the icon, avatar or library glyph on the rail and position counts independently. Above 99, the rail shows **99+** and Inbox keeps its exact accessible count. Preserve the native drag region, the theme button and the shortcut registry’s Search label as the breadcrumb yields space.

The library dialog opens on Name and previews the initial and colour on its library glyph. Keep the guiding question and description in the same form and put any missing requirement by the save action. The same sheet edits existing details.

The Library workspace uses `--gx-sidebar` for Library, `--gx-canvas` for the middle, and `--gx-surface-2` for Inspector. Their headers share a 44px minimum height and hairline, growing with text size. Chats, Sources and Key Results share a compact group heading. Home and Library Chat share one unified two-zone composer: the left cluster holds **Scope** + the **[Capabilities ▾]** trigger (which opens a stay-open glass popover for **Web search**, **Feeds**, **Tools & Python**, and **Permissions**) + the dedicated **[⚡ Auto]** brake pill (rendered only when Auto is on, in clay emphasis); the right cluster holds **Model · Effort · Mic · Send**. At the standard 480px Library Chat width, compact active summaries keep all controls on one row without overflowing or wrapping awkwardly; crowded states or `Stop and write` wrap cleanly by cluster. In forced colors, focused shared composers show an explicit `Highlight` outline. Answers render serif text on the canvas with sans user question cards, ink citations and orchid focus.

Studio, Sources and Chats share one body-portaled action menu (`ArtifactMenu` / `PopMenu`) with edge flipping, arrow navigation and focus restoration. Studio tiles and output rows pair a catalog icon with a title and details that wrap as the Inspector resizes. Current rows use a rounded selection fill. Row menus appear on hover or keyboard focus and stay visible on touch. Empty Studio shows all ten creation tiles. From the first work card, **New output** opens the picker and choosing a type closes it. [Studio outputs](OUTPUTS.md#conversations-and-versions)

The Inspector uses segmented tabs and tabular Evidence counts. When an answer is selected, Evidence opens with **Answer check**, then **Cited sources**, then the collapsible **Brief**; clicking an answer's source count opens Evidence and focuses the **Cited sources** heading. With no answer selected, **Scope** precedes **Brief**. Supporting provenance uses foldable rows. The Brief uses serif for the goal, selectable text for reading, and inline fields in edit mode. [Conversation Brief](ASK.md#conversation-brief)

Source cards and citation details share the same compact kind mark. Coverage bars and conclusion accents use the existing status colours. The citation header puts the number, source kind, title and locator together. Use passage chips for two to five passages and a select menu for larger lists. Evidence detail leads with a shorter saved quote when it occurs exactly once in the passage. **Show context** reveals the full passage with the quote marked in place. A long passage without a distinct quote starts with a verbatim preview and **Show full passage**.

Lucide icons follow the label colour and shared stroke weight. Show each library with a centred ink initial on a rounded square tinted in its chosen colour. Use the library symbol for an absent initial. The selected library row takes a lighter wash of the same colour. Keep the full name accessible on the compact rail.

Use `--gx-press` for 85ms press feedback. Hover, release and longer transitions use 110, 180 and 240ms. Change colour, shadow or scale without moving neighbouring controls. Let a second interaction interrupt the first. Reserve looping animations for work in progress. Reduced motion removes shared press scaling and shortens transitions and animations to 1ms. Edited live-capture words keep their static two-second underline.

Use `backwards` fill for page and popover entrance animations. This releases the animated opacity and transform when the entrance ends. A retained page layer can leave text sharply visible through a child popover in Chromium by limiting the backdrop available to blur.

**Show in answer** scrolls within Chat and fades a 2 px ink outline over 1.2 seconds. With reduced motion, the outline holds for the same duration and clears without animation.

## Library workspace widths

The three columns are Library, middle and Inspector. Measure `W` from `.library-workspace` after app navigation and `L` from the Library track's outer width including its border. Observe both so a dock drag recalculates capacity even when the window stays the same. The Library dock is 200–360px, with a 260px default and 44px rail. The live Inspector calculation uses CSS pixels.

```text
R        = W - L
Imax     = min(960, floor(R / 2), floor(R - 480))
Idefault = clamp(336, round(R / 3), 400)
I        = clamp(280, chosenInspectorWidth ?? Idefault, Imax)  when Imax >= 280
M        = W - L - effectiveInspectorTrack
```

The sizing rule reserves 480px for the middle and gives the Inspector at most half the space left by the Library. Studio, Evidence Passage, images and Original PDF use the same dock bounds. Original uses the full Inspector panel and its measured Fit. A capacity clamp preserves the stored choice. Dock grips support 24px keyboard steps and double-click reset to the live default.

Viewport collapse and overlay rules use 840px for Library, 1080px for Inspector and the 1200px Library rail preference for wide readers. Workspace capacity can force a rail sooner. At `W >= 568px`, a Library that cannot fit beside a 480px middle and the right rail uses the 44px track. An Inspector that cannot dock uses a 44px rail and opens as an overlay. At `W < 568px`, a single 44px **Workspace panels** strip above Chat, Source, Setup and Output holds the Library, Evidence and Studio controls. The side tracks become zero and overlays open below the strip within the workspace. One overlay opens at a time. Escape backs out of Evidence detail before closing an overlay and focus returns to its trigger. [Workspace columns](../apps/desktop/src/pages/KnowledgeBaseWorkspace.tsx) · [Inspector and Studio styles](../apps/desktop/src/pages/libraryWorkspace.css)

Studio centers its sections at up to `45rem`. The tile grid uses `repeat(auto-fit, minmax(min(100%, 7.5rem), 1fr))` with an 8px gap. The output card grid uses `repeat(auto-fill, minmax(min(100%, 17rem), 1fr))` and retains newest-first order. Evidence passages and their context use a centered measure of up to `66ch`. [Evidence styles](../apps/desktop/src/design/evidence.css)

## Output reader widths

`.library-middle-page` owns scrolling and the `library-reader` inline-size container. The `article.output-reader` uses the middle pane's full width and an inline gutter of `clamp(16px, 2.5cqi, 32px)`. Each `.reader-track` is centered and capped by the available width inside that gutter. `data-kind` identifies the output shape, and `data-mode` identifies read, edit or plan. Reading uses local Source Serif 4 and controls follow the interface typeface. Citation numbers retain a visible keyboard focus indicator.

| `data-track` | Width and behavior |
| --- | --- |
| `prose` | Up to `min(66ch, 760px)` for narrative and conversation controls. |
| `structured` | Up to 960px for flashcard and quiz surfaces, audio transport and voices. Prompts, explanations and transcript text use up to `66ch`. |
| `report` | Up to 1280px for the report and exhibits. Headings, navigation and body text align to a nested prose column. Markdown wrappers in the preamble and sections, including the summary section, span the full grid. Their `.rp-table` children and structured `.rp-exhibit` blocks can use that width. Dense tables and display math scroll locally. |
| `deck` | Saved readers cap the 16:9 stage at `max(480px, (100vh - var(--stage-overhead)) × 16/9)` within the available width, using `364px` as the initial fallback and measuring the mounted heading, toolbar, active notices, thumbnail strip and open anchored **Refine** form on resize and font load. The height budget leaves room for the toolbar and one full thumbnail row with numbers even when a long title wraps. Short windows and expanded findings can scroll. Reveal uses 1280×720 internally. Notes text and fit notices cap at `66ch`. Present opens in a full-window layer. |
| `review` | Up to 1320px with 20px inline insets. Full-size slide renders scroll inside the preview. |
| `plan` | Initial Setup uses one centered column up to `min(66ch, 760px)`. Proposal and question review use up to 1200px. At `64em` of reader width the review and settings split into `2fr` and `1fr` tracks with a 24px gap. |
| `full` | Uses the available inner width for the mind map and Edit. All Edit readers use two equal columns with a 24px gap and stack at `@container library-reader (max-width: 50em)`. |

Report table exhibits use their data's natural width within the available track. Caption and source blocks have inline size containment so their wording wraps to the table's width. Charts retain the wider stage. Timeline entries keep the rail, headings and supporting content together in the prose column, with dense tables scrolling inside the entry. Contents opens in a bounded menu below the navigation bar, with room for every ordinal digit at the selected text size. Escape closes it and returns focus to its summary.

Initial Setup shows primary creative options upfront, folds advanced options into **More options** (auto-opening when a blocker targets one of them), and places the sticky **Plan** action and its blocker below the settings. The plan review action bar also sticks to the bottom of the middle pane's scroller; a ResizeObserver keeps scroll padding equal to the footer height so fields, feedback and history stay reachable at any text size. Outline rows show Heading, Goal and row actions, with **Notes & layout** behind an explicit per-row toggle keyed by stable row ID. Existing preference rows use textareas that wrap and grow with their content as the settings column narrows. [Planning styles](../apps/desktop/src/outputs/planning.css)

Saved Slides use the 28px base title token and place idle plan, preferences and rendered-review controls after thumbnails and notes. **Refine slide** targets the current slide, and its toolbar surfaces that slide's check findings and coverage flags. Keep verdicts and affected claims inline, with optional checker notes in a local **Check details** disclosure.

Print uses a dedicated `#print-root`. A4 output prepares at 178mm with static numbered citations. Slide print uses the native 1280×720 stage. The screen tracks and container rules stay outside these print measurements. [Reader styles](../apps/desktop/src/outputs/outputs.css) · [Report styles](../apps/desktop/src/outputs/deck/report.css) · [Studio exports](STUDIO_FORMAT.md#6-exports-desktop)

## Panels and reading

- Use shared primary, quiet and ghost buttons. Icon buttons carry an accessible name. Name the action where the user needs to decide.
- Home is a single-column Research Desk. Show active or failed work and a nonempty Inbox first, then **Continue** with chats and outputs in date order, **Recent captures** and **Checked key results**. Hide empty sections. A fresh workspace offers **Capture**, **Create a library** and **Ask with Web**.
- Keep one sticky composer visible. The **Search** and **Ask** switch starts in Search. Search stays within the workspace and offers filters by result type. Use the arrow keys to move between matches and Enter to open one. In either mode, `@` opens a labelled library list with an active descendant. Each selection adds a removable scope chip. Ask adds model, effort and a per-question Web switch. In a conversation, the composer moves below the answers. **Evidence & checks** opens beside the selected answer.
- Library Contents opens a source in the middle pane. Keep Summary, paper details and full content in one reading column, with a compact **Details** disclosure and inline note editing. **Back to chat** preserves the draft and scroll position. Inbox, Search, Feeds and sources outside the current library use standalone item pages with the same reading and editing components. Use the stable source ID when opening or updating a row.
- Source pages give the original and its reading a single home. Use the matching reader for notes, recordings, captured web pages, documents, photos and tables. Display reading status, evidence and filing options beside the content where available.
- Markdown uses React Markdown and GFM. Render text and trusted local evidence through their readers, and use links for remote images. CodeMirror provides the Markdown editing commands. The saved content is portable Markdown.
- Code blocks use a mono font, a language label and a Copy action. Syntax colours follow the app theme. Closed blocks over 25 lines show the first 20 with a **Show all** control. Print shows every line with the light palette.
- Fenced visual cards share one `PictureCard` component with two isolated paths: standalone `` ```svg `` and `` ```mermaid `` stay on the `blob:` `<img>` boundary (`Picture | Code`, `Copy source`, `Save SVG` and `ImageLightbox`), while `` ```visual `` mounts a validated passive DOM fragment in a host-owned open `ShadowRoot` (`contain: content; isolation: isolate`, `Visual | Code`, `Copy source`, `VisualLightbox` and synchronous light-theme print, with no `Save SVG`). Ordinary `` ```html `` remains a `CodeBlock`.
- One shared static fragment sanitizer (`staticFragment.ts`, with `"visual"` and `"slide"` profiles unifying Ask visuals and Designed Slides) handles inert `<template>` parsing, isolated DOMPurify filtering, `@csstools/css-tokenizer` positive CSS validation (compiling an optional leading passive stylesheet — allowlisted tag, `.class`, and combinator rules; `@media` blocks skipped — into checked inline properties for `visual` so no author stylesheet enters the `ShadowRoot`), and per-instance SVG `defs` ID scoping.
- Theme token support depends on the render path: `` ```visual `` exposes Margin light/dark semantic tokens (`--bg`, `--surface`, `--card`, `--line`, `--ink`, `--muted`, `--edge`, `--accent`, `--accent-soft`, `--blue`, `--blue-soft`, `--green`, `--green-soft`, `--amber`, `--amber-soft`, `--font-sans`, `--font-serif`, `--font-mono`) plus all 13 `--d-*` aliases; standalone `` ```svg `` resolves the 13 `--d-*` aliases; `` ```mermaid `` uses the renderer's light/dark `themeVariables` palette; and Designed Slides (`"slide"` profile) use their own slide style variables (`--bg`, `--text`, `--panel`, `--accent`, `--font-head`, etc.). **Save SVG** exports standalone `svg` and `mermaid` drawings using the light palette for themed diagrams. Unthemed literal-light visuals and SVGs, including legacy drawings, keep a paper canvas (`data-diagram-surface="paper"`) with light default ink and subtle framing in dark mode. Evidence figures and PDF pages use the same paper treatment.
- Limit SVG/Mermaid picture cards to the drawing's intrinsic size and let `visual` cards span the reading column. Keep the view switch visible and reveal secondary actions on hover or keyboard focus.
- Moving to Trash offers Undo. Restore is available from Trash. Delete forever and Empty Trash require inline confirmation. [Library and Trash](LIBRARY.md#trash)

## Keyboard

The [shortcut registry](../apps/desktop/src/shortcuts/shortcuts.ts) supplies matching and labels. The desktop shell handles native menu shortcuts once. Single-letter shortcuts pause in editable fields, and Esc dismisses the topmost layer first. Use Cmd on macOS and Ctrl for the platform modifier elsewhere.

| macOS keys | Action |
| --- | --- |
| Cmd+K or / | Search |
| Cmd+, and Cmd+/ | Settings and the shortcut sheet |
| Cmd+1 / Cmd+2 / Cmd+3 | Home / Libraries / Inbox |
| Cmd+Shift+C / Cmd+Shift+R / Cmd+N | Capture / new recording / new note |
| Cmd+1–6 in Capture, Cmd+Return | Switch capture kind, save |
| J / K, arrows and Return | Navigate or open an item |
| E and Cmd+E | Edit a note and switch writing or preview |
| Space and Left / Right | Play or pause a recording and seek by five seconds (when the audio transport has focus) |
| Cmd+Backspace, Cmd+Z | Move an item to Trash and undo |
| Cmd+Shift+M and macOS Option+Space | Ask dictation and global dictation |

The tray icon and menu follow capture state. [Capture and menu bar](CAPTURE.md#dictation-and-menu-bar)

## Accessibility

Keep the workspace's main, navigation and banner landmarks. Label dialogs and input controls. Modal dialogs (Move Picker, Shortcut Sheet, Image Lightbox, Slides Present, Capture overlay and library sheets) trap Tab/Shift+Tab focus, mark background subtrees inert, and restore focus to their opener on close. Announce changing counts and status, give controls a visible focus state, and keep reading contrast in both themes. Use the reduced-motion setting for every surface. Desktop pages use shared test fixtures to exercise their accessible names and controls.
