# Settings

Use Settings to configure providers, app behavior and diagnostics. The installed desktop stores model and service settings in its private config directory. The backend also accepts `SERVICE_SETTINGS_FILE` and environment defaults. Saved values take precedence. A successful save writes the file before applying changes to the running service.

The sidebar has seven topics. An attention dot marks a model job, library or connection that needs repair. Hover over the dot for details and the number of affected jobs. A feature you switch off clears its own warning.

## General

Choose the theme, typography, Ask answer style and menu bar behavior. **Tool approval in Ask** shares the Ask composer's preference. In **Ask** mode you review tool actions before they run. Ask may read eligible URLs you supply directly. **Auto** also lets eligible read and search tools and Python run automatically. Both modes still require your approval for actions with side effects, such as MCP writes. Under **Keyboard shortcuts**, choose **Show all** for the shortcut list.

## Models & Voice

Choose **Language models**, **Transcription**, **Read aloud**, **Dictation & microphone** or **Usage** from the tabs at the top of the pane. The tab strip stays in view as you scroll. Old Voice and Usage shortcuts still open their corresponding tab.

The Language models, Transcription and Read aloud provider forms each keep an independent draft. **Test connection** checks the current fields. **Save** applies your edits and **Discard** restores the saved values. Check the saved key source before changing a server address. An edited address can require its own key.

### Language models

Add a provider with its address, key, protocol (`Auto`, `Responses`, `Messages`, or `Chat`), and model IDs. Fetch models where the provider supports it, or enter an ID directly. Choose the model's vision and thinking capabilities and test the connection (including synthetic tool-calling protocol probing for compatible servers). Official OpenAI and Anthropic origins automatically select native `Responses` and `Messages`; custom base URLs default to `Chat` unless explicitly configured or verified by probing. Changing a keyed provider's server origin clears the inherited saved key so credentials are never forwarded to another host. Provider presets and defaults live in the registry. [Model registry](../apps/backend/gunther/model_registry.py)

| Job | Use |
| --- | --- |
| Analysis | Capture analysis, structure review, summaries, topic overviews and async Conversation Briefs |
| Ask | Answers and research turns |
| Outputs | Studio builds and work on saved reports and decks |
| Photos | Image-aware capture summaries |

Ask shows a missing model or key when it has no usable choice. Outputs resolves its own model and fallback. Ask conversations can switch model and effort. Gunther records the model for each answer and replays reasoning only where the chosen model's protocol needs it (encrypted items on Responses, signed thinking blocks on Messages, full-history `reasoning_content` on DeepSeek/Kimi K3/reasoners, and turn-scoped replay on GLM/Qwen). The common effort scale runs from Off through Max. The gateway adapts it to the provider and reports the effort used. [Model gateway](../apps/backend/gunther/llm.py) · [Effort profiles](../apps/backend/gunther/model_profiles.py)

Configure source summaries below Language models. The desktop displays masked credentials and the selected key source. Only the desktop owner can edit providers and run connection tests.

### Transcription

Choose **Off** for Recording or Ask dictation to suspend that job. The capability pills for the selected model explain live streaming, file uploads, second passes, vocabulary and language support. Per-model checks show which models connected and which need attention. A warning can mean that only some models passed or that a check could verify just one connection method.

Choose a model separately for **Recording** and **Ask dictation**. If you remove a provider or a job’s selected model, the job stops sending audio and asks you to choose a replacement. Adding another provider keeps that job unassigned. Choose a model to enable its language and minute-check options.

Gunther can reuse keys from **Language models** for DeepSeek, Qwen, GLM and OpenAI. It checks each saved connection in Language models order and uses the first key with the same provider, scheme, host and port. Qwen also checks **Read aloud** after Models. An address in another region or on a different port needs its own matching key. A key entered directly in Transcription takes priority.

**Test connection** checks the selected speech models. A failed check means that none of the tested models connected. A warning names the unavailable model or connection method when another one worked. DeepSeek and GLM may receive a half-second of silence to check their upload routes.

