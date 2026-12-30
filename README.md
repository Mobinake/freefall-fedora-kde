<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/freefall-logo-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="assets/freefall-logo-light.png">
    <img src="assets/freefall-logo-light.png" alt="Freefall Linux" width="300">
  </picture>
</h1>

<p align="center">
  <a href="https://github.com/Mobinake/freefall-linux/releases/latest"><img src="https://img.shields.io/badge/AppImage-linux--v0.5.0-FF6233?style=flat-square&logo=linux&logoColor=white" alt="Linux AppImage release"></a>
  <img src="https://img.shields.io/badge/Linux%20Exclusive-Wayland%20%2B%20PipeWire-294172?style=flat-square&logo=linux&logoColor=white" alt="Linux exclusive">
  <img src="https://img.shields.io/badge/Tested-Fedora%2045%20KDE%206.8-4A90D9?style=flat-square&logo=fedora&logoColor=white" alt="Tested on Fedora 45 KDE Plasma 6.8">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="License: MIT"></a>
</p>

<p align="center"><b>A Linux-exclusive voice and screen computer-use agent built for Wayland, PipeWire, XDG Portals, AT-SPI2, and KDE Plasma.</b></p>

<p align="center">
  <a href="https://github.com/Mobinake/freefall-linux/releases/latest/download/Freefall-linux-x86_64.AppImage"><img src="https://img.shields.io/badge/Download-Freefall--linux--x86__64.AppImage-black?style=for-the-badge&logo=linux" alt="Download Freefall Linux AppImage"></a>
</p>

**Freefall Linux** (`Mobinake/freefall-linux`) is a **Linux-exclusive implementation** forked from [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) (MIT License, upstream `v0.4.0` through `e264420`). It preserves Freefall's core voice-and-screen computer-use methodology — streaming atomic commands, independent safety gate, dry-run by default, and model-agnostic planning — while removing macOS client code and focusing entirely on Linux desktops (Wayland, PipeWire, XDG Desktop Portals, AT-SPI2, and optional local Vulkan VLM grounding).

## Documentation Views

