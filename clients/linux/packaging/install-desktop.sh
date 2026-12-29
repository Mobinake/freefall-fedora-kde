#!/usr/bin/env bash
# Install Freefall's desktop entry, SVG icon, and multi-size raster PNG icons
# into the current user's XDG data directory, and refresh freedesktop / KDE
# Plasma icon and sycoca caches.
#
# Usage:
#   clients/linux/packaging/install-desktop.sh [--appimage PATH] [--install-aec]
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
APPIMAGE="$ROOT/.scratch/appimage/Freefall-x86_64.AppImage"
ICON_SVG="$ROOT/clients/linux/packaging/freefall.svg"
AEC_CONF="$ROOT/clients/linux/packaging/freefall-aec.conf"
ICON_SIZES=(32 48 64 128 256 512)
INSTALL_AEC=0

usage() {
  cat <<'EOF'
Usage: install-desktop.sh [--appimage PATH] [--install-aec]

Options:
  --appimage PATH  Path to Freefall-x86_64.AppImage
                   (default: <repo>/.scratch/appimage/Freefall-x86_64.AppImage)
  --install-aec    Install PipeWire WebRTC echo-cancellation config into
                   ~/.config/pipewire/pipewire.conf.d/freefall-aec.conf
  -h, --help       Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --appimage)
      if [ $# -lt 2 ]; then
        echo "error: --appimage requires a path" >&2
        exit 2
      fi
      APPIMAGE="$2"
      shift 2
      ;;
    --appimage=*)
      APPIMAGE="${1#--appimage=}"
      shift
      ;;
    --install-aec)
      INSTALL_AEC=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ ! -f "$ICON_SVG" ]; then
  echo "error: icon SVG not found: $ICON_SVG" >&2
  exit 1
fi

if [ ! -f "$APPIMAGE" ]; then
  echo "error: AppImage not found: $APPIMAGE" >&2
  echo "Build it first or pass --appimage PATH." >&2
  exit 1
fi

if command -v realpath >/dev/null 2>&1; then
  APPIMAGE_ABS=$(realpath "$APPIMAGE")
else
  APPIMAGE_ABS=$(readlink -f "$APPIMAGE")
fi

# Format Exec= value according to the FreeDesktop Desktop Entry specification.
escape_exec_arg() {
  local val="$1"
  val="${val//%/%%}"
  if [[ "$val" =~ [^A-Za-z0-9._/@:+=-] ]]; then
    val="${val//\\/\\\\}"
    val="${val//\"/\\\"}"
    val="${val//\`/\\\`}"
    val="${val//\$/\\\$}"
    printf '"%s"' "$val"
  else
    printf '%s' "$val"
  fi
}

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
HICOLOR_DIR="$DATA_HOME/icons/hicolor"
APPS_DIR="$DATA_HOME/applications"
DESKTOP_FILE="$APPS_DIR/ai.freefall.app.desktop"

TMP_DIR=$(mktemp -d)
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

render_png() {
  local sz="$1"
  local out="$2"

  if command -v rsvg-convert >/dev/null 2>&1; then
    if rsvg-convert -w "$sz" -h "$sz" -o "$out" "$ICON_SVG" && [ -s "$out" ]; then
      echo "rsvg-convert"
      return 0
    fi
    rm -f "$out"
  fi

  if command -v magick >/dev/null 2>&1; then
    if magick -background none "$ICON_SVG" -resize "${sz}x${sz}" "$out" && [ -s "$out" ]; then
      echo "magick"
      return 0
    fi
    rm -f "$out"
  fi

  if command -v python3 >/dev/null 2>&1; then
    if QT_QPA_PLATFORM=offscreen python3 - "$ICON_SVG" "$out" "$sz" <<'PY' 2>/dev/null && [ -s "$out" ]
import sys
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

svg_path, out_path, size_str = sys.argv[1], sys.argv[2], sys.argv[3]
size = int(size_str)
app = QGuiApplication.instance() or QGuiApplication([])
renderer = QSvgRenderer(svg_path)
if not renderer.isValid():
    sys.exit(1)
image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
image.fill(Qt.GlobalColor.transparent)
painter = QPainter(image)
renderer.render(painter)
painter.end()
if not image.save(out_path, "PNG"):
    sys.exit(1)
PY
    then
      echo "PySide6.QtSvg"
      return 0
    fi
    rm -f "$out"
  fi

  return 1
}

echo "1/4 Installing SVG icon"
install -Dm 0644 "$ICON_SVG" "$HICOLOR_DIR/scalable/apps/freefall.svg"

