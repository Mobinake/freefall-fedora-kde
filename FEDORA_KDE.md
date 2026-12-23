# Freefall for Fedora KDE Plasma (Wayland)

> **Community fork of [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall)** (MIT License).
> For official releases and upstream docs, always refer to [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall) and [`freefall.run`](https://freefall.run).

This fork focuses on running and hardening Freefall's Rust Linux client (`freefall-linux`) on **Fedora Linux 45 (KDE Plasma Desktop Edition)** with Wayland, PipeWire, and `xdg-desktop-portal-kde`.

## Tested Environment (Exact Components)

- **OS:** Fedora Linux 45 (KDE Plasma Desktop Edition)
- **Kernel / Architecture:** Linux `7.3.10-300.fc45.x86_64`, `x86_64`
- **Session / Desktop:** Wayland (`plasma.desktop`), KDE Plasma (`plasma-workspace` `6.8.4-2.fc45`), KWin (`kwin` `6.8.4-3.fc45`)
- **Portals:** `xdg-desktop-portal` `1.22.2-1.fc45`, `xdg-desktop-portal-kde` `6.8.4-2.fc45`, `xdg-desktop-portal-gtk` `1.15.3-6.fc45`
  - `ScreenCast` v6, `RemoteDesktop` v2, `GlobalShortcuts` v2, `InputCapture` v2, `Clipboard` v1
- **PipeWire / WirePlumber:** `pipewire` `1.6.12-1.fc45`, `pipewire-libs` `1.6.12-1.fc45`, `wireplumber` `0.5.19-1.fc45`
- **Accessibility / D-Bus / Runtime:** `at-spi2-core` `2.62.2-1.fc45`, `dbus-daemon` `1.16.6-1.fc45`, `glibc` `2.44-3.fc45`, `fuse-libs` `2.9.9-26.fc45`, `fuse3-libs` `3.18.3-1.fc45`
- **MAC:** SELinux `Enforcing`

## What This Fork Fixes

Based on upstream `main` (`9c4912d`):

1. **Post-startup PipeWire stream loss (`pw.rs`, `portal_dbus.rs`):** Records `StreamState::Error` and unexpected `StreamState::Unconnected` after `Streaming` so `PortalCapture::grab()` stops returning frozen frames when a window closes, a monitor unplugs, or KWin restarts. Expected shutdown during `Drop` is ignored.
2. **Stale negotiated format state (`pw.rs`):** Resets `format`, `size`, and `linear` in `param_changed` when a `Format` param is cleared (`None`) or fails to parse.
3. **Clearer first-frame timeout diagnostics (`portal.rs`, `pw.rs`):** Records the last pre-first-frame drop reason (unsupported format, empty dimensions, missing data planes, non-linear DMA-BUF modifier, failed `read_dmabuf`, undersized buffer) and appends it to the 5 s timeout message.
4. **Safer `SelectSources` fallback (`portal.rs`, `portal_dbus.rs`):** Avoids retrying `SelectSources` without `cursor_mode` after cancellation, timeouts, or portal disconnects.
5. **Preserve valid `restore_token` files and avoid stale `.tmp` collisions (`restore.rs`, `portal_dbus.rs`):** Prefixes `OpenPipeWireRemote` errors and keeps saved tokens on unrelated failures (timeouts, disconnects, `OpenPipeWireRemote`, `"Private mode needs a window"`); adds a monotonic sequence and timestamp suffix to temp filenames.
6. **Symlink hardening (`restore.rs`, `stopfile.rs`):** Shares `restore::private_dir` with `stopfile.rs` and rejects symlinks via `symlink_metadata` before `set_permissions(0o700)`; `stopfile::check` accepts and removes only regular files.

> The minimal, zero-overlap subset of fixes (items 1, 5, and 6) is also kept on branch [`fix/wayland-restore-stopfile-stream-loss`](https://github.com/Mobinake/freefall-fedora-kde/tree/fix/wayland-restore-stopfile-stream-loss) for contributing back to `walidboulanouar/freefall`.

## Related Upstream PRs Worth Tracking

This fork intentionally avoids duplicating work already open upstream:

- [`#405`](https://github.com/walidboulanouar/freefall/pull/405) — `local_platform()` returning `"linux"` and Linux `freefall doctor` checks
- [`#1857`](https://github.com/walidboulanouar/freefall/pull/1857), [`#2005`](https://github.com/walidboulanouar/freefall/pull/2005), [`#2277`](https://github.com/walidboulanouar/freefall/pull/2277) — DMA-BUF `maxsize` / `mapoffset` (e.g. niri on Fedora 45)
- [`#1222`](https://github.com/walidboulanouar/freefall/pull/1222) — linking capture by `pipewire-serial`
- [`#1705`](https://github.com/walidboulanouar/freefall/pull/1705) — `SPA_PARAM_Buffers` negotiation and startup disconnect handling
- [`#1486`](https://github.com/walidboulanouar/freefall/pull/1486), [`#2062`](https://github.com/walidboulanouar/freefall/pull/2062), [`#2381`](https://github.com/walidboulanouar/freefall/pull/2381) — `SelectSources` cancellation and `AvailableCursorModes`
- [`#1999`](https://github.com/walidboulanouar/freefall/pull/1999) — COSMIC framerate, `last_drop` tracking, and `param_changed` hardening
- [`#1684`](https://github.com/walidboulanouar/freefall/pull/1684) — `GlobalShortcuts` `Session::Closed` lifecycle

## Fedora 45 KDE Setup

### Runtime packages

```bash
sudo dnf install pipewire-libs xdg-desktop-portal-kde at-spi2-core fuse-libs
```

### Build from source (native Fedora)

```bash
sudo dnf install pipewire-devel clang pkg-config
rustup toolchain install 1.98.1 --component clippy,rustfmt
cargo build --locked --release --manifest-path clients/Cargo.toml -p freefall-linux --features pipewire
```

### Test offline in Docker (without installing Rust or `-devel` packages on the host)

```bash
docker run --rm --security-opt label=disable \
  -v "$PWD":/work:ro \
  -v freefall-cargo-cache:/usr/local/cargo/registry \
  -v freefall-target-cache:/tmp/target \
  -e CARGO_TARGET_DIR=/tmp/target \
  rust:1.98.1-slim sh -eu -c '
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends pkg-config libpipewire-0.3-dev clang libclang-dev >/dev/null
    cargo test --locked --manifest-path /work/clients/Cargo.toml -p freefall-linux --features pipewire --lib
    cargo test --locked --manifest-path /work/clients/Cargo.toml -p freefall-linux --features pipewire --test bare_launch
  '
```

## Verification Status

Offline checks run in `rust:1.98.1-slim` with `pkg-config`, `libpipewire-0.3-dev`, `clang`, and `libclang-dev`:

- `cargo fmt --manifest-path clients/Cargo.toml --all -- --check` — passed
- `cargo clippy --locked --manifest-path clients/Cargo.toml -p freefall-linux --all-targets -- -D warnings` — passed (0 warnings)
- `cargo clippy --locked --manifest-path clients/Cargo.toml -p freefall-linux --all-targets --features pipewire -- -D warnings` — passed (0 warnings)
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-linux --lib` — **90 passed, 0 failed**
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-linux --features pipewire --lib` — **93 passed, 0 failed**
- `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-linux --features pipewire --test bare_launch` — **1 passed, 0 failed**
- `python3 scripts/ci/gate.py leaks` — passed (`leaks: ok`)

Interactive capture against a live `kwin_wayland` + `xdg-desktop-portal-kde` session has not been run yet.