| Provider | How it transcribes | Settings and limits |
| --- | --- | --- |
| DeepSeek ASR | Gunther sends one WAV file per request to `https://api.deepseek.com/v1/tools/asr`. | The endpoint always uses `deepseek-asr`. You can rename its display label. It detects language and accepts up to 115 seconds and 8 MiB per upload. |
| Qwen on DashScope | `paraformer-realtime-v2` and `fun-asr-realtime` work live. Qwen-Audio can stream or accept uploads. | Gunther streams 16 kHz audio. Choose Paraformer v2 for 16 kHz. The 8 kHz variants require a different input rate. Paraformer defaults to Chinese and English. Fun-ASR accepts an optional language code. Both live-only families receive audio without vocabulary context. |
| GLM-ASR | `glm-asr-2512` receives clips at `https://open.bigmodel.cn/api/paas/v4/audio/transcriptions`. | Up to 28 seconds per upload. GLM detects the language. Gunther sends vocabulary terms as a JSON array in `hotwords` and uses the recording title as the optional prompt. |
| OpenAI and compatible servers | Gunther sends WAV clips to `/audio/transcriptions`. | Supports a language code and vocabulary prompt. |
| SenseVoice | A local service transcribes clips cut at pauses. | Audio stays on the configured computer or network. |

Gunther cuts long recordings at pauses and keeps every clip within the selected model’s duration limit. If the voice detector misses a quiet recording that contains audio, Gunther sends it in bounded clips. Choose a Recording model that accepts uploads to revisit a stretch or transcribe the whole recording again.