| View | What you'll find |
| --- | --- |
| **Overview & Quick Start** | This page — positioning, download, tested system, and `v0.5.0` benchmarks |
| **[What's New vs Upstream Freefall](docs/linux/whats-new.md)** | Detailed matrix of every Linux addition and architectural change |
| **[Install, AppImage & Build](docs/linux/install-and-build.md)** | Release verification, runtime dependencies, KDE launcher (`Meta+Esc`), Docker build |
| **[Usage, Voice, Modes & Privacy](docs/linux/usage-and-features.md)** | Floating GUI, modes, Live voice, STT/TTS, PII redaction, CLI & MCP |
| **[Local Grounder Setup (Holo2-4B)](docs/LOCAL_GROUNDER_SETUP.md)** | AMD Vulkan `llama-server` setup, `ctx=3072` / `1280x720` defaults, systemd unit |
| **[Evolution & Eval Summary](docs/EVAL_FINAL.md)** | Phase 0 -> Phase 4 architecture delta and full `v0.5.0` verification log |
| **[Fedora KDE Tested Matrix](FEDORA_KDE.md)** | Exact Fedora 45 / KDE 6.8 / PipeWire 1.6 components and hardening notes |

## Quick Start (Linux x86_64)

1. **Download and verify the AppImage** from the [Releases page](https://github.com/Mobinake/freefall-linux/releases/latest):

   ```bash
   curl -fLO https://github.com/Mobinake/freefall-linux/releases/latest/download/Freefall-linux-x86_64.AppImage
   curl -fLO https://github.com/Mobinake/freefall-linux/releases/latest/download/SHA256SUMS
   sha256sum -c --ignore-missing SHA256SUMS
   chmod +x Freefall-linux-x86_64.AppImage
   ```

2. **Install runtime packages** (Fedora 45 KDE Plasma; see [Install & Build](docs/linux/install-and-build.md) for KDE menu integration and `Meta+Esc`):

   ```bash
   sudo dnf install pipewire-libs xdg-desktop-portal-kde at-spi2-core python3-pyside6
   ```

3. **Run Freefall or verify your environment:**

   ```bash
   ./Freefall-linux-x86_64.AppImage          # Launches the floating PySide6 GUI
   ./Freefall-linux-x86_64.AppImage doctor   # Checks Wayland, PipeWire, portal, AT-SPI, keys, PII model
   ```

4. **Optional offline smoke test (no API key required):**

   ```bash
   FREEFALL_PROVIDER=fake:demo FREEFALL_DECIDER=local \
     ./Freefall-linux-x86_64.AppImage --fake --mode dry-run --text "hello"
   ```

5. **Optional local Holo2-4B GPU grounder (`local_pointer` mode):**

   ```bash
   GGML_VK_VISIBLE_DEVICES=0 bash scripts/local_grounder/start_holo2.sh
   ```

   See [docs/LOCAL_GROUNDER_SETUP.md](docs/LOCAL_GROUNDER_SETUP.md) for `llama-server` and weight installation.

## Architecture & Highlights (`v0.5.0`)

```mermaid
flowchart LR
    S["Wayland / PipeWire Screen<br/>(active monitor + 8x8 diff)"] --> R["Local PII Redactor<br/>(optional ONNX, black boxes)"] --> P
    R --> L["Optional Local Grounder<br/>(Holo2-4B Q6_K, 1280x720, Vulkan)"]
    V["PipeWire Mic / VAD<br/>(STT: Gemini, OpenRouter, Whisper)"] --> D
    D{"Decision Model<br/>(risky? done? for me?)"} --> P
    P["Planner Model<br/>(1 atomic action / turn)"] -->|click_target / cmd| G
    L -->|x,y + 2x zoom| G
    D --> G
    G["Safety Gate<br/>(ES/EN/voseo rules, consent)"] --> E["freefall-linux Executor<br/>(Portal / libei / AT-SPI2 / MPRIS2)"]
    E --> M["Linux Desktop"]
    M -->|fresh frames| S
    U["Emergency Stop<br/>(Meta+Esc, Esc x2, stop cmd)"] -.->|halt| E
```

### What Changed Across Phases 0 -> 4

| Phase | Highlights |
| --- | --- |
| **Phase 0 — Observability** | Owner-only local visual ring buffer (`$XDG_DATA_HOME/freefall/last_runs`), per-turn JPEGs and redacted metadata, and 12-scenario Fedora KDE eval harness (`evals/`). |
| **Phase 1 — Vision & Debloat** | Removed macOS client code, Apple-specific prompts, and sponsor banners. Added native 1080p bilinear resize, JPEG q=85, active-monitor crop, last-click ring overlay, atomic-action prompt, and configurable reasoning effort. |
| **Phase 2 — Temporal & OS Primitives** | Rust 8x8 `changed_rect` + `churn_areas` diffing, bounded `K=4` frame history with conditional `BEFORE` crop, and native Linux OS primitives (MPRIS2, PipeWire, XDG `.desktop`, WM control, clipboard). |
| **Phase 3 — Grounding & Safety** | O(1) PID AT-SPI2 lookup with Wayland/HiDPI KWin offset and `ax.hit`, 2x coarse-to-fine zoom grounding (`zoom_grounding.py`), and ES/EN/voseo SafetyGate parity. |
| **Phase 4 — Hybrid Planner + Local Grounder** | Decoupled `local_pointer` mode sending lighter `960px` q=70 frames to the planner while dispatching fine pointer localization to stateless local **Holo2-4B Q6_K** (`1280x720`, `ctx=3072`, loopback-only capture gate), plus GUI **Grounding Mode** selector and split `planner_ms`/`grounder_ms` telemetry. |

## Tested System & Verified Benchmarks (`v0.5.0`)

### Reference Environment

| Component | Tested Configuration |
| --- | --- |
| **OS & Kernel** | Fedora Linux 45 (KDE Plasma Desktop Edition), Linux `7.3.10-300.fc45.x86_64`, `x86_64`, SELinux `Enforcing` |
| **Desktop & Compositor** | KDE Plasma `6.8.4` (`plasma-workspace 6.8.4-2.fc45`), KWin `6.8.4-3.fc45` (Wayland) |
| **Multimedia & Portals** | PipeWire `1.6.12`, WirePlumber `0.5.19`, `xdg-desktop-portal 1.22.2`, `xdg-desktop-portal-kde 6.8.4`, `at-spi2-core 2.62.2` |
| **Runtime Libraries** | `glibc 2.44` (host); AppImage built on Ubuntu 22.04 targeting `glibc <= 2.35`, bundled CPython `3.12.16` |
| **GPU (Local VLM Grounder)** | AMD Radeon RX 6600 (RADV NAVI23, `8176 MiB` VRAM, Vulkan `llama-server b13810`) + AMD Radeon 760M iGPU |

### Verification & Benchmark Summary (`v0.5.0`)

| Check / Benchmark | Result |
| --- | --- |
| **AppImage build (`build-appimage-22.04.sh`)** | PASS — `109.15 MiB`, `glibc <= 2.35`, zero path leaks, SHA-256 `b515c71f74585996bd69384400e1499e718925e1e02f2bbd1a38c11184b6465d` |
| **AppImage `doctor` & fake dry-run smoke** | PASS — reports `freefall 0.5.0`, Wayland/PipeWire/Portal/AT-SPI/PII ready, dry-run exit `0` |
| **Python pytest (17 core + Phase 0–4 suites)** | **1062 passed, 0 failed** |
| **Linux GUI unit tests (`clients/linux/gui`)** | **217 passed, 0 failed** (`9.095s`, offscreen Qt) |
| **Rust tests (`protocol`, `core`, `linux`, Docker)** | **424 passed, 0 failed, 1 ignored** (`425` listed) |
| **Eval harness (`evals/run_baseline.py`)** | **12 scenarios listed**; synthetic pipeline report OK (`4` collector fixtures) |
| **Repo gates (`leaks`, `conflicts`, `ruff`)** | PASS (`leaks: ok`, `conflicts: ok`, `All checks passed!`) |
| **Holo2-4B Q6_K on RX 6600 (`1280x720`, `ctx=3072`)** | **100% parse / 100% hit (10/10)**, p50 **`1784.82 ms`**, p95 **`2114.07 ms`**, mean/max error **`2.99 / 5.10 px`**, VRAM **`6520.7 / 8176.0 MiB`** |

> Full live Fedora KDE desktop session evaluations (`evals/run_baseline.py --mode live --confirm-live`) remain opt-in and are not executed automatically. See [docs/EVAL_FINAL.md](docs/EVAL_FINAL.md) for details and resolution comparisons.

## Safety & Privacy

- **Dry-run by default** on the CLI; Drive mode requires explicit consent (`--drive-consent` + `--confirm-stdin` or interactive approval in the GUI).
- **Secrets stay local:** API keys are stored in `~/.config/freefall/secrets.env` with `0600` permissions (never passed on process `argv`).
- **Fail-closed confirmations:** passwords, payments, messages/emails, duplicate sends, destructive actions, and terminal commands always ask first.
- **Stop from any desktop:** press `Meta+Esc` (KDE GlobalShortcuts), `Esc` twice (X11), run `./Freefall-linux-x86_64.AppImage stop`, or send `SIGUSR1`.
- **Loopback-only full-screen local grounder:** `Session.pointer()` permits full-screen capture for `local_pointer` only against loopback URLs.
- **Optional on-device PII redaction:** when enabled (`FREEFALL_PII_REDACTION=on`), frames are blocked instead of sent if the ONNX model is missing or fails.

## License & Attribution

- Source code is licensed under the **[MIT License](LICENSE)**, matching upstream [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall).
- This repository is a community fork applying Freefall's computer-use methodology specifically to Linux desktops. For official multi-platform upstream releases and documentation, visit [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) and [`freefall.run`](https://freefall.run).
- Optional on-demand PII redaction weights from [`screenpipe/pii-image-redactor`](https://huggingface.co/screenpipe/pii-image-redactor) are **not bundled** in this repository or AppImage; they carry the upstream **CC BY-NC 4.0** (non-commercial) license.
