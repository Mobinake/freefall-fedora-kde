# Freefall Linux Fork — Agent Workflow

## Remotes and Branches (PR-Optional Workflow on `main`)

- `fork` (`Mobinake/freefall-linux`): personal Linux-exclusive fork (tested on Fedora 45 KDE Plasma Wayland). Default and primary working branch is `main` (`fedora-kde-main` is legacy/deprecated — do not push new work to it).
- `origin` (`walidboulanouar/freefall`): upstream repository (read-only). Never push to `origin` and never open pull requests against `walidboulanouar/freefall`.
- **Ask Before PR vs Direct to `main` (Mandatory)**:
  - Before starting work on any problem or task, **always ask the owner whether to open a PR**.
  - **If the owner says no or does not reply**: commit and push work directly to `fork main` (`git push fork main`) after passing local gates.
  - **If the owner says yes**: create a branch from `fork/main`, accumulate all commits for the task on that branch, and open a single PR against `fork` (`Mobinake/freefall-linux`) `main` so commits are batched together and GitHub Actions (which triggers on `push` to `main`) runs once on merge instead of on every individual commit.

## Commits and Tracking

- Use Conventional Commits in **Spanish** (`tipo(alcance): descripción`), with commit body and footer in Spanish.
- Slice commits by cohesive **work unit** (code + tests + relevant docs together). Never commit by file type alone.
- Run `git show --stat` after every commit to verify no unintended or generated files were staged.
- Do not add `Co-Authored-By` or AI attribution lines to commits.
- Keep internal tracking and scratch/review outputs (`odd/`, `artifacts/`) local-only via `.git/info/exclude`; never commit them.

## Code and Artifact Rules

- Code, identifiers, comments (`why: <reason>`), tests, and technical docs in the repo stay in neutral technical English.
- Never use `asyncio.wait_for` under `src/freefall/`; use `asyncio.timeout(...)` (`tests/test_no_wait_for.py`).
- Never hardcode local user paths or secrets anywhere in tracked files (`python3 scripts/ci/gate.py leaks` must pass).

## Local Gates Before Pushing

Run all relevant checks before pushing commits to `fork main` (or a PR branch targeting `fork main`):

1. **Python brain, server, safety, and protocol tests** (using the bundled AppImage Python or project `.venv`):
   - `pytest -q tests/test_no_wait_for.py tests/test_protocol_spec.py tests/test_skydive_steering.py tests/test_linux_return_safety.py tests/test_drive_draw_and_turns.py tests/test_gate_always_ask_everyday_and_focus.py tests/test_gate_preview.py tests/test_task_asked.py`
2. **Linux GUI tests**:
   - `QT_QPA_PLATFORM=offscreen FREEFALL_DISABLE_GLOBAL_HOTKEY=1 python3 -W default -m unittest discover -s clients/linux/gui -p 'test_*.py' -v`
3. **Python lint on touched files**:
   - `ruff check <touched-python-files>`
4. **Rust protocol, client-core, and Linux client checks** (host cargo or Docker `rust:1.98.1-slim`):
   - `cargo fmt --manifest-path clients/Cargo.toml --all --check`
   - `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-protocol -p freefall-client-core -p freefall-linux --features pipewire`
   - `cargo clippy --locked --manifest-path clients/Cargo.toml --workspace --all-targets -- -D warnings`
5. **Leak and conflict gates**:
   - `python3 scripts/ci/gate.py leaks`
   - `python3 scripts/ci/gate.py conflicts`
6. **AppImage rebuild and KDE desktop refresh** (when packaging, Rust client, GUI, or brain code changes):
   - Build via `clients/linux/packaging/build-appimage.sh` and reinstall via `./clients/linux/packaging/install-desktop.sh`.

## Release Artifact (AppImage)

Whenever `pyproject.toml` version bumps or significant changes (Rust client, GUI, brain, packaging) are ready for a new version:

1. Rebuild locally via `clients/linux/packaging/build-appimage.sh`, refresh desktop via `./clients/linux/packaging/install-desktop.sh`, and run smoke test + local gates above.
2. Verify version match, freshness (`mtime >= latest relevant commit`), and SHA-256 via the global `release-artifact` skill:
   `python3 ~/.gemini/config/skills/release-artifact/scripts/verify_release_artifact.py --repo . --kind appimage --write-sums .scratch/release-assets`
3. Never commit `.AppImage` binaries into Git. After explicit owner approval, publish `Freefall-linux-x86_64.AppImage` + `SHA256SUMS` to GitHub Releases on `fork` (`Mobinake/freefall-linux`) under tag `linux-vX.Y.Z` (`gh release create`).
