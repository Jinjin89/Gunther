# Gunther Design System

Use neutral page surfaces and ink for actions, citations and keyboard focus. Green marks Gunther and grounded or saved work. Library identity, source kinds and status use small colour accents. Use local Source Serif 4 for titles and reading, and local Inter for controls (with Settings → Appearance serif and rounded overrides).

## Desktop styles

| Files under [design](../apps/desktop/src/design/) | Own |
| --- | --- |
| `tokens.css` | Colours, typography, radius, motion and light/dark tokens |
| `primitives.css` | Buttons, tabs, icons, menus, banners, loading and empty states |
| `shell.css`, `home.css`, `pages.css` | Navigation, the Home composer and library and Inbox pages |
| `legacy.css` | Shared surface rules for Ask, Notebook, Settings and Account |
| `prose.css`, `item.css`, `capture.css` | Reading and editing, detail pages and capture surfaces |
| `shortcuts.css`, `BrandMark.tsx`, `LibraryGlyph.tsx` | Shortcut sheet, brand mark and library identity |

| Token | Light | Dark | Use |
| --- | --- | --- | --- |
| `--gx-chrome` | `#edf1ee` | `#121514` | Continuous app frame behind the titlebar and sidebar |
| `--gx-canvas` | `#fcfcfa` | `#1a1c1b` | Recessed writing and reading paper |
| `--gx-sidebar` | `#f3f5f3` | `#161918` | Internal Library dock surface |
| `--gx-surface` | `#ffffff` | `#222524` | Cards, elevated nav selection and panels |
| `--gx-surface-2` | `#f5f7f5` | `#1f2221` | Secondary surfaces, including the Library Inspector |
| `--gx-ink` | `#181a18` | `#f1f2ee` | Text and primary actions |
| `--gx-muted` / `--gx-faint` | `#50554f` / `#5b605a` | `#bcc2bb` / `#aab1a9` | Secondary text |
| `--gx-ghost` | `#646963` | `#9aa199` | Low-emphasis hints and placeholders (4.5:1+ on all paper and chrome surfaces) |
| `--gx-warning` | `#835006` | `#e3b664` | Quiet warning text and status accents |
| `--gx-brand` | `#16745c` | `#5fbf9f` | Brand mark and grounded or saved status |

Choose tokens from the CSS when adding surfaces. Radii use `--gx-radius-xs` (`6px`), `sm` (`9px`), `md` (`12px`), `lg` (`16px`), `xl` (`22px`) and `pill` (`999px`); size nested radii to their insets. Use `--gx-hover` and `--gx-active` for hover and selection, `--gx-card-shadow` for paper elevation with a fine top-left lit rim and subtle reflected mint edge, `--gx-danger` for errors and destructive actions, and `--gx-z-sticky`, `--gx-z-overlay`, `--gx-z-menu`, `--gx-z-modal` and `--gx-z-toast` for stacking layers. Optical glass uses `--gx-glass-bg`, `--gx-glass-border`, `--gx-glass-shadow` and paired `-webkit-backdrop-filter` / `backdrop-filter: var(--gx-glass-filter)` on floating menus, overlays, sticky bars and the activity panel (with `--gx-scrim-filter` on dimmed scrims). Defaults are opaque high-contrast fallbacks; translucency and blur turn on together only inside `@media screen` and `@supports`, and opt out under `prefers-reduced-transparency: reduce`, `forced-colors: active` and print. Avoid nesting backdrop filters or clipping fixed portals. Keyboard focus uses a 2 px ink outline (`outline-offset: 2px`, `-2px` inside scrollable tab strips and lists, or container ink border on composite inputs). Apply the selected Light, Dark or Match system appearance before paint. Reading prose scales with `--gx-fs`. Use tabular figures for counters, charts and times.

The adaptive app sidebar collapses automatically at `<= 1080px` and in a library workspace; pinning it open shows full navigation labels and libraries, and **Reset to automatic** appears in the sidebar footer only after a manual override. The continuous chrome wraps titlebar and sidebar seamlessly around the curved top-left workspace corner (`--gx-radius-lg`) without consuming layout width or height. The titlebar lets its breadcrumb take free space and yield naturally to controls, keeps the theme button visible at narrow widths and uses the shared shortcut registry for Search.

