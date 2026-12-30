# Settings

Use Settings to configure providers, app behavior and diagnostics. The installed desktop stores model and service settings in its private config directory. The backend also accepts `SERVICE_SETTINGS_FILE` and environment defaults. Saved values take precedence. A successful save writes the file before applying changes to the running service.

## Models and services

Add a provider with its address, key, protocol (`Auto`, `Responses`, `Messages`, or `Chat`), and model IDs. Fetch models where the provider supports it, or enter an ID directly. Choose the model's vision and thinking capabilities and test the connection (including synthetic tool-calling protocol probing for compatible servers). Official OpenAI and Anthropic origins automatically select native `Responses` and `Messages`; custom base URLs default to `Chat` unless explicitly configured or verified by probing. Changing a keyed provider's server origin clears the inherited saved key so credentials are never forwarded to another host. Provider presets and defaults live in the registry. [Model registry](../apps/backend/gunther/model_registry.py)

| Job | Use |
| --- | --- |
| Analysis | Capture analysis, structure review, summaries, topic overviews and async Conversation Briefs |
| Ask | Answers and research turns |
| Outputs | Studio builds and work on saved reports and decks |
| Photos | Image-aware capture summaries |

Ask shows a missing model or key when it has no usable choice. Outputs resolves its own model and fallback. Ask conversations can switch model and effort. Gunther records the model for each answer and replays reasoning only where the chosen model's protocol needs it (encrypted items on Responses, signed thinking blocks on Messages, full-history `reasoning_content` on DeepSeek/Kimi K3/reasoners, and turn-scoped replay on GLM/Qwen). The common effort scale runs from Off through Max. The gateway adapts it to the provider and reports the effort used. [Model gateway](../apps/backend/gunther/llm.py) · [Effort profiles](../apps/backend/gunther/model_profiles.py)

Services configures Tavily web search and capture summaries, including whether summaries may use photos. Test connection checks the current form values. Provider and service keys stay in the private settings file. The UI sees masked state. Paired phones can list allowed models and use their roles. Provider edits and diagnostics require desktop ownership.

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

## Transcription

Add a SenseVoice, Qwen, OpenAI or compatible transcription provider. Choose a model and language for Recording and Dictation independently. SenseVoice uses a configured local service. Qwen can use a live WebSocket task or the short-audio request supported by its selected provider. Compatible HTTP providers receive audio pieces. Desktop live dictation requests streaming for its own session.

Optionally save **Vocabulary & terms** (up to 60 terms, 80 characters each) alongside your transcription jobs. Gunther passes only your saved terms and recording title to providers that support context hints (Qwen and OpenAI-compatible servers, never SenseVoice) and never feeds raw prior machine transcript back into ASR. Under Recording, **Check each minute again** defaults to off so committed live text stays stable unless you explicitly opt in. [Transcription registry](../apps/backend/gunther/speech_registry.py) · [Live transcript](CAPTURE.md#live-transcript-v2)

## Read aloud

Use Listen below an Ask answer or turn on automatic reading for new answers. Configure the Answers speech job, provider, model and voice. The narrator prepares a spoken script from the answer. Playback starts from the first available speech part, and the app can show the script and reuse a completed clip. Missing configuration or a synthesis failure appears in the player. Settings offers voice samples and a cache clear control. A replaced or failed sample releases its audio URL, and leaving the sample view releases the remaining URL. [Speech routes](../apps/backend/gunther/tts_api.py)

## Usage

Usage shows requests and reported input, cached, output and reasoning tokens by local day, provider/model and job. Pick Today, 7 days, 30 days or All, inspect recent requests or clear the history. The service records requests through the shared model gateway. Providers that omit token counts leave those fields unavailable. Studio shares a stable material prefix, puts the task after it and warms the prefix before running parallel requests. [Usage API](../apps/backend/gunther/usage_api.py) · [Studio requests](../apps/backend/gunther/studio/requests.py)

## Devices

Open **Settings → Devices** to pair Gunther Mobile on local Wi-Fi or through a self-hosted VPS relay without a VPN. Enter the relay HTTPS URL and token (and an optional custom public phone URL when sharing port 443 via SNI) and choose **Save & connect**; Gunther persists the relay token in `service-settings.json`, reissues the gateway leaf certificate under the existing workspace CA with the public hostname SAN, binds the device-only HTTPS gateway to loopback, and supervises the Chisel reverse tunnel. Choose **Use local Wi-Fi** to clear the relay settings and return to local network binding. Generate a fresh pairing code after switching between local Wi-Fi and a remote relay so the phone receives the current address and pinned CA. [Self-hosted relay guide](../deploy/relay/README.md) · [Relay supervisor](../apps/backend/gunther/relay_tunnel.py)

## Developer

Turn on Keep how answers are made to keep new Ask traces. Select an answer and open Trace to see steps and provider calls, including prompts, replies, timing and available usage. The service keeps the 200 most recent traces. Trace copy produces JSON, which can include private source text.

Logs shows the recent backend log lines and can reveal the log folder. Background jobs shows status, attempts and errors for queued work. These views are desktop owner tools. [Developer API](../apps/backend/gunther/developer_api.py) · [Log files](OPERATIONS.md#data-and-logs)
