# Freefall Evolution Summary (Phase 0 -> Phase 4)

This document summarizes the architectural progression across Phases 0 through 4 on the
Linux-exclusive fork (`Mobinake/freefall-linux`), together with verified offline test
counts and pending live benchmarks. No live desktop or GPU latency numbers are
fabricated here.

## Architecture Delta by Phase

| Phase | Merge Commit / Branch | Key Architectural Changes |
| --- | --- | --- |
| **Phase 0 — Observability** | `a5c6ebe` (PR #6, `feat/fase-0-observability`) | Local owner-only visual ring buffer (`$XDG_DATA_HOME/freefall/last_runs`), per-turn `input`/`annotated` JPEGs and redacted `meta.json`, 12-scenario non-destructive Fedora KDE eval harness (`evals/scenarios.json`, `evals/run_baseline.py`, `evals/synthetic_app.py`). |
| **Phase 1 — Vision & Debloat** | `582d626` (PR #7, `feat/fase-1-vision-debloat`) | Removed macOS client code, app-specific tips, and Apple-specific prompt branches. Added Linux bilinear resize, configurable JPEG quality, active-monitor crop, last-click ring overlay, universal prompt constraints, configurable reasoning effort, and batch-barrier confirmation resets. |
| **Phase 2 — Temporal & OS Primitives** | `2f4e167` (PR #8, `feat/fase-2-temporal-os`) | Froze Phase 2 protocol contract for `changed_rect` (8x8 grid), `os_state`, and native OS primitives (`media.*`, `window.*`, `clipboard.*` over MPRIS2, WM, XDG). Added bounded multi-turn history (`K=4`) and conditional `BEFORE` crop around the last spatial action. |
| **Phase 3 — Grounding, Safety & Debloat** | `1d7e81f` (PR #9, `feat/fase-3-grounding-safety-debloat`) | Added O(1) PID lookup, Wayland/HiDPI fixes, and `ax.hit` over AT-SPI/KWin. Added coarse-to-fine 2x zoom grounding (`_maybe_zoom_refine`). Hardened ES/EN/voseo SafetyGate parity and fixed `PRO-23`; removed obsolete `search_proved` and legacy hooks. |
| **Phase 4 — Hybrid Planner + Local Pointer** | `feat/fase-4-hybrid-holo2` (work unit: `planner-decouple`) | Decouples high-level planning from fine visual grounding via `grounding_mode = "local_pointer"` (default remains `"planner_direct"`). Sends a downscaled JPEG frame (`planner_light_max_width=960`, `planner_light_jpeg_quality=70`, Pillow `LANCZOS`) to the planner while preserving full-resolution frames in `FrameRing` and `VisualRingBuffer`. Adds `LOCAL_POINTER_PROMPT`, `click_target(...)` -> `point "..."` normalization, fallback coordinate rescaling back to full frame dimensions, loop-safe `local_grounder_fallback` logging/feedback, duplicate zoom-refine suppression, split `planner_ms`/`grounder_ms` telemetry with target-string crosshair labels (zero `ImageMath`), loopback-only fail-closed gate on screen capture in `Session.pointer()`, and Linux GUI `Grounding Mode` selector. |

> **Note**: In the `planner-decouple` worktree, the `local_vlm` backend adapter
> (`src/freefall/point/`) and config fields (`src/freefall/config.py`) are delivered by
> parallel work units on the same Phase 4 branch. `Session.pointer()` and `Session.brain()`
> read new config attributes defensively so every unit passes independently prior to
> sequential merge.

## Verified Offline & Synthetic Test Counts

Counts below were executed directly in this worktree (`swarm-planner-decouple-898b6813`
based on `1d7e81f`):

### Python Pytest Suites (`349 passed`)

| Test File | Passed | Coverage Focus |
| --- | ---: | --- |
| `tests/test_generalist_invariants.py` | 270 | Unknown windows, atomic actions, ES/EN/voseo SafetyGate parity, prompt hygiene (no hardcoded apps or macOS recipes). |
| `tests/test_zoom_grounding.py` | 29 | Coarse-to-fine 2x zoom crop, coordinate mapping, and retry caps. |
| `tests/test_pointer.py` | 28 | Dexter wire format, gestures, frame guard, and strict `private_capture` restriction in `planner_direct` mode. |
| `tests/test_telemetry.py` | 12 | `Telemetry` JSONL redaction and `VisualRingBuffer` persistence/retention. |
| `tests/test_planner_decouple.py` | 8 | `LOCAL_POINTER_PROMPT`, `make_planner_frame`, `normalize_click_target_line`, `rescale_planner_coord_line`, grounder telemetry & target labels (AST zero-`ImageMath` check), Brain turn success/fallback flows, and `Session.pointer()` loopback fail-closed gate. |
| `tests/test_no_wait_for.py` | 2 | Enforces `asyncio.timeout(...)` instead of `asyncio.wait_for` under `src/freefall/`. |

### Linux GUI Unit Tests (`217 passed`)

```text
XDG_DATA_HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen FREEFALL_DISABLE_GLOBAL_HOTKEY=1 \
  python3 -W default -m unittest discover -s clients/linux/gui -p 'test_*.py' -v
Ran 217 tests — OK
```

Includes the new `test_grounding_mode_defaults_normalization_persistence_and_env` test in
`clients/linux/gui/test_config_store.py`.

### Lint & Format

- `ruff check` on all 8 touched/added Python files: **All checks passed**.
- `ruff format --check` on all 8 touched/added Python files: **All formatted**.

## Pending Live Evaluations

The following live measurements have **NOT** been executed in this offline work unit and
remain pending explicit owner approval and target hardware:

### A3 — Live Fedora KDE Desktop Evaluation

- Execute the 12 non-destructive scenarios in `evals/scenarios.json` on a live Fedora KDE
  desktop (`python3 evals/run_baseline.py --mode live --confirm-live` with
  `FREEFALL_DEBUG_VISUAL_RING=1`).
- Collect comparative `planner_direct` vs `local_pointer` metrics from `last_runs/`:
  - Task success rate per scenario
  - Average turns per task
  - End-to-end turn latency (`latency_ms`) split into `planner_ms` and `grounder_ms`
  - Fallback rate (`local_grounder_fallback` reasons: `timeout`, `low_confidence`, `error`)
  - Input/output/reasoning token savings from `planner_light_max_width=960` frames
- Status: **PENDING** (requires owner approval).

### A4 — Live AMD RX 6600 Local Grounder (Holo2-4B) Benchmarks

Executed on host **AMD Radeon RX 6600 (RADV NAVI23, 8176 MiB VRAM)** using `llama-server`
`b13810` (Vulkan, `GGML_VK_VISIBLE_DEVICES=0`, `--parallel 1`, `--n-gpu-layers 99`),
`Holo2-4B.Q6_K.gguf` + `Holo2-4B.mmproj-f16.gguf`, and
`scripts/local_grounder/bench_holo2.py --mode live` (10 deterministic `1920x1080` probes
with 16–18 px target boxes):

| Input Resolution | `HOLO2_CTX_SIZE` | Parse / Hit Rate | Cold p50 (ms) | Cold p95 (ms) | Mean / Max Error (px) | Peak VRAM (`amd_sysfs`) |
| --- | ---: | --- | ---: | ---: | --- | --- |
| `1920x1080` | `2048` | HTTP 400 (`2093 > 2048` tokens) | — | — | — | 6239 MiB (loaded) |
| `1920x1080` (`--grounder-max-width 0`) | `3072` | 100.0% / 100.0% (10/10) | 4214.08 | 4733.86 | 3.53 / 7.07 | 6463.0 / 8176.0 MiB |
| `1280x720` (default `1280`) | `3072` | 100.0% / 100.0% (10/10) | 1811.51 | 1878.59 | 2.99 / 5.10 | 6456.4 / 8176.0 MiB |

- **Hardware-driven defaults applied:**
  - `HOLO2_CTX_SIZE` raised from `2048` to `3072` (`start_holo2.sh` and systemd unit) so both `1280x720` (~903–962 prompt tokens) and native `1920x1080` (~2093 prompt tokens) fit without HTTP 400.
  - `local_grounder_max_width = 1280` (`FREEFALL_LOCAL_GROUNDER_MAX_WIDTH`) added as default in `Config`, `LocalVLMGrounder`, and `bench_holo2.py` to cut cold latency by 2.3x (`1812 ms` vs `4214 ms`, comfortably inside the `4.0 s` timeout) and reduce GPU load/fan noise while keeping `0..1000` coordinate mapping in full active-frame pixels and 2x zoom crops at full resolution.
- **Note on KV cache hits:** a second consecutive pass over identical synthetic `1920x1080` probes dropped to `515.50 ms` p50 (`600.23 ms` p95); changing desktop frames do not hit KV cache, so cold latency reflects real turn cost.
- Status: **COMPLETED** (synthetic 10-target GPU benchmark on RX 6600; full desktop session evals remain under A3).

## `v0.5.0` Release Verification (`Mobinake/freefall-linux`)

Executed on commit `0ee2895` (`v0.5.0` version bump and Linux-exclusive metadata) prior to publishing `linux-v0.5.0`:

| Check / Benchmark | Verified Result |
| --- | --- |
| AppImage build (`build-appimage-22.04.sh`) | PASS — `109.15 MiB`, `glibc <= 2.35`, clean path-leak check, SHA-256 `b515c71f74585996bd69384400e1499e718925e1e02f2bbd1a38c11184b6465d` |
| AppImage `doctor` & fake dry-run smoke | PASS (`freefall 0.5.0`, Wayland/PipeWire/Portal/AT-SPI/PII ok, smoke exit `0`) |
| Python pytest (17 suites: AGENTS.md + Phase 0–4 + `test_eval_harness.py`) | **1062 passed, 0 failed** |
| Linux GUI unit tests (`clients/linux/gui`) | **217 passed, 0 failed** (`9.095s`) |
| Rust Docker tests (`freefall-protocol`, `freefall-client-core`, `freefall-linux`) | **424 passed, 0 failed, 1 ignored** (`425` listed) |
| Eval harness (`evals/run_baseline.py --list` / `--mode synthetic`) | 12 scenarios listed; synthetic report OK (`4` collector fixtures) |
| Live RX 6600 Holo2-4B (`1280x720`, `ctx=3072`, `--timeout 4.0`) | **100.0% parse / 100.0% hit (10/10)**, p50 **`1784.82 ms`**, p95 **`2114.07 ms`** (sample 0 cold `2366.75 ms`), mean/max error **`2.99 / 5.10 px`**, VRAM **`6520.7 / 8176.0 MiB`** (`1509 MiB` after shutdown) |
| Repo gates (`gate.py leaks`, `gate.py conflicts`, `ruff check`) | PASS (`leaks: ok`, `conflicts: ok`, `All checks passed!`) |
