# Freefall: one-word entry points. Everything stays inside this folder (.venv).
PY := .venv/bin/python
CLI := $(PY) -m freefall.cli

.PHONY: brain-only brain doctor demo test test-python clean help

help:
	@echo "make brain-only  install the Python brain only (scripts/install.sh --brain)"
	@echo "make doctor      check permissions, keys and models, with fixes in plain words"
	@echo "make demo        safe dry run in the terminal with the scripted demo model (no key)"
	@echo "make brain       run the brain on ws://127.0.0.1:8765"
	@echo "make bench-speed end of speech to feedback, first action and written answer, offline (scripts/bench_speed.py)"
	@echo "make bench-report  BENCHMARKS.md from the raw runs in benchmarks/ (scripts/bench_report.py)"
	@echo "make test        Python tests"
	@echo "make test-all    brain, Windows and Linux clients, protocol (clients/MONOREPO.md)"
	@echo "make check-windows  type-check the real Windows backends from any OS (rustup target add x86_64-pc-windows-msvc)"
	@echo "make check-linux type-check the Linux client for x86_64 Linux from any OS (rustup target)"
	@echo "make ci          the merge gate: lint, schema, tests with coverage, Rust, security (what CI runs)"
	@echo "make fmt         format Python (ruff) and Rust (cargo fmt), and apply safe lint fixes"
	@echo "make clean       remove .venv and build output"

brain-only:
	scripts/install.sh --brain

$(PY):
	scripts/install.sh --brain

brain: $(PY)
	$(CLI) serve

doctor: $(PY)
	$(CLI) doctor

demo: $(PY)
	$(CLI) run --provider fake:demo --decider local --text "show me a dry run"

test: test-python

test-python: $(PY)
	$(PY) -m pip install --quiet --disable-pip-version-check -e '.[dev]' 2>/dev/null || uv pip install --quiet --python $(PY) -e '.[dev]'
	$(PY) -m pytest -p no:cacheprovider

clean:
	rm -rf .venv dist

# ---------------------------------------------------------------- monorepo parts (clients/MONOREPO.md)
# These targets never write the installed app's brain path: `make venv` builds
# .venv for tests only.
CLIENTS := clients/Cargo.toml

.PHONY: venv test-all test-brain test-protocol test-gate-parity test-lines-parity test-clients test-windows check-windows test-linux build-clients check-linux e2e-linux appimage-linux smoke-linux

# The Windows backends type-check from any OS: `rustup target add
# x86_64-pc-windows-msvc` for the pinned toolchain first (no linker needed).
RUST_TOOLCHAIN := 1.98.1
WINDOWS_TARGET := x86_64-pc-windows-msvc

# The Linux client's real backends compile only for Linux. check-linux
# type-checks them for x86_64 Linux from macOS or Windows with the pinned
# toolchain from rustup (no linker, no C libraries). The pipewire feature
# needs libpipewire, so it is built on Linux only (e2e-linux, appimage-linux).
RUSTUP ?= $(shell command -v rustup 2>/dev/null || echo /opt/homebrew/opt/rustup/bin/rustup)
LINUX_TARGET := x86_64-unknown-linux-gnu

venv:
	@if [ ! -x $(PY) ]; then if command -v uv >/dev/null 2>&1; then uv venv --quiet --python ">=3.11" .venv; else python3 -m venv .venv; fi; fi
	@if command -v uv >/dev/null 2>&1; then uv pip install --quiet --python $(PY) -e '.[dev]'; else $(PY) -m pip install --quiet --disable-pip-version-check -e '.[dev]'; fi

test-all: test-brain test-clients

test-brain: venv
	$(PY) -m pytest -p no:cacheprovider

test-protocol: venv
	$(PY) -m pytest -p no:cacheprovider tests/test_protocol_spec.py
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-client-core --test spec
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-protocol --test spec

