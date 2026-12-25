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

Based on upstream `main` (`9c4912d`):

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
9. **Native floating buddy pill & popover (`clients/linux/gui/`):** Translucent dark-glass floating pill (`DropMark` SVG teardrop with live state glyphs: `idle`, `connecting`, `listening`, `thinking`, `working`, `waiting`, `paused`, `done`, `error`, plus Private-mode lock badge), draggable and always-on-top via XWayland (`xcb`, `--wayland` override), expandable `360px` command card, `Dry-run | Background | Guide | Fake` mode pills, click-only `ConfirmPill` countdown ring, consent banner, selectable plain-text answer/error card, step timeline, `Settings` dialog storing API keys in `0600` `~/.config/freefall/secrets.env` (never on argv), and dynamic KDE system tray (`QSystemTrayIcon`).
10. **Official brand icon (`clients/linux/packaging/freefall.svg`, `icons.py`, `build-appimage.sh`):** 256×256 SVG matching `app/scripts/make_icon.swift` (midnight squircle, warm `#FF6233` ambient glow, official `DropShape` canopy gradient & tilted specular highlight), packaged at `freefall.svg`, `.DirIcon`, and `usr/share/icons/hicolor/scalable/apps/freefall.svg`, and set as `QApplication` / `SettingsDialog` window icon with `setDesktopFileName("ai.freefall.app")`.
11. **Fast voice input (`voice_stt.py`, `config_store.py`, `freefall_gui.py`):** Mic button next to the prompt box (`Ctrl+Space` / `F8`, `Esc` cancels, 60 s cap, tray `"Voice Prompt (Mic)"` action) capturing 16 kHz mono WAV via `pw-record` (PipeWire native, `arecord` fallback) into a `0600` temp file (always unlinked after transcription/cancel). Defaults to `openrouter:openai/whisper-large-v3-turbo` (`multipart/form-data` POST), also supporting `openai:`, `openai-compatible:`, loopback-only `whisper-local` (no redirects/proxies/key), and `off`, with STT model & language selectors in `Settings`.
12. **Searchable installed apps picker (`apps_catalog.py`, `freefall_gui.py`):** Clicking/focusing the Background mode `Private app` field (or chevron button) opens a dark-glass live-filtering dropdown of installed `.desktop` and Flatpak applications with theme icons, binary match tokens, localized names, and `/proc` running badges (sorted running-first).
13. **Real-time JSONL events & fail-closed stdin control (`clients/core/src/{runner,session}.rs`, `clients/linux/src/lib.rs`):** Optional `--events-json` (flushed JSONL events on stdout, diagnostics on stderr) and `--confirm-stdin` (fail-closed `consent`, `confirm`, `stop` replies). Also surfaces `BrainEvent::Error` (`task`, `timeout`, API errors) immediately and returns non-zero instead of silently exiting `0`.
14. **KDE menu launcher & `GlobalShortcuts` (`ai.freefall.app.desktop`):** Installing `ai.freefall.app.desktop` in `~/.local/share/applications/` and `freefall.svg` in `~/.local/share/icons/hicolor/scalable/apps/` launches the floating GUI (`AppRun gui`) and resolves `org.freedesktop.portal.Error.NotAllowed: An app id is required` so KWin binds `Meta+Esc` natively.

