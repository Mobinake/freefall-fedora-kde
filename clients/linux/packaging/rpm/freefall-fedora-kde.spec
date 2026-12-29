%global debug_package %{nil}
%bcond_without vendor

Name:           freefall-fedora-kde
Version:        0.3.1
Release:        1%{?dist}
Summary:        Floating computer-use agent for Fedora KDE Plasma (Wayland & PipeWire)

License:        MIT
URL:            https://github.com/Mobinake/freefall-fedora-kde
Source0:        %{name}-%{version}.tar.gz
%if %{with vendor}
Source1:        %{name}-%{version}-vendor.tar.gz
%endif

ExclusiveArch:  x86_64 aarch64

BuildRequires:  cargo
BuildRequires:  rust
BuildRequires:  pipewire-devel
BuildRequires:  clang-devel
BuildRequires:  pkgconf-pkg-config
BuildRequires:  libxkbcommon-devel
BuildRequires:  python3-devel
BuildRequires:  librsvg2-tools
BuildRequires:  desktop-file-utils

Requires:       pipewire-libs
Requires:       xdg-desktop-portal-kde
Requires:       at-spi2-core
Requires:       qt6-qtwayland
Requires:       layer-shell-qt
Requires:       python3-pyside6
Requires:       wl-clipboard
Recommends:     pipewire-utils

%description
Freefall is an open-source, model-agnostic voice-and-screen computer-use agent.
This Fedora KDE Plasma edition packages the native Rust Wayland, PipeWire, and
libei client (freefall-linux), the native Wayland layer-shell-qt PySide6
floating GUI (freefall-gui), the Python brain package (freefall), desktop
integration assets, and a PipeWire WebRTC acoustic echo cancellation template.

%prep
%if %{with vendor}
%setup -q -a 1
%else
%setup -q
%endif

%build
CARGO_HOME_DIR="${CARGO_HOME:-$HOME/.cargo}"
BUILD_ROOT_DIR="$(pwd)"

%if %{with vendor}
mkdir -p .cargo
cat > .cargo/config.toml <<'EOF'
[source.crates-io]
replace-with = "vendored-sources"

[source.vendored-sources]
directory = "vendor"
EOF
CARGO_OFFLINE="--offline"
%else
CARGO_OFFLINE=""
%endif

# Remap build-machine, cargo, and source paths so none leak into freefall-linux.
printf -v CARGO_ENCODED_RUSTFLAGS '%s\037%s\037%s\037%s' \
  "--remap-path-prefix=${HOME}=/build-home" \
  "--remap-path-prefix=${CARGO_HOME_DIR}=/cargo" \
  "--remap-path-prefix=${BUILD_ROOT_DIR}=/freefall" \
  "--remap-path-prefix=%{_topdir}=/rpmbuild"
export CARGO_ENCODED_RUSTFLAGS

cargo build \
  ${CARGO_OFFLINE} \
  --locked \
  --release \
  --manifest-path clients/Cargo.toml \
  -p freefall-linux \
  --features pipewire

%install
# 1. Native Rust Linux client (built with pipewire + eis)
install -Dm 0755 clients/target/release/freefall-linux %{buildroot}%{_bindir}/freefall-linux

# 2. Python brain package (src/freefall -> %{python3_sitelib}/freefall)
install -d %{buildroot}%{python3_sitelib}/freefall
find src/freefall -type d -name '__pycache__' -prune -o -type f \( -name '*.py' -o -name '*.json' \) -print | while IFS= read -r src_file; do
  rel_path="${src_file#src/freefall/}"
  install -Dm 0644 "${src_file}" "%{buildroot}%{python3_sitelib}/freefall/${rel_path}"
done