# The Rust brain's safety gate against the Python gate's verdicts
# (the Rust brain plan, phase 1): the fixture still matches the Python gate,
# and the Rust gate gives the same verdict on every case. The gate's config
# rules (risk_threshold) are checked the same way (config_cases.json).
# Changing the Python gate: regenerate the fixture, run this, and add each
# case it prints where Python is now stricter to
# clients/brain/gate/tests/pending_rust.json with your PR number. Safety
# fixes land in Python first; the entries go when Rust is ported.
test-gate-parity: venv
	$(PY) -m pytest -p no:cacheprovider tests/test_gate_parity_fixture.py tests/test_config_parity_fixture.py
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-gate
	cargo test --locked --release --manifest-path $(CLIENTS) -p freefall-gate --test backtracking

# The Rust brain's line parser against the Python parser, the same way.
test-lines-parity: venv
	$(PY) -m pytest -p no:cacheprovider tests/test_lines_parity_fixture.py
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-pycompat -p freefall-lines

test-clients: venv
	FREEFALL_PYTHON=$(abspath $(PY)) cargo test --locked --manifest-path $(CLIENTS)

test-windows:
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-windows

# The toolchain's own cargo and rustc, so a Homebrew Rust earlier on PATH is not used.
check-windows:
	RUSTFLAGS="-D warnings" RUSTC="$$(rustup which --toolchain $(RUST_TOOLCHAIN) rustc)" \
		"$$(rustup which --toolchain $(RUST_TOOLCHAIN) cargo)" check --locked --manifest-path $(CLIENTS) \
		--workspace --all-targets --target $(WINDOWS_TARGET)

test-linux:
	cargo test --locked --manifest-path $(CLIENTS) -p freefall-linux

check-linux:
	$(RUSTUP) toolchain install $(RUST_TOOLCHAIN) --profile minimal --target $(LINUX_TARGET) --no-self-update
	RUSTC="$$($(RUSTUP) which rustc --toolchain $(RUST_TOOLCHAIN))" CARGO_TARGET_DIR=clients/target/linux-check \
		"$$($(RUSTUP) which cargo --toolchain $(RUST_TOOLCHAIN))" check --locked --manifest-path $(CLIENTS) \
		-p freefall-linux -p freefall-client-core --target $(LINUX_TARGET) --tests

# Linux only: Xvfb, at-spi2-core and the GTK fixture (clients/linux/scripts/e2e.sh).
e2e-linux: venv
	FREEFALL_PYTHON=$(abspath $(PY)) clients/linux/scripts/e2e.sh

# Linux x86_64 only: builds .scratch/appimage/Freefall-x86_64.AppImage. Never publishes.
appimage-linux:
	clients/linux/packaging/build-appimage.sh

# Gate 6: the AppImage on fresh ubuntu:22.04 and ubuntu:24.04 containers,
# its brain with the fake model and its client with fake capture, ok=true
# (clients/linux/scripts/smoke-appimage.sh). Linux with Docker: a throwaway
# Linux machine, never this Mac. DOCKER="sudo docker" where needed.
APPIMAGE ?= .scratch/appimage/Freefall-x86_64.AppImage
DOCKER ?= docker
# By digest: the tags move with every Ubuntu update.
SMOKE_IMAGES := ubuntu:22.04@sha256:f8094bc50f643efc04935a4bc01e4050c7e117cfaefc6653c8215aa876f7762f ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
smoke-linux:
	@test -f "$(APPIMAGE)" || { echo "no $(APPIMAGE): make appimage-linux first, or pass APPIMAGE=<path>"; exit 2; }
	@for img in $(SMOKE_IMAGES); do \
		echo "== $$img"; \
		$(DOCKER) run --rm -v "$(abspath $(APPIMAGE))":/ff/Freefall.AppImage:ro \
			-v "$(abspath clients/linux/scripts/smoke-appimage.sh)":/ff/smoke.sh:ro \
			$$img sh /ff/smoke.sh /ff/Freefall.AppImage || exit 1; \
	done

build-clients:
	cargo build --locked --release --manifest-path $(CLIENTS)

