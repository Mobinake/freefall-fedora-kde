[Overview](../../README.md) · **What's New** · [Install & Build](install-and-build.md) · [Usage & Features](usage-and-features.md) · [Fedora KDE Matrix](../../FEDORA_KDE.md)

# What's New vs Original Freefall

This page documents what [`Mobinake/freefall-fedora-kde`](https://github.com/Mobinake/freefall-fedora-kde) adds, fixes, and adapts compared to upstream [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall).

> **Upstream sync status:** based on `v0.3.1` with upstream `main` synced through commit `a85dec9` (including upstream task lists, `say.stream`/`say.partial`, `act-or-wait` settle logic, Wayland share-picker timeout/messages, and consent keepalive fixes).

## Side-by-Side Comparison

| Capability | Upstream `walidboulanouar/freefall` | This Linux Fork (`Mobinake/freefall-fedora-kde`) |
|---|---|---|
| Primary OS focus | macOS-first; Windows and Linux in preview | **Linux-first** (Wayland, PipeWire, KDE Plasma 6.8 on Fedora 45) |
| Desktop UI | macOS Swift app; CLI-only on Linux | Native **PySide6 floating pill GUI** with popover, cards, tray, and Settings |
| Screen capture (Wayland) | Basic portal + PipeWire preview | DMA-BUF `mapoffset`/bounds/`lseek` safety, `SPA_PARAM_Buffers` negotiation, stream-loss recovery, `Session::Closed` handling |
| Restore tokens & stopfile | Basic persistence | Hardened `restore::private_dir` symlink checks, unique `.tmp` writes, valid token preservation on unrelated errors |
| Brain platform defaults | Several macOS shortcuts/paths leak on Linux | `local_platform() == "linux"`, `px` / `ctrl+a`, guarded macOS paths, native Linux `freefall doctor` |
| Voice input (STT) | OpenAI / local Whisper | Adds **Google Gemini STT (`gemini:`)**, **OpenRouter Whisper (`openrouter:`)**, PipeWire `pw-record --raw` capture, and AMD mic warmup blanking |
| Voice output (TTS) | macOS local speech / OpenAI TTS | **Warm local Piper TTS** worker (~40–70 ms/sentence), `pw-play --raw`, chimes, cloud TTS options, header mute toggle |
| Live mode | Cloud realtime Live preview | **Always-On Live** hands-free PipeWire VAD, early-speech buffering, streaming action clauses, FIFO queueing, barge-in |
| Mid-flight control | Cancel-and-restart on new input | True **mid-flight steering** (`{"op":"steer"}` / `input.steer` / `task.steered`) without discarding prior task progress |
| App & URL launching | macOS-focused `open` | Native Linux `open` (`xdg-open` for URLs, `gtk-launch` / tokenized `Exec=` for `.desktop` apps) + Private mode app picker |
| On-device PII privacy | Password-manager masking (Mac/Win/X11) | Optional **local ONNX PII image redaction** (`screenpipe/pii-image-redactor`, 12 categories, opaque black boxes, fail-closed) |
| API key & settings UX | Manual env vars on Linux | Direct **OpenRouter + Google AI Studio (Gemini)** key fields in collapsible Settings, persisted in `0600` `~/.config/freefall/secrets.env` |
| Packaging | Standard preview AppImage | Standalone AppImage bundling CPython `3.12.16` + pinned ONNX Runtime (`[pii-redact]` extra) + multi-size icons |
| Sponsor promos | Upstream README includes sponsor banners | Removed |

## Detailed Changes by Area

### 1. Native Floating Desktop GUI (`clients/linux/gui/`)
- **Skydive-style translucent pill:** dark-glass floating buddy pill (`DropMark` SVG teardrop with live state indicators, glowing blue orb, 5-bar RMS waveform, and Private-mode lock badge), draggable and resizable (`PillResizeHandle` and `ResizeGripHandle`, size persisted in `~/.config/freefall/config.toml`).
- **Expanded popover & inline cards:** `Drive | Dry-run | Background | Guide | Fake` mode pills, built-in Guide card, detached inline **Approval Card** (click-only countdown confirmation), same-screen clamped **Answer Card**, and live status sub-chip (`Slow connection` badge).
- **Collapsible Settings dialog:** clean collapsible sections with dedicated **OpenRouter** and **Google AI Studio (Gemini)** API key inputs, STT/TTS selectors, PII model controls, and `0600` storage in `~/.config/freefall/secrets.env`.
- **Searchable installed apps picker:** live-filtering `.desktop` and Flatpak catalog (`apps_catalog.py`) with theme icons and `/proc` running indicators sorted running-first for Private mode.
- **Structured `Check System` diagnostics:** `doctor_parser.py` parses `freefall doctor` output into clear ok/warning/failure/optional rows without truncating messages.
- **System tray & rotating logs:** dynamic KDE `QSystemTrayIcon` (with voice prompt shortcut) and redacted rotating log at `~/.local/share/freefall/gui.log`.

### 2. Wayland, PipeWire & Portal Hardening (`clients/linux/src/`)
- **Stream-loss recovery (`pw.rs`, `portal_dbus.rs`):** tracks `StreamState::Error` and unexpected `Unconnected` states, exits `mainloop` immediately on synchronous connect failures, and attaches a PipeWire `core` error listener in `remote_nodes()`.
- **DMA-BUF safety (`pw.rs`, `portal.rs`):** page-aligns `mapoffset`, checks `spa_data.maxsize` relative to `mapoffset`, validates real `fd` size via `lseek(SEEK_END)` before `mmap` to prevent `SIGBUS`, uses `checked_*` arithmetic, and drops `ChunkFlags::CORRUPTED` frames.
- **`SPA_PARAM_Buffers` & format reset (`pw.rs`):** advertises `MemPtr | MemFd | DmaBuf` alongside `EnumFormat` and clears stale negotiated format state when reset.
- **Portal negotiation & registration (`portal.rs`, `portal_dbus.rs`):** queries `ScreenCast.AvailableCursorModes` before `SelectSources`, restricts `retry_without_cursor` strictly to cursor/invalid/unsupported errors (never cancels, timeouts, disconnects, or `PICKER_TIMED_OUT`), registers `org.freedesktop.host.portal.Registry` best-effort, and integrates upstream's `PICKER_TIMEOUT` and `require_remote_desktop`.
- **`GlobalShortcuts` `Session::Closed` (`portal_dbus.rs`):** listens via match rule created before `BindShortcuts` so both `Activated` and `Session::Closed` emit `Signal::Stop`.
- **Restore tokens & stopfile security (`restore.rs`, `stopfile.rs`):** preserves valid restore tokens on unrelated errors, uses unique `.tmp` suffixes, validates `symlink_metadata` before `0o700`, and restricts `stopfile::check` to regular files.
- **Native Linux `open` (`launcher.rs`):** advertises `"open"` capability; opens `http://`/`https://` URLs via direct `xdg-open` argv (no shell) and launches XDG/Flatpak `.desktop` apps via `gtk-launch` (or safe tokenized `Exec=`), enforcing Private mode and dry-run.

### 3. Voice, Always-On Live & Audio (`clients/linux/gui/`, `src/freefall/audio/`)
- **STT providers:** adds `gemini:<model>` (Google AI Studio inline WAV audio) and `openrouter:openai/whisper-large-v3-turbo` alongside `openai:`, `openai-compatible:`, and loopback-only `whisper-local`.
- **Always-On Live VAD:** streams continuous raw PCM via `pw-record --raw` (fixing Sun `.au` distortion) with adaptive energy VAD, early-speech buffering until `live.ready`, `StreamingActionExtractor` clause dispatch, persistent HTTP/HTTPS keep-alive pooling (fixing `addinfourl.msg` error), AMD Ryzen mic warmup blanking, and echo-gated barge-in stop words.
- **Warm local Piper TTS (`tts_engine.py`):** persistent local worker (~40–70 ms/sentence) using `pw-play --raw` (`aplay -t raw` fallback), plus optional cloud/HTTP backends (`openai:`, `openai-compatible:kokoro`, `espeak`, `off`) and non-blocking PipeWire chimes (`sound_cues.py`).

### 4. Local On-Device PII Image Redaction (`[pii-redact]`)
- Intercepts frames **after screen capture and before model dispatch** (capture → local PII redaction → planner / decider / Live / MCP).
- Uses [`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor) (`rfdetr:v11` / `rfdetr:v38`) via ONNX Runtime bundled in the AppImage.
- Draws irreversible solid black `(0, 0, 0)` boxes across 12 PII categories with **fail-closed** enforcement when enabled.
- Weights are downloaded on demand with SHA-256 verification (never bundled; **CC BY-NC 4.0** non-commercial license).

### 5. Brain, Core Client & Protocol Fixes
- **Mid-flight steering (`loop.py`, `server/session.py`, `clients/core/`):** wire messages `input.steer` / `task.steered` wake waits immediately via `Brain.steer()`, racing upstream's `act-or-wait` settle logic cleanly without `asyncio.wait_for`.
- **Replan livelock & duplicate-open guards (`loop.py`):** prevents runaway replanning loops and repeated `open` launches of both apps and URLs across consecutive turns (`OPEN_GUARD_TURNS=2`, `MAX_SAME_OPEN_PER_TASK=2`), cleared automatically on live `steer`.
- **Scroll burst stale-target fix (`server/session.py`):** eliminates `stale_target` and `no_frame_mapping` errors during rapid scroll bursts.
- **`press return` prompt & safety gate (`prompt.py`, `safety/gate.py`, `atspi_dbus.rs`, `ax.rs`):** instructs models to emit `press return` instead of raw newlines inside `type`, avoids logging unknown-focus `Return` as sent messages, and preserves fail-closed confirmations for sensitive fields/actions.
- **Persistent client automation (`clients/core/`, `clients/linux/`):** `--events-json`, fail-closed `--confirm-stdin` (with keepalive polling during consent waits), `--drive-consent` (requires `--confirm-stdin`), `--stdin-tasks` with FIFO `"queue": true`, and adaptive `250 ms` / `500 ms` frame cadence.
- **Native Linux CLI & `doctor`:** `local_platform() == "linux"`, `ss -tlnp` on `EADDRINUSE`, Wayland/PipeWire/portal/AT-SPI/PII checks with zero macOS Quartz/`defaults` calls.

### 6. Packaging & Desktop Integration
- `clients/linux/packaging/AppRun`: launches the PySide6 GUI by default when run with no args in a desktop session, adds `doctor` and `pii-model` subcommands, guards closed stdin fd 0 under `set -eu`, and preserves upstream's `wait_for_default_endpoint`.
- `clients/linux/packaging/install-desktop.sh`: installs `~/.local/share/applications/ai.freefall.app.desktop`, SVG + `32..512` PNG hicolor icons, and refreshes KDE `kbuildsycoca6` caches across installed locales so KWin binds `Meta+Esc` natively.
- Standalone AppImage bundles CPython `3.12.16` and pinned ONNX Runtime (`[pii-redact]`).