echo "2/4 Rendering and installing raster PNG icons"
USED_RENDERER=""
for sz in "${ICON_SIZES[@]}"; do
  tmp_png="$TMP_DIR/freefall-${sz}.png"
  if ! renderer=$(render_png "$sz" "$tmp_png"); then
    echo "error: failed to render ${sz}x${sz} PNG icon (install rsvg-convert, magick, or PySide6)" >&2
    exit 1
  fi
  if [ ! -s "$tmp_png" ]; then
    echo "error: rendered ${sz}x${sz} PNG icon is empty" >&2
    exit 1
  fi
  install -Dm 0644 "$tmp_png" "$HICOLOR_DIR/${sz}x${sz}/apps/freefall.png"
  USED_RENDERER="$renderer"
done
echo "   installed sizes: ${ICON_SIZES[*]} (via $USED_RENDERER)"

echo "3/4 Installing desktop entry: $DESKTOP_FILE"
EXEC_APPIMAGE=$(escape_exec_arg "$APPIMAGE_ABS")
TMP_DESKTOP="$TMP_DIR/ai.freefall.app.desktop"
cat >"$TMP_DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Name=Freefall
Comment=Floating computer-use agent for Linux (Wayland & PipeWire)
Exec=${EXEC_APPIMAGE} gui
Icon=freefall
Terminal=false
Categories=Utility;
StartupWMClass=ai.freefall.app
StartupNotify=false
Keywords=ai;agent;voice;automation;skydive;live;
EOF
install -Dm 0644 "$TMP_DESKTOP" "$DESKTOP_FILE"

if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "$DESKTOP_FILE"
fi

echo "4/4 Refreshing desktop and KDE icon caches"
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$HICOLOR_DIR" >/dev/null 2>&1 || true
fi

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
fi

if [ -f "$CACHE_HOME/icon-cache.kcache" ]; then
  rm -f "$CACHE_HOME/icon-cache.kcache"
  echo "   removed stale KDE icon cache: $CACHE_HOME/icon-cache.kcache"
fi

resolve_installed_locale() {
  local tag="$1"
  local available
  available=$(locale -a 2>/dev/null || true)
  [ -n "$available" ] || return 1

  local exact
  exact=$(printf '%s\n' "$available" | grep -Exi "${tag}(\.utf-?8)?" | head -n 1 || true)
  if [ -n "$exact" ]; then
    printf '%s' "$exact"
    return 0
  fi

  local prefixed
  prefixed=$(printf '%s\n' "$available" | grep -Ei "^${tag}_[^.]+(\.utf-?8)$" | head -n 1 || true)
  if [ -n "$prefixed" ]; then
    printf '%s' "$prefixed"
    return 0
  fi

  prefixed=$(printf '%s\n' "$available" | grep -Ei "^${tag}_" | head -n 1 || true)
  if [ -n "$prefixed" ]; then
    printf '%s' "$prefixed"
    return 0
  fi

  return 1
}

if command -v kbuildsycoca6 >/dev/null 2>&1; then
  kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
  seen_locales=" "
  for cache_file in "$CACHE_HOME"/ksycoca6_*; do
    [ -e "$cache_file" ] || continue
    base=$(basename "$cache_file")
    rest="${base#ksycoca6_}"
    lang_tag="${rest%_*}"
    [ -n "$lang_tag" ] || continue
    case "$seen_locales" in
      *" ${lang_tag} "*) continue ;;
    esac
    seen_locales="${seen_locales}${lang_tag} "
    if matched_locale=$(resolve_installed_locale "$lang_tag"); then
      LC_ALL="$matched_locale" LANG="$matched_locale" LANGUAGE="$lang_tag" \
        kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
      echo "   refreshed KDE sycoca cache for locale: $lang_tag ($matched_locale)"
    fi
  done
fi

if [ "$INSTALL_AEC" -eq 1 ]; then
  if [ ! -f "$AEC_CONF" ]; then
    echo "error: PipeWire AEC config not found: $AEC_CONF" >&2
    exit 1
  fi
  CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
  PW_CONF_DEST="$CONFIG_HOME/pipewire/pipewire.conf.d/freefall-aec.conf"
  echo "Installing PipeWire WebRTC AEC config: $PW_CONF_DEST"
  install -Dm 0644 "$AEC_CONF" "$PW_CONF_DEST"
  if command -v systemctl >/dev/null 2>&1; then
    systemctl --user restart pipewire >/dev/null 2>&1 || true
  fi
fi

echo "Done: Freefall desktop entry and icons installed."