### Python Brain & CLI
15. **`local_platform()` returns `"linux"` (`platforms.py`):** Stops defaulting Linux to macOS shortcuts, safety rules, and prompts.
16. **Native Linux `freefall doctor` (`cli.py`):** Checks `WAYLAND_DISPLAY`/`DISPLAY`, `libpipewire-0.3.so.0`, `xdg-desktop-portal` + KDE backend, AT-SPI/D-Bus, and local PII redaction readiness without importing Quartz, calling `/usr/bin/defaults`, or printing `x-apple.systempreferences:` links.
17. **Linux guards & shortcuts (`cli.py`, `brain/prompt.py`, `live/agent.py`, `providers/gemini_computer_use.py`, `point/wire.py`):** Uses `px` units and `ctrl+a` on Linux, rejects `freefall run --live` immediately before prompting (pointing to `freefall-linux` / AppImage), guards `bench live`, and reports `ss -tlnp` on Linux `EADDRINUSE`.
18. **Local on-device PII image redaction (`pii-redact`):** Runs [`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor) locally via ONNX Runtime after screen capture and before frames enter the brain ring or reach any planner, decider, Live, or MCP model. `build-appimage.sh` bundles the `[pii-redact]` extra (`onnxruntime` + `numpy`) alongside `pillow==13.0.0` (already in base dependencies) inside the standalone CPython `3.12.16` AppImage.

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

### Runtime package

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
      pkg-config libpipewire-0.3-dev clang libclang-dev curl ca-certificates file >/dev/null
    /freefall-src/clients/linux/packaging/build-appimage.sh
    chown -R "$HOST_UID:$HOST_GID" /freefall-src/.scratch/appimage
  '
```

Output: `.scratch/appimage/Freefall-x86_64.AppImage` (~73 MB, zstd-compressed, bundled CPython `3.12.16` + `freefall-linux` with `--features pipewire`).

### Run on Fedora 45

```bash
# Install desktop launcher + icon (enables KDE app menu & KWin Meta+Esc GlobalShortcut)
install -Dm644 clients/linux/packaging/freefall.svg ~/.local/share/icons/hicolor/scalable/apps/freefall.svg
cat > ~/.local/share/applications/ai.freefall.app.desktop <<EOF
[Desktop Entry]
Type=Application
Name=Freefall
Comment=Floating computer-use agent for Linux (Wayland & PipeWire)
Exec=$PWD/.scratch/appimage/Freefall-x86_64.AppImage gui
Icon=freefall
Terminal=false
Categories=Utility;
StartupNotify=false
EOF
update-desktop-database ~/.local/share/applications 2>/dev/null || true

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
- `cargo fmt --manifest-path clients/Cargo.toml --all -- --check` — passed
- `cargo clippy --locked --manifest-path clients/Cargo.toml -p freefall-linux --all-targets -- -D warnings` — passed (0 warnings)
- `cargo clippy --locked --manifest-path clients/Cargo.toml -p freefall-linux --all-targets --features pipewire -- -D warnings` — passed (0 warnings)
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-client-core --lib` — **73 passed, 0 failed**
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-linux --lib` — **96 passed, 0 failed**
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-linux --features pipewire --lib` — **100 passed, 0 failed**
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-linux --features pipewire --test bare_launch` — **2 passed, 0 failed**
- `python3 -m unittest discover -s clients/linux/gui -p 'test_*.py' -v` — **10 passed, 0 failed**
- `pytest` (bundled CPython 3.12.16, 9 targeted suites incl. `test_linux_doctor.py`, `test_platform.py`, `test_gemini_providers.py`, `test_firstrun.py`, `test_pointer.py`, `test_voice_local.py`) — **261 passed, 12 skipped, 0 failed**
- `python3 scripts/ci/gate.py leaks` — passed (`leaks: ok`)
- `sh -n clients/linux/packaging/AppRun && bash -n clients/linux/packaging/build-appimage.sh` — passed

### Live Fedora 45 host checks (`Freefall-x86_64.AppImage`)
- `ldd freefall-linux` resolves `/lib64/libpipewire-0.3.so.0` and `/lib64/libc.so.6` (`glibc 2.44`) cleanly
- `Freefall-x86_64.AppImage doctor` — exit 0; Wayland (`wayland-1`), PipeWire, `xdg-desktop-portal` + KDE backend, and AT-SPI bus all `ok`
- Real KWin Wayland + PipeWire `1.6.12` + `restore_token` capture (`fake:demo`, dry-run) — exit 0, 5/5 commands `ok=true`
- KDE `GlobalShortcuts` with `~/.local/share/applications/ai.freefall.app.desktop` — binds **`Meta+Esc`** natively (no more `An app id is required`)
- `--events-json --confirm-stdin` real-time JSONL stream — verified `session.created`, `Listening`, `Thinking`, `say`, `Working`, 5/5 `command.result`, `done`; missing `OPENROUTER_API_KEY` emits structured `missing_key` error and exits `1`
- Offscreen GUI smoke screenshot (`freefall_gui.py --smoke-screenshot`) — clean layout across pill, icons, banners, modes, and footer
- Closed-stdin launch (`0<&-`) — exit 0; `Freefall-x86_64.AppImage stop` — exit 0

### Not yet tested
- Live OpenRouter `deepseek/deepseek-v4.1-flash-1214` + `jev:openrouter:typesafe/jev-1.16` API turn with a valid `OPENROUTER_API_KEY`.
- Live `GlobalShortcuts` `Session::Closed` revocation delivery in KDE System Settings.
- Full upstream `make ci` (macOS Swift, Windows cross-clippy).
