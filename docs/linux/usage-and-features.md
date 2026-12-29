[Overview](../../README.md) · [What's New](whats-new.md) · [Install & Build](install-and-build.md) · **Usage & Features** · [Fedora KDE Matrix](../../FEDORA_KDE.md)

# Usage, Voice, Modes & Privacy

## Floating Desktop GUI & Execution Modes

Launch the floating pill with `./Freefall-linux-x86_64.AppImage` (or from the KDE application menu after running `install-desktop.sh`).

| Mode | What it does | Screen access |
|---|---|---|
| **Dry-run** | Plans steps on your real screen and reports where it would act without clicking or typing | Selected screen or window |
| **Background (Private)** | Works inside a chosen app while keeping your pointer free; includes a searchable `.desktop`/Flatpak picker with `/proc` running badges | Single bound window |
| **Drive** | Full pointer and keyboard control via `RemoteDesktop` portal (requires explicit consent) | Selected screen or window |
| **Guide** | Explains steps and shows written answers without acting | Selected screen or window |
| **Fake** | Simulated desktop for offline testing with no API key | None |

Click the pill to expand the command popover, drag the pill edges to resize (`window_width`/`window_height` persist in `~/.config/freefall/config.toml`), and use the header **Check System** button for structured `doctor` diagnostics.

## Providers & API Keys

Open **Settings** from the popover (collapsible sections) to configure:

- **OpenRouter** (`OPENROUTER_API_KEY`) — planners, decision models, and `openrouter:openai/whisper-large-v3-turbo` STT.
- **Google AI Studio / Gemini** (`GEMINI_API_KEY`) — Gemini planner/Live models and `gemini:` STT.
- **OpenAI / Anthropic / Local Ollama** — any `vendor:model` string or OpenAI-compatible server.

Keys are stored locally in `~/.config/freefall/secrets.env` with `0600` file permissions and are never passed on command-line `argv`.

## Voice Input, Always-On Live & TTS

### Push-to-Talk & Always-On Live
- **Push-to-talk:** click the mic button (or press `Ctrl+Space` / `F8`, `Esc` cancels, 60 s cap). Captures 16 kHz mono PCM via `pw-record --raw` (`arecord -t raw` fallback) into a `0600` temp file that is deleted after transcription.
- **Always-On Live toggle:** keeps PipeWire audio streaming with adaptive energy VAD, early-speech buffering until `live.ready`, streaming action clauses, barge-in stop words, and echo-gated spoken replies.
- **Mid-flight steering:** speaking or typing while a task is running sends `input.steer` to update the active run without discarding previous progress.

### Supported STT & TTS Backends

| Direction | Options |
|---|---|
| **STT** | `openrouter:openai/whisper-large-v3-turbo` (default), `gemini:<model>`, `openai:<model>`, `openai-compatible:<model>`, `whisper-local` (loopback `127.0.0.1` only), `off` |
| **TTS** | Warm local **Piper** worker (`es_ES-sharvard-medium.onnx`, ~40–70 ms/sentence), `openai:gpt-4o-mini-tts`, `openai:tts-1`, `openai-compatible:kokoro`, `espeak`, `off` |

Use the header speaker button to mute/unmute spoken replies at any time. Audio cues play asynchronously via `pw-play --raw`.

## Local On-Device PII Redaction

Optional redaction runs **on-device via ONNX Runtime** right after screen capture and before frames enter the brain ring or reach any planner, decider, Live, or MCP model.

- **Models:** `rfdetr:v11` (standard) and `rfdetr:v38` (compact fp16 weights, ~57 MB, 512×512 fp32 input) from [`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor).
- **License:** weights are **not bundled** and are downloaded on demand with SHA-256 verification. Model weights carry **CC BY-NC 4.0** (non-commercial use only); RF-DETR architecture is Apache 2.0.
- **Protection:** covers 12 PII categories with irreversible solid opaque black `(0, 0, 0)` rectangles and is **fail-closed** when enabled (frames are blocked rather than sent unredacted if the model is missing, corrupted, or fails).

```bash
# Download and verify (or configure inside GUI Settings)
./Freefall-linux-x86_64.AppImage pii-model install rfdetr:v11
./Freefall-linux-x86_64.AppImage pii-model install rfdetr:v38

# Check readiness
./Freefall-linux-x86_64.AppImage pii-model status
./Freefall-linux-x86_64.AppImage doctor

# Enable redaction for a CLI run
FREEFALL_PII_REDACTION=on ./Freefall-linux-x86_64.AppImage --text "describe what is on screen"
```

## CLI Automation & MCP

### Real-time Linux Client Flags (`freefall-linux`)

| Flag | Purpose |
|---|---|
| `--events-json` | Stream flushed structured JSONL events to stdout (diagnostics stay on stderr) |
| `--confirm-stdin` | Interactive fail-closed `consent`, `confirm`, and `stop` replies on stdin |
| `--drive-consent` | Unlock Drive mode when paired with `--confirm-stdin` |
| `--stdin-tasks` | Persistent multi-turn session accepting `task`, `steer`, `cancel`, `quit`, and FIFO `"queue": true` |
| `--mode dry-run\|background\|drive\|guide` | Select execution mode (CLI defaults to `dry-run`) |
| `--private <app>` | Bind capture and input to a single window |
| `stop` | Write the stop file from any desktop or shortcut binding |

```bash
# Real screen capture in dry-run mode
export OPENROUTER_API_KEY=...
./Freefall-linux-x86_64.AppImage --text "describe what is on screen"

# Stop any running Freefall Linux session
./Freefall-linux-x86_64.AppImage stop
```

### MCP Server

Other agents (Claude Code, Codex, Cursor) can inspect the screen, start tasks, and send commands through the same safety gate using `freefall mcp` from a source checkout or bundled brain (`./Freefall-linux-x86_64.AppImage brain mcp`).
