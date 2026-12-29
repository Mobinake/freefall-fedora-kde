[Overview](../../README.md) · [What's New](whats-new.md) · **Install & Build** · [Usage & Features](usage-and-features.md) · [Fedora KDE Matrix](../../FEDORA_KDE.md)

# Install, AppImage & Build

## 1. Download the Prebuilt Linux AppImage

Prebuilt releases live on [`Mobinake/freefall-fedora-kde/releases`](https://github.com/Mobinake/freefall-fedora-kde/releases/latest). The AppImage bundles `freefall-linux` (with PipeWire), CPython `3.12.16`, the PySide6 GUI scripts, and pinned ONNX Runtime for optional local PII redaction.

```bash
curl -fLO https://github.com/Mobinake/freefall-fedora-kde/releases/latest/download/Freefall-linux-x86_64.AppImage
curl -fLO https://github.com/Mobinake/freefall-fedora-kde/releases/latest/download/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS
chmod +x Freefall-linux-x86_64.AppImage
```

Expected output from `sha256sum`:

```text
Freefall-linux-x86_64.AppImage: OK
```

> Delete the file if the checksum fails or is missing from `SHA256SUMS`.

## 2. Runtime Dependencies

### Fedora 45 (KDE Plasma / Wayland)

```bash
sudo dnf install pipewire-libs xdg-desktop-portal-kde at-spi2-core python3-pyside6
```

- `fuse3-libs` ships by default on Fedora Desktop and runs the static type2 AppImage runtime.
- `python3-pyside6` is only needed for the floating desktop GUI (`gui` / default launch); CLI/headless usage works without it.
- Optional for voice input/output: `pipewire-utils` (`pw-record`, `pw-play`).

### Other Linux Distributions

Ensure these host components are installed:

- `libpipewire-0.3.so.0` and a running PipeWire session
- `xdg-desktop-portal` plus your compositor backend (`xdg-desktop-portal-kde` on KDE Plasma; note that `xdg-desktop-portal-hyprland` lacks `RemoteDesktop`, so Drive mode is unavailable there while Dry-run, Guide, and Private Background work)
- `at-spi2-core` and D-Bus session bus
- `PySide6` (Qt 6) on `/usr/bin/python3` for the floating GUI

## 3. KDE Plasma Menu Launcher & `Meta+Esc` Shortcut

Clone or grab `clients/linux/packaging/install-desktop.sh` and `freefall.svg`, then point the installer at your downloaded AppImage:

```bash
./clients/linux/packaging/install-desktop.sh --appimage /path/to/Freefall-linux-x86_64.AppImage
```

This idempotently:
1. Installs SVG + `32..512` PNG icons into `~/.local/share/icons/hicolor/`.
2. Writes `~/.local/share/applications/ai.freefall.app.desktop` (`Exec=... gui`, `StartupWMClass=ai.freefall.app`).
3. Clears stale `~/.cache/icon-cache.kcache` and refreshes `gtk-update-icon-cache`, `update-desktop-database`, and `kbuildsycoca6 --noincremental` across detected locales.
4. Registers the app identity needed by KWin / `xdg-desktop-portal-kde` for native `Meta+Esc` GlobalShortcuts.

## 4. Build the AppImage from Source (Docker)

No Rust toolchain or `-devel` packages are needed on the host. Mount the repository at `/freefall-src` (avoid `/work` or `/root`, which collide with strict literal path-leak checks):

```bash
docker run --rm --security-opt label=disable \
  -v "$PWD":/freefall-src \
  -e HOME=/freefall-builder-home \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  rust:1.98.1-slim sh -eu -c '
    mkdir -p "$HOME"
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends \
      pkg-config libpipewire-0.3-dev clang libclang-dev curl ca-certificates file librsvg2-bin >/dev/null
    /freefall-src/clients/linux/packaging/build-appimage.sh
    chown -R "$HOST_UID:$HOST_GID" /freefall-src/.scratch/appimage
  '
```

Output: `.scratch/appimage/Freefall-x86_64.AppImage` (~109 MB, zstd-compressed, bundled CPython `3.12.16`, `freefall-linux` with `--features pipewire`, and `[pii-redact]` ONNX Runtime).

If you built locally, install the desktop entry with the default path:

```bash
./clients/linux/packaging/install-desktop.sh
```

## 5. Build Native Fedora 45 RPM / COPR Packages

For Fedora 45 KDE Plasma, `clients/linux/packaging/rpm/freefall-fedora-kde.spec` builds a native RPM using system `qt6-qtwayland`, `layer-shell-qt`, `python3-pyside6`, `pipewire-libs`, `xdg-desktop-portal-kde`, `at-spi2-core`, and `wl-clipboard`. The portable AppImage (`build-appimage.sh`) remains supported as a secondary artifact.

Run the containerized build script (requires Docker; builds inside `fedora:45` and writes `.rpm` + `.src.rpm` to `.scratch/rpm/` without modifying host files):

```bash
./clients/linux/packaging/rpm/build-rpm.sh
```

What the RPM installs:

- `/usr/bin/freefall-linux` (built `--locked --release --features pipewire`, enabling PipeWire capture and `libei` / `ConnectToEIS`)
- `/usr/bin/freefall-gui` (launches `/usr/bin/python3` with the installed GUI and `freefall` Python package)
- `/usr/share/applications/ai.freefall.app.desktop` (`Exec=/usr/bin/freefall-gui`) and hicolor icons (`32..512` PNG + `scalable/apps/freefall.svg`)
- `/usr/share/freefall/pipewire/freefall-aec.conf` (PipeWire WebRTC acoustic echo cancellation template)
- `freefall` Python brain package and `clients/linux/gui/*.py` modules

Install on Fedora 45:

```bash
sudo dnf install ./.scratch/rpm/freefall-fedora-kde-*.x86_64.rpm
```

Optional PipeWire WebRTC AEC setup after installing the RPM:

```bash
mkdir -p ~/.config/pipewire/pipewire.conf.d
cp /usr/share/freefall/pipewire/freefall-aec.conf ~/.config/pipewire/pipewire.conf.d/
systemctl --user restart pipewire
```

For Fedora COPR / `mock` offline builds, `build-rpm.sh` creates a self-contained `.src.rpm` with vendored Rust crates (`Source1`). Pass `--no-vendor` to `build-rpm.sh` (or `--without vendor` to `rpmbuild`) to skip crate vendoring.

## 6. Quick Diagnostics & Troubleshooting

```bash
# Check Wayland/X11, PipeWire, portal, AT-SPI, API keys, and PII model status
./Freefall-linux-x86_64.AppImage doctor

# Offline dry-run smoke test (no API key or screen share needed)
FREEFALL_PROVIDER=fake:demo FREEFALL_DECIDER=local \
  ./Freefall-linux-x86_64.AppImage --fake --mode dry-run --text "hello"

# Stop a running instance from any desktop or keyboard shortcut binding
./Freefall-linux-x86_64.AppImage stop
```

- **GUI log:** redacted rotating log stored at `~/.local/share/freefall/gui.log`.
- **Force native Wayland Qt backend:** pass `--wayland` (the floating pill defaults to XWayland `xcb` for reliable always-on-top dragging on Plasma).
- **Reset remembered screen share:** delete the matching file under `~/.freefall/portal-restore/` (the client prints its path when reusing a saved share).
