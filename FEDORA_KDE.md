[Overview](README.md) · [What's New](docs/linux/whats-new.md) · [Install & Build](docs/linux/install-and-build.md) · [Usage & Features](docs/linux/usage-and-features.md) · **Fedora KDE Matrix**

# Freefall for Fedora KDE Plasma (Wayland)

> **Community fork of [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall)** (MIT License).
> For official releases and upstream docs, always refer to [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) and [`freefall.run`](https://freefall.run).

This fork provides a working **Freefall** build (Rust Linux client `freefall-linux` + bundled Python brain via `AppImage`) tuned and hardened for **Fedora Linux 45 (KDE Plasma Desktop Edition)** with Wayland, PipeWire, and `xdg-desktop-portal-kde`.

## Fork Overview vs Upstream (`walidboulanouar/freefall`)

| Area | Upstream (`walidboulanouar/freefall`) | This Fork (`Mobinake/freefall-fedora-kde`) |
|---|---|---|
| Primary target | macOS-first; Windows and Linux in preview | Tuned and hardened for **Fedora 45, KDE Plasma 6.8, Wayland, PipeWire 1.6, `xdg-desktop-portal-kde`** |
| Linux capture & portals | Basic Linux preview path | DMA-BUF `mapoffset`/bounds safety, `SPA_PARAM_Buffers` negotiation, stream-loss recovery, `Session::Closed` handling, restore-token and symlink hardening |
| Brain platform behavior | Defaults Linux to several macOS shortcuts/prompts | `local_platform()` returns `"linux"`, `px` / `ctrl+a` shortcuts, macOS-only paths guarded, native Linux `freefall doctor` |
| Packaging | Standard preview Linux AppImage | `build-appimage.sh` + `AppRun` bundling standalone CPython `3.12.16` and pinned ONNX Runtime (`[pii-redact]` extra) |
| Sponsor promo | Includes third-party sponsor banner | Removed |

### Extra Features Included in This Fork

- **Local on-device PII image redaction ([`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor)):** ONNX Runtime redaction between screen capture and model dispatch (solid opaque black `(0, 0, 0)` boxes across 12 categories, fail-closed when enabled, SHA-256 verified on-demand download, `freefall doctor` check, CC BY-NC 4.0 weights not bundled).
- **Native floating PySide6 desktop GUI (`clients/linux/gui/`):** dark-glass buddy pill, command popover, `Dry-run | Background | Guide | Fake` mode pills, click-only confirmation countdown pill, consent banner, `0600` secrets storage, and KDE system tray.
- **Built-in voice input & OpenRouter / local Whisper STT:** `pw-record` / `arecord` capture, `openrouter:openai/whisper-large-v3-turbo`, `openai:`, `openai-compatible:`, and loopback-only `whisper-local`.
- **Searchable installed applications picker:** live-filtering `.desktop` and Flatpak picker with theme icons and `/proc` running indicators for Private mode.
- **Official icon, KDE desktop launcher & native `Meta+Esc` GlobalShortcuts:** `freefall.svg` + `ai.freefall.app.desktop` for KWin.
- **Real-time `--events-json` & fail-closed `--confirm-stdin`:** structured JSONL events and interactive confirmation/consent control in `freefall-linux`.
- **Native Linux `freefall doctor`:** checks Wayland/X11, PipeWire, `xdg-desktop-portal-kde`, AT-SPI, and local PII redaction readiness.
- **KDE / Polkit `ADOPT_NEVER` & Wayland password-manager blackout:** refuses click-triggered adoption into KDE privilege, keyring, pinentry, and portal windows (`polkit-kde-authentication-agent-1`, `kwalletd6`, `kwalletmanager5`, `pinentry-*`, `xdg-desktop-portal-kde`) and blacks out visible password-manager windows in full-screen Wayland frames via `kwin_windows`.

## KDE Plasma Security & Capture Exclusion

### Privilege Dialogs & Wayland Password-Manager Blackout
- `ADOPT_NEVER` (`src/freefall/brain/loop.py`) blocks click-triggered focus adoption without prompting on `polkit-kde-authentication-agent-1`, `org.kde.polkit-kde-authentication-agent-1`, `kwalletd6`, `kwalletmanager5`, `pinentry-qt`, `pinentry-gtk-2`, `pinentry-gnome3`, and `xdg-desktop-portal-kde`.
- In full-screen Wayland capture (`PortalCapture` + `clients/linux/src/kwin_windows.rs`), visible password-manager windows (`1Password`, `Bitwarden`, `KeePassXC`, `kwalletmanager5`, `kwalletd6`, etc.) are queried best-effort via `org.kde.KWin /Scripting` (or `kdotool` fallback, <= 150 ms budget, 250 ms cache) and painted solid `(0, 0, 0)` black before JPEG encoding.

### KWin `excludeFromCapture` Rule for `wmclass=ai.freefall.app`
To prevent Freefall's own floating pill (`wmclass=ai.freefall.app`) from appearing in `ScreenCast` frames sent to the VLM, configure a KWin window rule in **System Settings → Window Management → Window Rules → Add New...**:

- **Window class (`wmclass`):** Exact Match `ai.freefall.app`
- **Property → Exclude from capture:** `Force` → `Yes`

Equivalent `~/.config/kwinrulesrc` rule snippet (for a dedicated rule group, updating `[General] rules=` / `count=`):

```ini
Description=Freefall Exclude From Capture
wmclass=ai.freefall.app
wmclassmatch=1
excludefromcapture=true
excludefromcapturerule=2
```

Reload KWin rules after editing:

```bash
gdbus call --session --dest org.kde.KWin --object-path /KWin --method org.kde.KWin.reconfigure
```

## Tested Environment (Exact Components)

- **OS:** Fedora Linux 45 (KDE Plasma Desktop Edition)
- **Kernel / Architecture:** Linux `7.3.10-300.fc45.x86_64`, `x86_64`
- **GPUs:** AMD Radeon RX 6600/6600 XT/6600M (Navi 23) + AMD Radeon 740M/760M/780M (Phoenix1)
- **Session / Desktop:** Wayland (`plasma.desktop`), KDE Plasma (`plasma-workspace` `6.8.4-2.fc45`), KWin (`kwin` `6.8.4-3.fc45`)
- **Portals:** `xdg-desktop-portal` `1.22.2-1.fc45`, `xdg-desktop-portal-kde` `6.8.4-2.fc45`, `xdg-desktop-portal-gtk` `1.15.3-6.fc45`
  - `ScreenCast` v6 (`AvailableSourceTypes=7`, `AvailableCursorModes=7`), `RemoteDesktop` v2 (`AvailableDeviceTypes=7`), `GlobalShortcuts` v2, `InputCapture` v2, `Clipboard` v1
- **PipeWire / WirePlumber:** `pipewire` `1.6.12-1.fc45`, `pipewire-libs` `1.6.12-1.fc45`, `wireplumber` `0.5.19-1.fc45`
- **Accessibility / D-Bus / Runtime:** `at-spi2-core` `2.62.2-1.fc45`, `dbus-daemon` `1.16.6-1.fc45`, `glibc` `2.44-1.fc45`, `fuse3-libs` `3.18.3-1.fc45`
- **MAC:** SELinux `Enforcing`

## What This Fork Fixes

Based on upstream `main` (`a85dec9`):

### Linux Client (`freefall-linux`) & AppImage Packaging
1. **Post-startup & startup PipeWire stream loss (`pw.rs`, `portal_dbus.rs`):** Records `StreamState::Error` and unexpected `StreamState::Unconnected` after `Connecting`/`Paused`/`Streaming` (ignoring intentional `Drop`), calls `mainloop.quit()` guarded by `should_quit` so synchronous failures during `stream.connect()` exit immediately, and attaches a PipeWire `core` error listener in `remote_nodes()`.
2. **DMA-BUF `mapoffset` & bounds safety (`pw.rs`, `portal.rs`):** Aligns `mapoffset` to `_SC_PAGESIZE`, validates `spa_data.maxsize` relative to `mapoffset`, checks actual `fd` length with `lseek(SEEK_END)` before `mmap` to prevent `SIGBUS`, uses `checked_*` arithmetic for frame size/slice bounds, and drops frames flagged `ChunkFlags::CORRUPTED`.
3. **`SPA_PARAM_Buffers` negotiation (`pw.rs`):** Advertises `SPA_DATA_MemPtr | SPA_DATA_MemFd | SPA_DATA_DmaBuf` alongside `EnumFormat` in `stream.connect()`.
4. **Stale negotiated format & timeout diagnostics (`pw.rs`, `portal.rs`):** Resets `Negotiated` state when `Format` is cleared or unparseable, and appends the last pre-first-frame drop reason to the 5 s timeout message.
5. **Portal cursor negotiation & registration (`portal.rs`, `portal_dbus.rs`):** Reads `ScreenCast.AvailableCursorModes` before `SelectSources`, restricts `retry_without_cursor` strictly to cursor/invalid/unsupported errors (never cancels, timeouts, disconnects, or generic `"unknown error"`), and calls `org.freedesktop.host.portal.Registry.Register` best-effort in `Portal::connect()`.
6. **`GlobalShortcuts` `Session::Closed` handling (`portal_dbus.rs`):** Listens via `MessageIterator::for_match_rule` created before `BindShortcuts` so both `Session::Closed` and `Activated` emit `Signal::Stop`.
7. **Restore tokens & symlink hardening (`restore.rs`, `stopfile.rs`, `portal_dbus.rs`):** Preserves valid `restore_token` files on unrelated errors, adds unique `.tmp` suffixes, shares `restore::private_dir` with `stopfile.rs` (`symlink_metadata` before `0o700`), and restricts `stopfile::check` to regular files.
8. **AppImage UX & safety (`AppRun`, `freefall.desktop`, `build-appimage.sh`):** Guards `AppRun` stdin duplication against closed fd 0 under `set -eu`, adds `Freefall.AppImage doctor`, sets `Exec=freefall-linux`, and packages the desktop entry as `ai.freefall.app.desktop` matching `DEFAULT_APP_ID`.

### Floating Desktop GUI (PySide6 / Qt 6)
9. **Native floating buddy pill & expanded popover (`clients/linux/gui/`):** Translucent dark-glass floating pill (`DropMark` SVG teardrop with live state glyphs: `idle`, `connecting`, `listening`, `thinking`, `working`, `waiting`, `paused`, `done`, `error`, plus Private-mode lock badge), draggable and always-on-top via XWayland (`xcb`, `--wayland` override), expanded `480px` command popover, `Drive | Dry-run | Background | Guide | Fake` mode pills with a built-in quick-start Guide card, click-only `ConfirmPill` countdown ring, prominent consent/confirm UX, selectable plain-text answer/error card, structured `Check System` diagnostics (`doctor_parser.py` distinguishing ok, warning, failure, and muted optional items without truncating rows), persistent rotating redacted GUI log (`~/.local/share/freefall/gui.log`), `Settings` dialog storing API keys in `0600` `~/.config/freefall/secrets.env` (never on argv), and dynamic KDE system tray (`QSystemTrayIcon`).
10. **Official brand icon & multi-size PNGs (`clients/linux/packaging/freefall.svg`, `icons.py`, `build-appimage.sh`, `install-desktop.sh`):** 256×256 SVG matching `app/scripts/make_icon.swift` (midnight squircle, warm `#FF6233` ambient glow, official `DropShape` canopy gradient & tilted specular highlight), packaged with `32..512` raster PNGs alongside `scalable/apps/freefall.svg`, `freefall.svg`, and `.DirIcon`, plus `StartupWMClass=ai.freefall.app` and `Keywords=ai;agent;voice;automation;skydive;live;` in `freefall.desktop`.
11. **Fast voice input & Always-On Live mode (`voice_stt.py`, `live_voice.py`, `config_store.py`, `freefall_gui.py`):** Push-to-talk Mic button next to the prompt box (`Ctrl+Space` / `F8`, `Esc` cancels, 60 s cap, tray `"Voice Prompt (Mic)"` action) capturing 16 kHz mono WAV via `pw-record --raw` (PipeWire native, `arecord -t raw` fallback) into a `0600` temp file (always unlinked after transcription/cancel). Dedicated Always-On Live hands-free toggle beside the mic streams continuous raw PipeWire PCM (`pw-record --raw`, fixing Sun `.au` header distortion) with adaptive energy VAD (`silence_frames=13`, `onset_frames=2`, `min_speech_frames=7`, `min_speech_rms=0.012`), instant mic startup with early speech buffering until `live.ready`, mid-utterance interim snapshots with `StreamingActionExtractor` clause dispatch, persistent HTTP/HTTPS keep-alive STT pooling (default `openrouter:openai/whisper-large-v3-turbo`), barge-in stop words, and echo-gated spoken feedback. Also supports `openai:`, `openai-compatible:`, loopback-only `whisper-local`, and `off`.
12. **Searchable installed apps picker (`apps_catalog.py`, `freefall_gui.py`):** Clicking/focusing the Background mode `Private app` field (or chevron button) opens a dark-glass live-filtering dropdown of installed `.desktop` and Flatpak applications with theme icons, binary match tokens, localized names, and `/proc` running badges (sorted running-first).
13. **Real-time JSONL events, Drive consent & persistent Live sessions (`clients/core/src/{runner,session}.rs`, `clients/linux/src/lib.rs`):** Optional `--events-json` (flushed JSONL events on stdout, diagnostics on stderr), `--confirm-stdin` (fail-closed `consent`, `confirm`, `stop` replies), explicit `--drive-consent` (requires `--confirm-stdin`) to unlock Drive mode safely while keeping headless CLI refusal intact, and persistent multi-turn `--stdin-tasks` sessions (`task`, `cancel`, `quit`, `live.ready`, `turn.done`) with optional FIFO `"queue": true` queueing (emitting `task.queued`) so mid-speech clauses run back-to-back while default requests interrupt and `cancel` clears the queue. Also surfaces `BrainEvent::Error` (`task`, `timeout`, API errors) immediately and returns non-zero instead of silently exiting `0`.
14. **Resizable floating window (`freefall_gui.py`, `icons.py`, `config_store.py`):** Adds a bottom-right diagonal `ResizeGripHandle` (`SizeFDiagCursor`) for smooth floating popover resizing and `PillResizeHandle` for horizontal pill width resizing without conflicting with drag-to-move. Layouts reflow responsively and persist `window_width` / `window_height` in `~/.config/freefall/config.toml` (clamped to screen `availableGeometry` on restore).
15. **Warm local Piper & cheap cloud TTS (`tts_engine.py`, `live_voice.py`, `config_store.py`, `freefall_gui.py`):** Fixes `pw-play` missing `--raw` flag (`pw-play --raw --format=s16 --rate=... --channels=1 -`, `aplay -t raw` fallback). Adds `TtsSpeaker` with a persistent warm local Piper worker (`es_ES-sharvard-medium.onnx`, sanitized host venv env, ~40–70 ms warm sentence synthesis, sentence-by-sentence streaming) plus optional cloud/HTTP backends (`openai:gpt-4o-mini-tts`, `openai:tts-1`, `openai-compatible:kokoro`, `espeak`, `off`), configured via `tts`, `tts_enabled`, and `tts_rate` in `config.toml` and `SettingsDialog`. Active across all modes with a header Speaker mute/unmute toggle.
16. **KDE menu launcher & `GlobalShortcuts` (`clients/linux/packaging/install-desktop.sh`):** Idempotent user-space installer writing `~/.local/share/applications/ai.freefall.app.desktop` (`AppRun gui`, `StartupWMClass=ai.freefall.app`), installing SVG + `32..512` raster PNG icons into hicolor, removing stale `~/.cache/icon-cache.kcache`, and refreshing `gtk-update-icon-cache`, `update-desktop-database`, and `kbuildsycoca6 --noincremental` across detected `ksycoca6_*` locales so KDE Plasma shows the icon immediately and KWin binds `Meta+Esc` natively.
17. **Skydive-grade floating pill, mid-flight steering & native Linux `open`:**
    - **Native Linux `open "App"/URL` (`clients/linux/src/launcher.rs`, `clients/core/src/{backend,session}.rs`):** Advertises `"open"` capability on Linux; opens `http://`/`https://` URLs via direct `xdg-open` argv (no shell) and discovers XDG/Flatpak `.desktop` apps via `gtk-launch` (or safe tokenized `Exec=`), strictly honoring Private mode and dry-run.
    - **True mid-flight steering (`src/freefall/brain/loop.py`, `src/freefall/server/session.py`, `clients/core/src/{runner,session}.rs`):** Wire contract `{"op":"steer","text":"..."}` / `input.steer` / `task.steered` wakes active waits and injects live updates via `Brain.steer()` without cancelling prior task progress; starts a new task seamlessly when idle.
    - **Adaptive live frames & multi-step capacity (`clients/core/src/runner.rs`, `src/freefall/brain/loop.py`):** Captures at `250 ms` bursts during/after actions and `500 ms` during quiet waits with frame-hash dedup; live/drive runs allow `max_turns=24` and `max_seconds=300.0` across a warm persistent Drive session.
    - **STT fix, AMD mic warmup & PipeWire chimes (`voice_stt.py`, `live_voice.py`, `sound_cues.py`):** Fixes `_KeepAliveMixin._pool_open()` missing `.msg`/reason on `addinfourl` (which crashed `urllib`'s `HTTPErrorProcessor` even on HTTP 200 OK), adds startup warmup blanking for AMD Ryzen `pw-record --raw` wake transients, and plays non-blocking PCM16 chimes via `pw-play --raw` coordinated with echo suppression. Defensive exception guards prevent stuck STT worker state.
    - **Skydive pill UX & Wayland `GlobalShortcuts` (`freefall_gui.py`, `global_hotkey.py`):** Compact idle `"Control computer"` / active `"Talk or type"` pill, glowing blue orb, 5-bar RMS waveform, live status sub-chip with amber `"Slow connection"` badge, auto-collapse on Drive act, detached inline Approval Card (click-only `Approve`), same-screen clamped Answer Card, and `org.freedesktop.portal.GlobalShortcuts` (`Ctrl+Space`) via `gi.repository.Gio` GDBus with safe fallback when unavailable.
    - **Smart Linux `press return` safety gate (`src/freefall/safety/gate.py`, `src/freefall/brain/loop.py`, `clients/linux/src/{atspi_dbus,ax}.rs`):** Avoids recording generic unknown-focus `Return` presses as sent messages and lets Jev-approved non-messaging navigation `Return` through while preserving fail-closed confirmations for password, payment, email/messaging, duplicate-send, destructive, quit/close, terminal/sudo, and high-risk actions.

### Python Brain & CLI
18. **`local_platform()` returns `"linux"` (`platforms.py`):** Stops defaulting Linux to macOS shortcuts, safety rules, and prompts.
19. **Native Linux `freefall doctor` (`cli.py`):** Checks `WAYLAND_DISPLAY`/`DISPLAY`, `libpipewire-0.3.so.0`, `xdg-desktop-portal` + KDE backend, AT-SPI/D-Bus, and local PII redaction readiness without importing Quartz, calling `/usr/bin/defaults`, or printing `x-apple.systempreferences:` links.
20. **Linux guards, shortcuts & conversational `say`-only replies (`cli.py`, `brain/prompt.py`, `live/agent.py`, `providers/gemini_computer_use.py`, `point/wire.py`):** Uses `px` units and `ctrl+a` on Linux, rejects `freefall run --live` immediately before prompting (pointing to `freefall-linux` / AppImage), guards `bench live`, reports `ss -tlnp` on Linux `EADDRINUSE`, and instructs `SYSTEM_PROMPT` to answer greetings/conversational speech with `say "..."` only (no `done`) so voice replies complete cleanly without `unverified` failures.
21. **Local on-device PII image redaction (`pii-redact`):** Runs [`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor) locally via ONNX Runtime after screen capture and before frames enter the brain ring or reach any planner, decider, Live, or MCP model. `build-appimage.sh` bundles the `[pii-redact]` extra (`onnxruntime` + `numpy`) alongside `pillow==13.0.0` (already in base dependencies) inside the standalone CPython `3.12.16` AppImage.
22. **Direct Live Multimodal audio+video bridge & bounded `AtspiActiveWindow` (`ax.rs`, `runner.rs`, `session.rs`, `voice_controller.py`):**
    - **`voice_engine` selector (`"byok_planner"` default | `"live_multimodal"`) + `live_provider`:** When `live_multimodal` is selected in `SettingsDialog`, `VoiceController` resamples captured PipeWire AEC audio (`16 kHz`/`48 kHz` -> `24 kHz` mono PCM16) and streams `audio.chunk` -> `MediaKind::AudioIn` directly to the brain's `LiveAgent` alongside adaptive screen frames, while `Client::pump()` decodes incoming `MediaKind::VoiceOut` frames into `voice.out` events played over `pw-play --raw --format=s16 --rate=24000 --channels=1 -`.
    - **Bounded `AtspiActiveWindow` in full-screen Drive mode (`<= 40 ms`):** Replaces `AtspiFocusOnly` in Linux full-screen Drive (`ax_backend`), reading up to 80 visible interactive elements of the active foreground window (excluding Freefall's own PID via `std::process::id()`) using `Cache.GetItems` within a hard `<= 40 ms` budget (`None` on timeout/error without stalling frames), preserving fail-closed `focused_is_password` / `focused_element` checks and refusing `#N` element mutations (`no_target_app`).

### Voice Pipeline Latency Comparison (`BYOK Planner` vs `Live Multimodal`)

| Pipeline Stage | `BYOK Planner` (STT + Planner + TTS) | `Live Multimodal` (Direct Audio+Video) | Measurement Status |
|---|---|---|---|
| Mic capture + VAD end-of-speech | ~144–390 ms (`ten-vad` 9x16 ms / energy 13x30 ms) | Streaming continuous 24 kHz PCM16 (`audio.chunk` -> `MediaKind::AudioIn`, no local STT wait) | **Offline / architectural** |
| Speech transcription (STT) | ~250–800 ms (Whisper HTTP / Gemini Live STT) + 220–900 ms coalescer | 0 ms local STT (native audio in realtime model session) | **Offline / architectural** |
| First action / voice-out dispatch | ~900–2500 ms (PII + VLM planner + Decider) | Direct `LiveAgent` tool call / `VoiceOut` stream (no local STT/coalescer hop) | **Live end-to-end pending** (requires live Gemini Live / OpenAI Realtime key on host) |
| Full-screen Drive AX table overhead | 0 elements (`AtspiFocusOnly`) -> extra `no_table_commit_asks` checks | Up to 80 interactive elements (`AtspiActiveWindow`, hard `<= 40 ms` budget via `Cache.GetItems`) | **Offline / synthetic verified** (`AtspiActiveWindow` unit-tested `<= 40 ms` abort; live KDE desktop latency pending) |

## Local On-Device PII Redaction

- **Models:** `rfdetr:v11` and `rfdetr:v38` from [`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor) (downloaded on demand with SHA-256 verification; never bundled).
- **License:** model weights carry **CC BY-NC 4.0** (non-commercial use only); RF-DETR base architecture is Apache 2.0.
- **Redaction behavior:** covers 12 PII categories with irreversible solid opaque black rectangles (`(0, 0, 0)`), runs strictly on-device with zero cloud calls, and is **fail-closed** when enabled (frames are blocked rather than sent unredacted if the model is missing, corrupted, or fails to run).
- **Setup & diagnostics:**

```bash
# Download and verify the model (or configure it from GUI Settings)
./.scratch/appimage/Freefall-x86_64.AppImage pii-model install rfdetr:v11
# Compact fp16-weights variant (~57 MB, 512x512 fp32 input)
./.scratch/appimage/Freefall-x86_64.AppImage pii-model install rfdetr:v38

# Check status and readiness (also reported by doctor)
./.scratch/appimage/Freefall-x86_64.AppImage pii-model status
./.scratch/appimage/Freefall-x86_64.AppImage doctor

# Enable redaction for a run
FREEFALL_PII_REDACTION=on ./.scratch/appimage/Freefall-x86_64.AppImage --text "describe what is on screen"
```

> The minimal, zero-overlap subset of fixes (items 1 partial + 7) is kept separately on branch [`fix/wayland-restore-stopfile-stream-loss`](https://github.com/Mobinake/freefall-fedora-kde/tree/fix/wayland-restore-stopfile-stream-loss) for upstream PR [`#2960`](https://github.com/walidboulanouar/freefall/pull/2960).

## Quick Start (Fedora 45 KDE Plasma)

### Native Fedora 45 RPM / COPR Packaging

Build native `.rpm` and self-contained `.src.rpm` packages cleanly inside a `fedora:45` container (no host `/usr/` or user config changes; outputs under `.scratch/rpm/`):

```bash
./clients/linux/packaging/rpm/build-rpm.sh
```

The RPM (`clients/linux/packaging/rpm/freefall-fedora-kde.spec`) compiles `freefall-linux` with `--locked --release --features pipewire` (including `eis`), installs `/usr/bin/freefall-linux`, `/usr/bin/freefall-gui`, `/usr/share/applications/ai.freefall.app.desktop` (`Exec=/usr/bin/freefall-gui`), hicolor icons (`32..512` + `scalable/apps/freefall.svg`), `/usr/share/freefall/pipewire/freefall-aec.conf`, the `freefall` Python package, and the PySide6 GUI modules, and declares native Fedora runtime dependencies (`pipewire-libs`, `xdg-desktop-portal-kde`, `at-spi2-core`, `qt6-qtwayland`, `layer-shell-qt`, `python3-pyside6`, `wl-clipboard`).

```bash
# Install the built RPM on Fedora 45
sudo dnf install ./.scratch/rpm/freefall-fedora-kde-*.x86_64.rpm

# Optional: copy the PipeWire WebRTC AEC template to your user PipeWire config
mkdir -p ~/.config/pipewire/pipewire.conf.d
cp /usr/share/freefall/pipewire/freefall-aec.conf ~/.config/pipewire/pipewire.conf.d/
systemctl --user restart pipewire
```

For Fedora COPR or mock rebuilds, the generated `.src.rpm` bundles vendored Cargo crates (`--with vendor`, enabled by default) for offline builds; pass `--no-vendor` to `build-rpm.sh` (or `--without vendor` to `rpmbuild`) when building with network access.

`build-appimage.sh` remains available as the portable secondary artifact.

### Runtime package (AppImage)

```bash
sudo dnf install pipewire-libs xdg-desktop-portal-kde at-spi2-core
```

(`fuse3-libs` ships with Fedora 45 Desktop and runs the static type2 AppImage runtime directly.)

### Build `Freefall-x86_64.AppImage` in Docker (no Rust or `-devel` packages needed on host)

Mount the repo at `/freefall-src` (avoid `/work` or `/root`, which match literal substrings like `actions/workflows/ci.yml` in the strict path-leak check):

```bash
docker run --rm --security-opt label=disable \
  -v "$PWD":/freefall-src \
  -e HOME=/freefall-builder-home \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  rust:1.98.1-slim sh -eu -c '
    mkdir -p "$HOME"
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      pkg-config libpipewire-0.3-dev clang libclang-dev curl ca-certificates file librsvg2-bin >/dev/null
    /freefall-src/clients/linux/packaging/build-appimage.sh
    chown -R "$HOST_UID:$HOST_GID" /freefall-src/.scratch/appimage
  '
```

Output: `.scratch/appimage/Freefall-x86_64.AppImage` (~109 MB, zstd-compressed, bundled CPython `3.12.16` + `freefall-linux` with `--features pipewire` + `[pii-redact]` ONNX Runtime).

### Run on Fedora 45

```bash
# Install desktop launcher + multi-size PNG/SVG icons + refresh KDE caches
# (enables KDE app menu icon & KWin Meta+Esc GlobalShortcut)
./clients/linux/packaging/install-desktop.sh
# Or point to a custom AppImage location:
# ./clients/linux/packaging/install-desktop.sh --appimage /path/to/Freefall-x86_64.AppImage

# Launch the floating desktop GUI (or just run Freefall-x86_64.AppImage with no args)
./.scratch/appimage/Freefall-x86_64.AppImage gui

# Check Wayland, PipeWire, portal, AT-SPI, and configured models
./.scratch/appimage/Freefall-x86_64.AppImage doctor

# Offline dry-run smoke test (no API key, starts bundled brain + client with owner-token auth)
FREEFALL_PROVIDER=fake:demo FREEFALL_DECIDER=local \
  ./.scratch/appimage/Freefall-x86_64.AppImage --fake --mode dry-run --text "hello"

# Real screen capture with a configured provider key (dry-run by default)
export OPENROUTER_API_KEY=...
./.scratch/appimage/Freefall-x86_64.AppImage --text "describe what is on screen"

# Stop from any desktop (works without compositor shortcut permissions)
./.scratch/appimage/Freefall-x86_64.AppImage stop
```

## Verification Status

### Automated checks
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-protocol -p freefall-client-core -p freefall-linux --features pipewire` — **335/335 passed** on Ubuntu 22.04 with pinned PipeWire `1.0.5` headers (`111` + `11` + `2` + `2` + `37` + `4` + `1` + `155` + `2` + `1` + `1` + `3` + `5`)
- `cargo clippy --locked --manifest-path clients/Cargo.toml -p freefall-protocol -p freefall-client-core -p freefall-linux --all-targets -- -D warnings` — passed, 0 warnings
- `cargo fmt --manifest-path clients/Cargo.toml --all --check` — 3 pre-existing lines in `clients/linux/src/launcher.rs` (untouched by sync `855d3ee`)
- `QT_QPA_PLATFORM=offscreen FREEFALL_DISABLE_GLOBAL_HOTKEY=1 python3 -W default -m unittest discover -s clients/linux/gui -p 'test_*.py'` — **180 passed, 0 failed** (`8.629s`)
- `.venv/bin/pytest` — all 8 `AGENTS.md` suites (**580 passed**), gate/safety/table_proof suites (**1759 + 298 + 866 passed, 9 skipped**), and conflict/fork/upstream suites (**502 passed, 12 skipped**; `test_firstrun.py` passes with clean `HOME`). Upstream `tests/test_open_same_address_once.py` (2 tests) diverges intentionally from the fork's stricter `open_loop_guard` (`tests/test_open_loop_guard.py` passes).
- `ruff check` on all 8 touched Python files — passed
- `python3 scripts/ci/gate.py leaks && python3 scripts/ci/gate.py conflicts` — passed (`leaks: ok`, `conflicts: ok`)

### Live Fedora 45 host checks (`Freefall-x86_64.AppImage`, release `linux-v0.3.1`, upstream `855d3ee`)
- Rebuilt AppImage on Ubuntu 22.04 (`glibc <= 2.34`, limit `2.35`): `108.6M`, SHA-256 `6c511cffdaced74cda365c0db856fafa1d9ac2bc8ca599165d2fb51a273ce240`, path-leak check passed (`clean: no /freefall-builder-home or /freefall-src`)
- `./clients/linux/packaging/install-desktop.sh` — installed `~/.local/share/applications/ai.freefall.app.desktop`, `32..512` PNG + SVG icons, refreshed `ksycoca6` (`en_AG.utf8`, `es_AR.utf8`)
- `Freefall-x86_64.AppImage doctor` — Wayland, PipeWire, portal, AT-SPI, and local PII redaction (`rfdetr:v11`, runtime ready, weights installed, threshold `0.15`, padding `0`) ok
- Offline `FREEFALL_PROVIDER=fake:demo FREEFALL_DECIDER=local Freefall-x86_64.AppImage --fake --mode dry-run --yes --text "hello"` — brain verified, 5/5 `ok=true`
- `Freefall-x86_64.AppImage --help` — exit `0`

### Not yet tested
- Live OpenRouter multi-step Drive action turn (non-dry-run).
- Live `GlobalShortcuts` `Session::Closed` revocation delivery in KDE System Settings.
- Full upstream `make ci` (macOS Swift, Windows cross-clippy).