Save up to 60 **Vocabulary & terms** entries of 80 characters each. Your terms and recording title supply hints to models that accept them. Qwen-Audio receives context turns. OpenAI and compatible servers receive a prompt. **Check each minute again** starts off and is available for Recording models that accept uploads and hints. Turning it on sends the audio a second time. [Transcription registry](../apps/backend/gunther/speech_registry.py) · [Live transcript](CAPTURE.md#live-transcript-v2)

### Read aloud

A provider can reuse a Language models or Transcription credential only for the same scheme, host and effective port. The saved key source appears beside the key field. If macOS blocks speaker access during a sample, follow the player’s instructions and retry playback.

Use Listen below an Ask answer or turn on automatic reading for new answers. Configure the Answers speech job, provider, model and voice. The narrator prepares a spoken script from the answer. Playback starts from the first available speech part, and the app can show the script and reuse a completed clip. Missing configuration or a synthesis failure appears in the player. Settings offers voice samples and a cache clear control. A replaced or failed sample releases its audio URL, and leaving the sample view releases the remaining URL. [Speech routes](../apps/backend/gunther/tts_api.py)

### Dictation & microphone

Choose an input device for dictation, global voice input and lecture recordings. Check permission and choose **Test microphone** to watch the local input meter while you speak. **Stop test** releases the microphone. On macOS, **Option+Space** opens the floating panel over any app and pressing it again copies the retained transcript. Use **Cmd+Shift+M** on macOS or **Ctrl+Shift+M** elsewhere to dictate into Ask and Search. If the meter moves but words never appear, check the selected transcription job.

### Usage

Usage shows requests and reported input, cached, output and reasoning tokens by local day, provider/model and job. Pick Today, 7 days, 30 days or All, inspect recent requests or clear the history. The service records requests through the shared model gateway. Providers that omit token counts leave those fields unavailable. Studio shares a stable material prefix, puts the task after it and warms the prefix before running parallel requests. [Usage API](../apps/backend/gunther/usage_api.py) · [Studio requests](../apps/backend/gunther/studio/requests.py)

## Search & Feeds

Semantic search runs locally. Configure the web search key here for searches you enable in Ask. Under **Feeds**, each change to reading mode or target language saves immediately for the current workspace. Bilingual and Translated modes send the visible headlines, summaries and opened article to the Analysis model.

Expand the optional **RSSHub feed bridge** to test an address, save a connection or disconnect and clear it. A configured bridge opens expanded. Changing its destination requires a new access key when the server needs one.

## Tools

Open **Settings → Tools** and choose **Set up Python** to install a private Python 3.12 runtime and pinned starter packages with uv. To install from a local archive, choose **Import offline pack…**. Python is ready once the sandbox self-test passes and the installed starter pack passes a smoke test inside the sandbox. Gunther caches the smoke test result. Choose **Verify** to rerun both checks and see the stage and reason for any failure.

Python scripts and approved commands run offline through `gunther-runner` with a clean environment, read-only inputs and a writable work folder. On macOS and Linux, each script or registered command runs in a single process with no child processes, while libraries such as NumPy and OpenBLAS can still use multiple threads.

The vault stays outside the sandbox. Before each launch, a canary process checks that protected reads and writes, input changes and network connections in either direction are blocked, and that the work folder is writable. If verification fails, the tool cannot start.

| Platform | Isolation and memory limits |
| --- | --- |
| macOS | Apple Seatbelt and a physical footprint limit |
| Linux | Landlock ABI v3 or later and seccomp, with a resident set size (RSS) limit |
| Windows | Less Privileged AppContainer (LPAC) and Job Objects for memory and process limits |

**Only test or enable `stdio` MCP servers you trust.** Testing or using one starts an unsandboxed local process with your account’s file permissions and network access.

## Library & storage

Review the library folder, local workbook status, disk usage against quota, retention of trashed items and the time of the latest automatic backup. Opening this pane asks the local service to measure managed disk use and find the latest automatic backup. The sidebar checks folder health without scanning files. A completed move shows the new location even if the storage read fails. If the move could not be confirmed and the service is unavailable, reconnect to verify the folder before moving or copying its path.

**Export settings (redacted)** saves `settings-redacted.json` through the desktop save dialog or a browser download. The JSON includes settings, provider metadata and your custom transcription vocabulary. It omits API keys, tokens and other secrets. Review the vocabulary before sharing. Cancelling the desktop dialog ends the export. If your browser cannot download the file, choose **Copy JSON** to put the export on the clipboard.

## Devices

**Mobile connection & pairing** shows the current phone address, gateway phase, and the proxy route. **Direct** connects without a proxy. **Via proxy** shows the proxy host and port. During startup or retry Gunther checks the gateway automatically. Use **Refresh** for a manual check. Generate a two-minute code and choose **Copy all details** to transfer the one-time code, pairing ID, address and certificate details to the phone.

Expand **Remote relay** to edit a draft and use **Test connection** to check the destination and route before saving. Testing leaves the current tunnel and pairing code active. A blank token can reuse the saved credential only for the same server origin. If you change hosts, update the address on paired phones.

Open **Settings → Devices** to pair Gunther Mobile on local Wi-Fi or through a self-hosted VPS relay without a VPN. Enter the relay HTTPS URL and token (and an optional custom public phone URL when sharing port 443 via SNI) and choose **Save & connect**; Gunther persists the relay token in `service-settings.json`, reissues the gateway leaf certificate under the existing workspace CA with the public hostname SAN, binds the device-only HTTPS gateway to loopback, and supervises the Chisel reverse tunnel. Choose **Use local Wi-Fi** to clear the relay settings and return to local network binding. Generate a fresh pairing code after switching between local Wi-Fi and a remote relay so the phone receives the current address and pinned CA. [Self-hosted relay guide](../deploy/relay/README.md) · [Relay supervisor](../apps/backend/gunther/relay_tunnel.py)

## Developer

Turn on Keep how answers are made to keep new Ask traces. Select an answer and open Trace to see steps and provider calls, including prompts, replies, timing and available usage. The service keeps the 200 most recent traces. Trace copy produces JSON, which can include private source text.

**Clear saved traces** shows how many traces are stored and removes them after confirmation. The trace toggle controls future answers. If trace settings are unavailable, choose **Retry** to reload them.

Use **Filter logs** to narrow the displayed lines by message, level, logger or time. **Copy diagnostics** copies redacted JSON with service information and recent warnings. The log viewer also opens the local log folder.

Filter background jobs by state and inspect attempts or errors. Counts cover the entire queue and history. The list shows up to 50 recent jobs in the selected state, so you can find failures even after more recent successes. **Retry** requeues one failed job with a fresh attempt budget. [Developer API](../apps/backend/gunther/developer_api.py) · [Logs](OPERATIONS.md#data-and-logs)