# ---------------------------------------------------------------- CI gate (CONTRIBUTING.md: The merge gate)
# `make ci` runs what CI runs, in this order, and stops at the first problem.
# Each CI job runs one of the ci-* targets below (Windows jobs run the same
# pytest and cargo commands directly, since this Makefile uses .venv/bin).
# Tools are pinned and checksum-verified into .tools/ by scripts/ci/tools.sh;
# Rust comes from rustup's pinned toolchain, never a Homebrew cargo on PATH.
TOOLS_BIN := .tools/bin
TPY := .tools/venv/bin
# The pinned toolchain's own folder first on PATH, so cargo, rustc, clippy and
# rustfmt all come from it (a Homebrew Rust on PATH has no Windows std).
TOOLCHAIN_BIN = $(dir $(shell rustup which --toolchain $(RUST_TOOLCHAIN) cargo))
CARGO = PATH="$(TOOLCHAIN_BIN):$$PATH" cargo
# Report line coverage without a macOS-only floor.
COV_FAIL_UNDER := 0
# Own temp folder: the shared system one is cleaned up by other pytest runs on
# the same machine, which fails tests at setup.
PYTEST_ARGS := -p no:cacheprovider --basetemp .scratch/pytest-tmp
# These scans only use the standard library. Prefer an existing project
# interpreter, or the Python 3.11+ selected by the standalone CI job.
GATE_PY = $(firstword $(wildcard $(PY)) $(wildcard $(TPY)/python) python3)
LEAK_SCAN = $(GATE_PY) scripts/ci/gate.py leaks

.PHONY: ci tools fmt ci-lint ci-style ci-types ci-schema ci-python ci-rust ci-backtracking ci-security ci-secrets ci-deps ci-workflows ci-leaks ci-conflicts

ci: ci-lint ci-schema ci-python ci-rust ci-security
	@echo "make ci: PASS"

CI_TOOLS := tools-python tools-gitleaks tools-actionlint tools-cargo-deny
.PHONY: $(CI_TOOLS)
tools: $(CI_TOOLS)

$(CI_TOOLS):
	@scripts/ci/tools.sh $(@:tools-%=%)

fmt: tools-python
	$(TPY)/ruff check --fix .
	$(TPY)/ruff format .
	$(CARGO) fmt --manifest-path $(CLIENTS) --all

# Lint: ruff (rules in pyproject.toml), ruff format, cargo fmt; mypy reports only.
ci-lint: ci-style ci-types

ci-style: tools-python venv
	$(TPY)/ruff check .
	$(TPY)/ruff format --check .
	$(CARGO) fmt --manifest-path $(CLIENTS) --all --check

ci-types: tools-python venv
	@n=$$($(TPY)/mypy --python-executable $(PY) 2>&1 | grep -c ': error:' || true); \
		echo "mypy (report only, not a gate yet): $$n error(s) in src/"

# The protocol schema is valid JSON Schema and every example in it validates,
# and the brain's frames match it (tests/test_protocol_spec.py).
ci-schema: venv
	@mkdir -p .scratch  # --basetemp's parent: a fresh checkout has no .scratch yet
	$(PY) -m pytest $(PYTEST_ARGS) tests/test_protocol_spec.py

ci-python: venv
	@mkdir -p .scratch/coverage  # also --basetemp's parent (.scratch)
	$(PY) -m coverage run -m pytest $(PYTEST_ARGS)
	@echo "line coverage (%), floor $(COV_FAIL_UNDER):"
	$(PY) -m coverage report --format=total --fail-under=$(COV_FAIL_UNDER)
	# Confirm recall: every risky line asks, over-asks no higher than main's
	# (tests/e2e_macos/README.md, "Confirm recall").
	$(PY) scripts/confirm_recall.py --check --out .scratch/recall/ci.json

# The deny patterns' timing guard (clients/brain/gate/tests/backtracking.rs):
# BACKTRACKING=full (the default) times every case in full; BACKTRACKING=pr,
# which CI sets on pull requests, runs every case once at the cap and retries
# only what fails. Pushes to main and the nightly run take the full set.
BACKTRACKING ?= full