The Library workspace uses `--gx-sidebar` for Library, `--gx-canvas` for the middle, and `--gx-surface-2` with `--gx-surface` cards for Inspector. Their headers share a 44px minimum height and hairline, growing cleanly with text size. Chats, Sources and Key Results headings share `--gx-text-2xs`, `0.06em` uppercase tracking and a 36px row rhythm. Library Chat shares Home's directional optical glass composer surface, keeping controls on one row at default desktop widths so the flexible model label shrinks before wrapping while effort, scope, web, mic and Send stay reachable. In compact or crowded states (such as selected sources with Clear and Stop and write), scope + Clear, model + effort and mic + Send stay grouped and wrap cleanly onto separate rows rather than overlapping or collapsing the model label; Chat hides the secondary provider label inside the chip to prioritize the model name (keeping full names in `aria-label`, `title` and the menu). In forced colors, focused shared composers show an explicit `Highlight` outline. Answers render serif text on the canvas with sans user question cards, neutral ink citations and ink focus treatments.

Studio, Sources and Chats share one body-portaled action menu (`ArtifactMenu` / `PopMenu`) with edge flipping, arrow navigation and focus restoration. Studio tiles and output cards use paper surfaces with subtle elevation; rows use a 16 px catalog icon, a 14 px semibold title and 12 px details. Titles and details wrap as the Inspector resizes. The current row has a 2 px ink rule. Row menus appear on hover or keyboard focus and stay visible on touch. Empty Studio shows all ten creation tiles. From the first work card, **New output** opens the picker and choosing a type closes it. [Studio outputs](OUTPUTS.md#conversations-and-versions)

The Inspector uses underlined tabs and tabular Evidence counts. When an answer is selected, Evidence opens with **Answer check**, then **Cited sources**, then the collapsible **Brief**; clicking an answer's source count opens Evidence and focuses the **Cited sources** heading. With no answer selected, **Scope** precedes **Brief**. Supporting provenance uses foldable rows. The Brief uses serif for the goal, selectable text for reading, and inline fields in edit mode. [Conversation Brief](ASK.md#conversation-brief)

Source cards and citation details share the same compact kind mark. Coverage bars and conclusion accents use the existing status colours. The citation header puts the number, source kind, title and locator together. Use passage chips for two to five passages and a select menu for larger lists. Evidence detail leads with a shorter saved quote when it occurs exactly once in the passage. **Show context** reveals the full passage with the quote marked in place. A long passage without a distinct quote starts with a verbatim preview and **Show full passage**.

Lucide icons use a neutral stroke and the shared icon sizing. Use a library glyph with its colour and initial to label a library in lists, scope choices and results. Use the brand mark to indicate search or answer activity.

Motion signals a change or work in progress. The fast, regular and slow tokens are 120, 180 and 280 ms. Use the common keyframes for entrances, menu popups, loading and the brand mark, preferring `backwards` fill mode so elements do not leave lingering backdrop roots. Under `prefers-reduced-motion: reduce`, `tokens.css` zeroes animation and transition delays globally and cuts durations to 1 ms; `capture.css` keeps `.lp-changed`'s static 2-second dotted underline hold for edited live-capture words.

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

`.library-middle-page` owns scrolling and the `library-reader` inline-size container. The `article.output-reader` uses the middle pane's full width and an inline gutter of `clamp(16px, 2.5cqi, 32px)`. Each `.reader-track` is centered and capped by the available width inside that gutter. `data-kind` identifies the output shape, and `data-mode` identifies read, edit or plan. Reading uses local Source Serif 4 and controls use Inter with the appearance setting's overrides. Citation numbers retain a visible keyboard focus indicator.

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

- Use shared ink, quiet and ghost buttons. Icon buttons carry an accessible name. Name the action where the user needs to decide.
- Home starts with search and keeps one composer visible at a time. Opening Ask collapses the top search bar into a compact context bar with Search, library scope, Web and model controls; filing uses the shared `LibraryPicker`. `@` opens the library list, and selecting a library adds a removable scope chip. Arrow keys and Enter move and open results. Use the labelled listbox and active descendant for the scope menu.
- Library Contents shows sections and source rows. A source opens in its own detail page from Contents, search or Inbox. The detail toolbar handles navigation and Trash. Use the stable source identity when opening or updating a row.
- Source pages give the original and its reading a single home. Use the matching reader for notes, recordings, captured web pages, documents, photos and tables. Display reading status, evidence and filing options beside the content where available.
- Markdown uses React Markdown and GFM. Render text and trusted local evidence through their readers, and use links for remote images. CodeMirror provides the Markdown editing commands. The saved content is portable Markdown.
- Code blocks use a mono font, a language label and a Copy action. Syntax colours follow the app theme. Closed blocks over 25 lines show the first 20 with a **Show all** control. Print shows every line with the light palette.
- Picture cards, evidence figures and PDF pages use a paper canvas with subtle framing on dark screens so light figures never clash harshly against dark surfaces, and preserve drawing intrinsic size as a maximum. Mermaid uses the neutral palette in both themes. Keep Picture and Code visible, and reveal Copy, Save and Expand on hover or keyboard focus.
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
