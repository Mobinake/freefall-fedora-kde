<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/freefall-logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/freefall-logo-light.png">
    <img src="assets/freefall-logo-light.png" alt="Freefall for Linux" width="300">
  </picture>
</h1>

<p align="center">
  <a href="https://github.com/Mobinake/freefall-fedora-kde/releases/latest"><img src="https://img.shields.io/badge/AppImage-linux--v0.3.1-FF6233?style=flat-square&logo=linux&logoColor=white" alt="Linux AppImage release"></a>
  <img src="https://img.shields.io/badge/Fedora%2045-KDE%20Plasma%206.8%20Wayland-294172?style=flat-square&logo=fedora&logoColor=white" alt="Fedora 45 KDE Plasma Wayland">
  <img src="https://img.shields.io/badge/PipeWire-1.6%20%2B%20Portal-4A90D9?style=flat-square" alt="PipeWire and xdg-desktop-portal">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="License: MIT"></a>
</p>

<p align="center"><b>A Linux-first voice and screen agent built for Wayland, PipeWire, and KDE Plasma.</b></p>

<p align="center">
  <a href="https://github.com/Mobinake/freefall-fedora-kde/releases/latest/download/Freefall-linux-x86_64.AppImage"><img src="https://img.shields.io/badge/Download-Freefall--linux--x86__64.AppImage-black?style=for-the-badge&logo=linux" alt="Download Freefall Linux AppImage"></a>
</p>

Community fork of [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) (MIT License) maintained specifically for **Linux desktop workflows** (tested on **Fedora 45, KDE Plasma 6.8, Wayland, PipeWire 1.6, and `xdg-desktop-portal-kde`**). It ships as a single standalone `AppImage` bundling the hardened Rust `freefall-linux` client, a native **PySide6 floating pill GUI**, **Always-On Live voice**, and optional **on-device PII image redaction**.

## Documentation Views

Pick the view you need instead of scrolling through one long page:

