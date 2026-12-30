# Freefall Evolution Summary (Phase 0 -> Phase 4)

This document summarizes the architectural progression across Phases 0 through 4 on the
Fedora KDE fork (`Mobinake/freefall-fedora-kde`), together with verified offline test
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

- Benchmark the local Holo2-4B grounder server bound to loopback (`127.0.0.1:8089`) on
  AMD RX 6600 hardware:
  - Cold-start load time and VRAM footprint
  - Median / p95 inference latency (`grounder_ms`) on 1920x1080 full-resolution frames
  - Click accuracy (px distance from target center) on `<24 px` controls (synthetic app,
    Dolphin/Kate toolbar icons)
  - Stability under sustained multi-turn desktop sessions and timeout fallback behavior
- Status: **PENDING** (requires live GPU host and integrated `local_vlm` backend merge).