# Clippy with warnings as errors (also for the Windows backends from macOS and
# Linux), then every client test, end to end against the real brain.
ci-rust: venv
	$(CARGO) clippy --locked --manifest-path $(CLIENTS) --workspace --all-targets -- -D warnings
	@if ! rustup target list --toolchain $(RUST_TOOLCHAIN) --installed | grep -qx $(WINDOWS_TARGET); then \
		echo "missing: rustup target add $(WINDOWS_TARGET) --toolchain $(RUST_TOOLCHAIN)"; exit 1; fi
	$(CARGO) clippy --locked --manifest-path $(CLIENTS) --workspace --all-targets --target $(WINDOWS_TARGET) -- -D warnings
	FREEFALL_BACKTRACKING=$(BACKTRACKING) FREEFALL_PYTHON=$(abspath $(PY)) $(CARGO) test --locked --manifest-path $(CLIENTS)
	@$(MAKE) --no-print-directory ci-backtracking

# The timing guard alone, release build (debug builds skip it).
ci-backtracking:
	FREEFALL_BACKTRACKING=$(BACKTRACKING) $(CARGO) test --locked --release --manifest-path $(CLIENTS) -p freefall-gate --test backtracking

ci-security: ci-secrets ci-deps ci-workflows ci-leaks ci-conflicts

# Secrets anywhere in the git history (.gitleaksignore lists the reviewed false positives).
ci-secrets: tools-gitleaks
	$(TOOLS_BIN)/gitleaks detect --source . --no-banner --redact --exit-code 1

# Known vulnerabilities: every exact Python pin (pyproject.toml, all platforms
# and extras), the hashed brain lock, the CI tools' lock; then RustSec
# advisories, licenses and sources (crates.io only) with cargo-deny.
# The ignore on the two calls that cover Pillow: CVE-2026-137940
# (GHSA-rr9w-vmjp-9cg9, ImageMath crash), fixed upstream but in no release yet,
# and Freefall never uses ImageMath (public #2860). Remove together
# with the Pillow bump once a release with the fix ships; `gate.py
# audit-ignores` fails once it does, or once the pin moves with the ignore left.
ci-deps: tools-python tools-cargo-deny
	$(TPY)/python scripts/ci/gate.py pins --out .scratch/ci/pins.txt
	$(TPY)/python scripts/ci/gate.py audit-ignores --pip-audit $(TPY)/pip-audit
	$(TPY)/pip-audit --strict --progress-spinner off --no-deps --disable-pip --ignore-vuln CVE-2026-137940 -r .scratch/ci/pins.txt
	@if [ -f scripts/brain-lock.txt ]; then \
		$(TPY)/pip-audit --strict --progress-spinner off --require-hashes --disable-pip --ignore-vuln CVE-2026-137940 -r scripts/brain-lock.txt; fi
	$(TPY)/pip-audit --strict --progress-spinner off --require-hashes --disable-pip -r scripts/ci/requirements-tools.txt
	PATH="$(TOOLCHAIN_BIN):$$PATH" $(TOOLS_BIN)/cargo-deny --manifest-path $(CLIENTS) --locked check

# Workflows: actionlint, zizmor, and our policy (no pull_request_target
# except the PR quality check, actions pinned by commit, read-only token by
# default, a timeout on every job, no continue-on-error).
ci-workflows: tools-python tools-actionlint
	@sh scripts/ci/test_tools.sh
	$(TOOLS_BIN)/actionlint
	$(TPY)/zizmor --no-progress --min-severity low .github
	$(TPY)/python scripts/ci/gate.py workflows

ci-leaks:
	$(LEAK_SCAN)

# Merge conflict markers in any tracked text file, docs/ included (stdlib only).
ci-conflicts:
	$(GATE_PY) scripts/ci/gate.py conflicts

# End of speech to feedback, first action and first written answer, offline:
# fake model, fixture audio, a simulated FixtureApp, fixed seed.
# ARGS="--runs 5 --scenario search" for a quick look, ARGS="--replay" for the endpoint only.
.PHONY: bench-speed
bench-speed: venv
	$(PY) scripts/bench_speed.py $(ARGS)

# BENCHMARKS.md, rendered from the raw runs in benchmarks/ (never edit it by hand).
.PHONY: bench-report
bench-report: venv
	$(PY) scripts/bench_report.py

