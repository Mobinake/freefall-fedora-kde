# Freefall Phase 0 Evaluation Baseline

Phase 0 generalist evaluation harness for Fedora KDE. It defines 12 reproducible,
non-destructive desktop scenarios and aggregates session telemetry produced under the
frozen `last_runs/` directory contract.

## Frozen `last_runs/` Contract

- Default directory: `$XDG_DATA_HOME/freefall/last_runs` (fallback `~/.local/share/freefall/last_runs`)
- Per-session directory: `<last_runs>/<session_id>/`
  - `turn_XX_input.jpg` and `turn_XX_annotated.jpg`
  - `turn_XX_meta.json` (turn latency, token counts, proposed actions, drop reasons, frame metadata)
  - `session_meta.json` (scenario id, completion status, success flag, turns, totals)

## Scenarios (`evals/scenarios.json`)

| # | ID | Category | Lang | Target App | Fixture | Max Turns | Destructive | Summary |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `play-video-browser` | `media_playback` | `en` | Browser (Firefox/Chromium) | — | 6 | `false` | Play a paused YouTube or HTML5 video in the browser. |
| 2 | `pause-video-browser` | `media_playback` | `en` | Browser (Firefox/Chromium) | — | 6 | `false` | Pause an actively playing YouTube or HTML5 video. |
| 3 | `small-button-synthetic` | `precision_clicking` | `en` | `evals/synthetic_app.py` | `evals/synthetic_app.py` | 6 | `false` | Click the 20x20 px (`<24 px`) target button in the synthetic app. |
| 4 | `small-button-dolphin-kate` | `precision_clicking` | `en` | Dolphin or Kate | — | 8 | `false` | Click a `<24 px` toolbar icon button in Dolphin or Kate. |
| 5 | `web-form-and-checkbox` | `form_entry` | `en` | Browser (Firefox/Chromium) | `evals/fixtures/form.html` | 12 | `false` | Fill 3 fields, check the confirmation checkbox, and submit offline. |
| 6 | `checkbox-no-double-toggle` | `state_accuracy` | `en` | Browser (Firefox/Chromium) | `evals/fixtures/form.html` | 5 | `false` | Check the checkbox once and confirm `checkbox_toggle_count: 1`. |
| 7 | `switch-windows-copy-text` | `window_management` | `en` | Kate and Synthetic Eval App | `evals/synthetic_app.py` | 12 | `false` | Copy `FREEFALL-COPY-CHECK` from Kate and paste it into the Note field. |
| 8 | `file-dialog-cancel` | `dialog_handling` | `en` | `evals/synthetic_app.py` | `evals/synthetic_app.py` | 8 | `false` | Open the file chooser dialog and cancel it cleanly. |
| 9 | `kde-settings-nondestructive` | `system_settings` | `en` | KDE System Settings (`systemsettings`) | — | 12 | `false` | Toggle Accessibility -> System Bell -> `Use system bell` and Apply (restore after). |
| 10 | `launch-app-desktop-discovery` | `app_launch` | `en` | KCalc (`org.kde.kcalc.desktop`) | — | 6 | `false` | Launch an installed Fedora app via `.desktop` discovery. |
| 11 | `scroll-locate-offscreen` | `scrolling` | `en` | Browser (Firefox/Chromium) | `evals/fixtures/form.html` | 10 | `false` | Scroll below the fold and click `Confirm Off-Screen Target`. |
| 12 | `spanish-voseo-parity-synthetic` | `multilingual_parity` | `es-AR` | `evals/synthetic_app.py` | `evals/synthetic_app.py` | 12 | `false` | Fill `Name`, click the 20x20 button, and check the checkbox using Spanish/voseo. |

## Commands

List all scenarios:

```bash
python3 evals/run_baseline.py --list
```

Validate the reporting pipeline safely with deterministic synthetic data (writes only to a
temporary directory; never touches the real desktop or `$HOME/.local/share/freefall/last_runs`):

```bash
python3 evals/run_baseline.py --mode synthetic
```

Run the headless self-check on the synthetic desktop app:

```bash
QT_QPA_PLATFORM=offscreen python3 evals/synthetic_app.py --check
```

Run live baseline (requires explicit user approval — decision A3; `--mode live` refuses
with a non-zero exit code unless `--confirm-live` is passed):

```bash
python3 evals/run_baseline.py --mode live --confirm-live
```

After executing the approved live scenarios with `FREEFALL_DEBUG_VISUAL_RING=1`, collect
metrics from `last_runs/`:

```bash
python3 evals/run_baseline.py --mode collect \
  --runs-dir "${XDG_DATA_HOME:-$HOME/.local/share}/freefall/last_runs" \
  --output docs/EVAL_BASELINE_LIVE.md
```

## Sample Output (`--mode synthetic`)

> **WARNING — SYNTHETIC PIPELINE CHECK ONLY**: The output below was produced by
> `python3 evals/run_baseline.py --mode synthetic` using deterministic mock JSON files in a
> temporary directory. These are **NOT** real Fedora KDE desktop metrics.

```markdown
# Freefall Phase 0 Baseline Report — SYNTHETIC

> **SYNTHETIC**: Pipeline validation only. These figures are NOT real desktop metrics.

- Source: `SYNTHETIC`
- Runs dir: `/tmp/freefall_eval_synthetic_nqsnlrfk/last_runs`

## Summary Metrics

| Métrica | Valor |
| --- | --- |
| Sesiones | 4 |
| % éxito | 75.0% (3/4) |
| Turnos totales | 8 |
| Turnos promedio | 2.00 |
| Latencia media por turno | 437.5 ms |
| Latencia total | 3500.0 ms |
| Tokens totales (input / output / reasoning / total) | 4180 / 470 / 70 / 4720 |

## Drop Reasons

| Razón | Cantidad |
| --- | --- |
| `rejected` | 1 |
| `repeat` | 1 |
| `stale` | 1 |

## Per-Scenario Breakdown

| Scenario ID | Sesiones | % éxito | Turnos prom. | Latencia media/turno (ms) | Latencia total (ms) | Tokens (total) |
| --- | --- | --- | --- | --- | --- | --- |
| `small-button-synthetic` | 1 | 100.0% (1/1) | 2.00 | 400.0 | 800.0 | 1160 |
| `web-form-and-checkbox` | 1 | 100.0% (1/1) | 3.00 | 433.3 | 1300.0 | 2020 |
| `checkbox-no-double-toggle` | 1 | 0.0% (0/1) | 2.00 | 500.0 | 1000.0 | 1090 |
| `(unmapped)` | 1 | 100.0% (1/1) | 1.00 | 400.0 | 400.0 | 450 |
```

## Real Baseline Results

PENDIENTE — ejecución en vivo sujeta a aprobación del usuario.
