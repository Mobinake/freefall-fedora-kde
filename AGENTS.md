# Freefall Fedora KDE Fork — Agent Workflow

## Remotes and Branches

- `fork` (`Mobinake/freefall-fedora-kde`): personal Fedora 45 KDE fork. Default branch is `fedora-kde-main`.
- `origin` (`walidboulanouar/freefall`): upstream repository. Never push to `origin` or `main`.
- **Single working branch (`dev`)**: commit and push all work incrementally on `dev` (`git push -u fork dev`).
- **Protected branches**: never commit or push directly to `fedora-kde-main` or `main`, never run `git checkout main` / `git switch main`, and never run `gh pr merge` (the repository owner merges PRs on GitHub).
- Keep local `fedora-kde-main` synced to `fork/fedora-kde-main` before running release diffs (`git fetch fork && git branch -f fedora-kde-main fork/fedora-kde-main`).

## Commits and Tracking

- Use Conventional Commits in **Spanish** (`tipo(alcance): descripción`), with commit body and footer in Spanish.
- Slice commits by cohesive **work unit** (code + tests + relevant docs together). Never commit by file type alone.
- Run `git show --stat` after every commit to verify no unintended or generated files were staged.
- Do not add `Co-Authored-By` or AI attribution lines to commits.
- Issues are currently disabled on `Mobinake/freefall-fedora-kde`. If enabled later, create an issue before committing and reference `(#N)` plus `Closes #N`.
- Keep internal tracking and review outputs (`odd/`, `artifacts/`) local-only via `.git/info/exclude`; never commit them.

## Code and Artifact Rules

- Code, identifiers, comments (`why: <reason>`), tests, and technical docs in the repo stay in neutral technical English.
- Never use `asyncio.wait_for` under `src/freefall/`; use `asyncio.timeout(...)` (`tests/test_no_wait_for.py`).
- Never hardcode local user paths or secrets anywhere in tracked files (`python3 scripts/ci/gate.py leaks` must pass).

## Local Gates Before Opening a PR

Run all relevant checks before opening or updating the `dev -> fedora-kde-main` PR:

1. **Python brain, server, safety, and protocol tests** (using the bundled AppImage Python or project `.venv`):
   - `pytest -q tests/test_no_wait_for.py tests/test_protocol_spec.py tests/test_skydive_steering.py tests/test_linux_return_safety.py tests/test_drive_draw_and_turns.py tests/test_gate_always_ask_everyday_and_focus.py tests/test_gate_preview.py tests/test_task_asked.py`
2. **Linux GUI tests**:
   - `QT_QPA_PLATFORM=offscreen FREEFALL_DISABLE_GLOBAL_HOTKEY=1 python3 -W default -m unittest discover -s clients/linux/gui -p 'test_*.py' -v`
3. **Rust protocol, client-core, and Linux client checks** (host cargo or Docker `rust:1.98.1-slim`):
   - `cargo fmt --manifest-path clients/Cargo.toml --all --check`
   - `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-protocol -p freefall-client-core -p freefall-linux --features pipewire`
   - `cargo clippy --locked --manifest-path clients/Cargo.toml -p freefall-protocol -p freefall-client-core -p freefall-linux --features pipewire --all-targets -- -D warnings`
4. **Leak gate**:
   - `python3 scripts/ci/gate.py leaks`
5. **Local CodeRabbit CLI review against `fedora-kde-main`**:
   - Run `coderabbit review --agent --base fedora-kde-main` (or `dev_release_gate.py --repo . --base fedora-kde-main`).
   - Fix actionable findings on `dev` with follow-up commits and re-verify before creating the PR.
6. **AppImage rebuild and KDE desktop refresh** (when packaging, Rust client, GUI, or brain code changes):
   - Build via `clients/linux/packaging/build-appimage.sh` and reinstall via `./clients/linux/packaging/install-desktop.sh`.

## Pull Request (`dev -> fedora-kde-main`)

- Open a single PR on `Mobinake/freefall-fedora-kde` targeting `fedora-kde-main`:
  - `gh pr create -R Mobinake/freefall-fedora-kde --base fedora-kde-main --head dev --title "..." --body-file <scratch-file>`
- Use a Spanish Conventional Commits title and the 5-section Spanish body (`## Qué`, `## Por qué`, `## Cómo`, `## Evidencia` with exact commands/results plus `No verificado:`, `## Riesgo y rollback`).
- Do not poll `gh pr checks --watch` and never run `gh pr merge`.