# 3. PySide6 GUI modules (clients/linux/gui/*.py excluding test_*.py)
install -d %{buildroot}%{_datadir}/freefall/gui
for gui_file in clients/linux/gui/*.py; do
  [ -e "${gui_file}" ] || continue
  base_name="$(basename "${gui_file}")"
  case "${base_name}" in
    test_*.py) continue ;;
  esac
  install -Dm 0644 "${gui_file}" "%{buildroot}%{_datadir}/freefall/gui/${base_name}"
done

# 4. Internal backend launcher for doctor, brain, and client orchestration
install -d %{buildroot}%{_libexecdir}/freefall
cat > %{buildroot}%{_libexecdir}/freefall/freefall-launcher <<'EOF'
#!/bin/sh
set -eu
PY="${FREEFALL_BRAIN_PYTHON:-/usr/bin/python3}"
CLIENT="%{_bindir}/freefall-linux"
DEFAULT_BRAIN="ws://127.0.0.1:8765/v1/session"
export PYTHONPATH="%{python3_sitelib}:%{_datadir}/freefall/gui${PYTHONPATH:+:$PYTHONPATH}"

brain() {
  exec "$PY" -c 'import sys; from freefall.cli import main; sys.argv[0] = "freefall-brain"; sys.exit(main())' serve --host 127.0.0.1 "$@"
}

listening() {
  "$PY" -c 'import socket, sys; s = socket.socket(); s.settimeout(0.3); sys.exit(s.connect_ex(("127.0.0.1", 8765)))'
}

wait_for_brain() {
  i=0
  until listening; do
    i=$((i + 1))
    if [ -n "${BRAIN:-}" ] && ! kill -0 "$BRAIN" 2>/dev/null; then
      echo "the brain did not start: it exited before listening on 127.0.0.1:8765" >&2
      exit 1
    fi
    if [ "$i" -gt 100 ]; then
      echo "Timed out waiting for 127.0.0.1:8765. Check the freefall brain output and retry." >&2
      exit 1
    fi
    sleep 0.1
  done
}

custom_brain() {
  endpoint="$DEFAULT_BRAIN"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --brain)
        [ "$#" -ge 2 ] || return 1
        endpoint="$2"
        shift
        ;;
      --text|--mode|--private|--seconds|--max-width|--mouse-speed)
        [ "$#" -ge 2 ] || return 1
        shift
        ;;
    esac
    shift
  done
  [ "$endpoint" != "$DEFAULT_BRAIN" ]
}

BRAIN=
case "${1:-}" in
  brain) shift; brain "$@" ;;
  client) shift; exec "$CLIENT" "$@" ;;
  doctor) shift; exec "$PY" -c 'import sys; from freefall.cli import main; sys.argv[0] = "freefall-brain"; sys.exit(main())' doctor "$@" ;;
  pii-model) shift; exec "$PY" -c 'import sys; from freefall.cli import main; sys.argv[0] = "freefall-brain"; sys.exit(main())' pii-model "$@" ;;
  gui) shift; exec "%{_bindir}/freefall-gui" "$@" ;;
  stop|--help|-h) exec "$CLIENT" "$@" ;;
esac

unset FREEFALL_OWNER_TOKEN FREEFALL_OWNER_BRAIN
if custom_brain "$@" || listening; then
  exec "$CLIENT" "$@"
fi

CLIENT_PID=
owned() {
  [ -n "$1" ] && [ "$(sed -n 's/^PPid:[[:space:]]*//p' "/proc/$1/status" 2>/dev/null)" = "$$" ]
}
cleanup() {
  trap '' INT TERM
  for pid in "$CLIENT_PID" "$BRAIN" "${!:-}"; do
    if owned "$pid"; then kill "$pid" 2>/dev/null || true; fi
  done
  for pid in "$CLIENT_PID" "$BRAIN" "${!:-}"; do
    [ -z "$pid" ] || wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

FREEFALL_OWNER_TOKEN=$("$PY" -c 'import secrets; print(secrets.token_hex(32))')
FREEFALL_OWNER_BRAIN="$DEFAULT_BRAIN"
export FREEFALL_OWNER_TOKEN FREEFALL_OWNER_BRAIN
( brain --only-named-hosted ) >&2 &
BRAIN=$!
wait_for_brain

if (exec 3<&0) 2>/dev/null; then
  {
    "$CLIENT" "$@" <&3 3<&- &
    CLIENT_PID=$!
  } 3<&0
else
  "$CLIENT" "$@" </dev/null &
  CLIENT_PID=$!
fi
status=0
wait "$CLIENT_PID" || status=$?
CLIENT_PID=
exit "$status"
EOF
chmod 0755 %{buildroot}%{_libexecdir}/freefall/freefall-launcher

# 5. Clean GUI launcher invoking system /usr/bin/python3 with installed GUI + brain
cat > %{buildroot}%{_bindir}/freefall-gui <<'EOF'
#!/bin/sh
set -eu
export PYTHONPATH="%{python3_sitelib}:%{_datadir}/freefall/gui${PYTHONPATH:+:$PYTHONPATH}"
if [ -z "${FREEFALL_APPIMAGE:-}" ] && [ -x "%{_libexecdir}/freefall/freefall-launcher" ]; then
  export FREEFALL_APPIMAGE="%{_libexecdir}/freefall/freefall-launcher"
fi
exec /usr/bin/python3 "%{_datadir}/freefall/gui/freefall_gui.py" "$@"
EOF
chmod 0755 %{buildroot}%{_bindir}/freefall-gui

# 6. Desktop entry (Exec=/usr/bin/freefall-gui)
install -d %{buildroot}%{_datadir}/applications
sed -e 's|^Exec=.*$|Exec=%{_bindir}/freefall-gui|' \
  clients/linux/packaging/freefall.desktop \
  > %{buildroot}%{_datadir}/applications/ai.freefall.app.desktop
chmod 0644 %{buildroot}%{_datadir}/applications/ai.freefall.app.desktop

# 7. Hicolor icons (32..512 raster PNGs + scalable SVG)
install -Dm 0644 clients/linux/packaging/freefall.svg \
  %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/freefall.svg
for sz in 32 48 64 128 256 512; do
  icon_dir="%{buildroot}%{_datadir}/icons/hicolor/${sz}x${sz}/apps"
  install -d "${icon_dir}"
  if command -v rsvg-convert >/dev/null 2>&1; then
    rsvg-convert -w "${sz}" -h "${sz}" -o "${icon_dir}/freefall.png" clients/linux/packaging/freefall.svg
  elif command -v magick >/dev/null 2>&1; then
    magick -background none clients/linux/packaging/freefall.svg -resize "${sz}x${sz}" "${icon_dir}/freefall.png"
  else
    echo "error: neither rsvg-convert nor magick found to render ${sz}x${sz} icon" >&2
    exit 1
  fi
  chmod 0644 "${icon_dir}/freefall.png"
  test -s "${icon_dir}/freefall.png"
done

# 8. PipeWire WebRTC AEC template
install -Dm 0644 clients/linux/packaging/freefall-aec.conf \
  %{buildroot}%{_datadir}/freefall/pipewire/freefall-aec.conf

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/ai.freefall.app.desktop
sh -n %{buildroot}%{_bindir}/freefall-gui
sh -n %{buildroot}%{_libexecdir}/freefall/freefall-launcher
test -x %{buildroot}%{_bindir}/freefall-linux
! find %{buildroot}%{_datadir}/freefall/gui -name 'test_*.py' | grep -q .

%files
%license LICENSE
%doc README.md FEDORA_KDE.md
%{_bindir}/freefall-linux
%{_bindir}/freefall-gui
%dir %{_libexecdir}/freefall
%{_libexecdir}/freefall/freefall-launcher
%{_datadir}/applications/ai.freefall.app.desktop
%{_datadir}/icons/hicolor/scalable/apps/freefall.svg
%{_datadir}/icons/hicolor/32x32/apps/freefall.png
%{_datadir}/icons/hicolor/48x48/apps/freefall.png
%{_datadir}/icons/hicolor/64x64/apps/freefall.png
%{_datadir}/icons/hicolor/128x128/apps/freefall.png
%{_datadir}/icons/hicolor/256x256/apps/freefall.png
%{_datadir}/icons/hicolor/512x512/apps/freefall.png
%dir %{_datadir}/freefall
%{_datadir}/freefall/gui/
%{_datadir}/freefall/pipewire/
%{python3_sitelib}/freefall/

%changelog
* Mon Dec 28 2026 Freefall Contributors <noreply@users.noreply.github.com> - 0.3.1-1
- Initial native Fedora 45 KDE Plasma RPM packaging (freefall-linux with PipeWire/libei, Wayland layer-shell-qt GUI, Python brain, desktop entry, hicolor icons, and PipeWire WebRTC AEC template).