| View | What you'll find |
|---|---|
| **Overview & Quick Start** | This page — download, 3-step run, and key differences |
| **[What's New vs Original Freefall](docs/linux/whats-new.md)** | Side-by-side matrix of every Linux addition and fix vs upstream |
| **[Install, AppImage & Build](docs/linux/install-and-build.md)** | Release verification, distro deps, KDE launcher (`Meta+Esc`), Docker build |
| **[Usage, Voice, Modes & Privacy](docs/linux/usage-and-features.md)** | Floating GUI, modes, Live voice, STT/TTS, PII redaction, CLI & MCP |
| **[Fedora KDE Tested Matrix](FEDORA_KDE.md)** | Exact Fedora 45 / KDE 6.8 / PipeWire 1.6 components and verification log |

## Quick Start (Linux x86_64)

1. **Download and verify the AppImage** from the [Releases page](https://github.com/Mobinake/freefall-fedora-kde/releases/latest):

   ```bash
   curl -fLO https://github.com/Mobinake/freefall-fedora-kde/releases/latest/download/Freefall-linux-x86_64.AppImage
   curl -fLO https://github.com/Mobinake/freefall-fedora-kde/releases/latest/download/SHA256SUMS
   sha256sum -c --ignore-missing SHA256SUMS
   chmod +x Freefall-linux-x86_64.AppImage
   ```

2. **Install runtime packages** (Fedora 45 KDE Plasma; see [Install & Build](docs/linux/install-and-build.md) for KDE menu integration and `Meta+Esc`):

   ```bash
   sudo dnf install pipewire-libs xdg-desktop-portal-kde at-spi2-core python3-pyside6
   ```

3. **Run Freefall or check your system:**

   ```bash
   ./Freefall-linux-x86_64.AppImage          # Launches the floating PySide6 GUI
   ./Freefall-linux-x86_64.AppImage doctor   # Checks Wayland, PipeWire, portal, AT-SPI, keys, PII model
   ```

> **Note:** Running without arguments opens the floating desktop pill when `PySide6` is installed and a display session is active. For offline smoke testing without an API key, run `FREEFALL_PROVIDER=fake:demo FREEFALL_DECIDER=local ./Freefall-linux-x86_64.AppImage --fake --mode dry-run --text "hello"`.

## What's New Compared to Original Freefall

This fork tracks upstream `walidboulanouar/freefall` (synced through commit `a85dec9` on top of `v0.3.1`) while focusing exclusively on Linux usability, privacy, and stability.

| Area | Original Freefall (`walidboulanouar/freefall`) | This Linux Fork (`Mobinake/freefall-fedora-kde`) |
|---|---|---|
| **Desktop GUI** | macOS-first app; Linux ships as CLI preview | Native floating **PySide6 dark-glass buddy pill**, popover, inline approval/answer cards, system tray, and collapsible Settings |
| **Wayland & PipeWire** | Basic preview capture | Hardened DMA-BUF `mapoffset`/bounds checks, `SPA_PARAM_Buffers` negotiation, stream-loss recovery, `Session::Closed`, restore-token & symlink hardening |
| **Voice & Live Mode** | Cloud/macOS voice focus | PipeWire `pw-record --raw` VAD, Always-On Live mode, barge-in, **warm local Piper TTS**, chimes, plus **Gemini**, **OpenRouter**, OpenAI, and loopback Whisper STT |
| **Privacy (PII)** | Password-manager masking (X11/Mac/Win) | Optional **on-device ONNX PII image redaction** (`screenpipe/pii-image-redactor`, 12 categories, opaque black boxes, fail-closed) |
| **Models & Keys** | Standard provider config | Direct **Google AI Studio (Gemini)** API key input, `0600` `~/.config/freefall/secrets.env`, OpenRouter & local Ollama support |
| **Control & Safety** | Standard planner loop | Mid-flight **steering** (`steer`), native Linux `open` launcher, searchable `.desktop`/Flatpak app picker, replan livelock & scroll-burst fixes, smart `press return` gate |
| **Linux Diagnostics** | Partial macOS fallbacks | Native `local_platform() == "linux"` (`px`, `ctrl+a`), Linux `freefall doctor`, KDE `ai.freefall.app.desktop` installer + `Meta+Esc` shortcut |
| **Packaging & Cleanliness** | Standard preview AppImage + sponsor banners | Standalone AppImage bundling CPython `3.12.16` + pinned ONNX Runtime; **no sponsor banners** |

See the full breakdown in **[What's New vs Original Freefall](docs/linux/whats-new.md)**.

## How It Works

```mermaid
flowchart LR
    S["Wayland / PipeWire Screen<br/>(change-gated frames)"] --> R["Local PII Redactor<br/>(optional ONNX, black boxes)"] --> P
    V["PipeWire Mic / VAD<br/>(STT: Gemini, OpenRouter, Whisper)"] --> D
    D{"Decision Model<br/>(risky? done? for me?)"} --> P
    P["Planner Model<br/>(one command per line)"] -->|streams lines| G
    D --> G
    G["Safety Gate<br/>(rules, consent, confirmations)"] --> E["freefall-linux Executor<br/>(Portal / AT-SPI / open)"]
    E --> M["Linux Desktop"]
    M -->|fresh frames| S
    U["Emergency Stop<br/>(Meta+Esc, Esc x2, stop cmd)"] -.->|halt| E
```

## Safety & Privacy

- **Dry-run by default** on the CLI; Drive mode requires explicit consent (`--drive-consent` + `--confirm-stdin` or interactive approval in the GUI).
- **Secrets stay local:** API keys are stored in `~/.config/freefall/secrets.env` with `0600` permissions (never passed on process `argv`).
- **Fail-closed confirmations:** passwords, payments, messages/emails, duplicate sends, destructive actions, and terminal commands always ask first.
- **Stop from any desktop:** press `Meta+Esc` (KDE GlobalShortcuts), `Esc` twice (X11), run `./Freefall-linux-x86_64.AppImage stop`, or send `SIGUSR1`.
- **Optional on-device PII redaction:** when enabled (`FREEFALL_PII_REDACTION=on`), frames are blocked instead of sent if the ONNX model is missing or fails.

## License & Attribution

- Source code is licensed under the **[MIT License](LICENSE)**, matching upstream [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall).
- Optional on-demand PII redaction weights from [`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor) are **not bundled** in this repository or AppImage; they carry the upstream **CC BY-NC 4.0** (non-commercial) license.
- For official upstream macOS/Windows/Linux releases and documentation, visit [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) and [`freefall.run`](https://freefall.run).
