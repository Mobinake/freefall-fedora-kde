#!/usr/bin/env bash
# Build Fedora 45 RPM and SRPM packages for Freefall inside a fedora:45 Docker
# container (or directly inside an already-prepared Fedora build environment).
#
# Outputs .rpm and .src.rpm under .scratch/rpm/ without modifying host system
# directories, installed packages, or user configuration.
#
# Usage:
#   clients/linux/packaging/rpm/build-rpm.sh [--no-vendor] [--in-container]
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../../../.." && pwd)
SPEC="$ROOT/clients/linux/packaging/rpm/freefall-fedora-kde.spec"
NO_VENDOR=0
IN_CONTAINER=0
DOCKER="${DOCKER:-docker}"
IMAGE="${FREEFALL_RPM_IMAGE:-fedora:45}"

usage() {
  cat <<'EOF'
Usage: build-rpm.sh [--no-vendor] [--in-container]

Options:
  --no-vendor     Build without vendoring Rust crates (requires network in rpmbuild)
  --in-container  Execute rpmbuild directly in the current Fedora environment
  -h, --help      Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-vendor)
      NO_VENDOR=1
      shift
      ;;
    --in-container)
      IN_CONTAINER=1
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

if [ ! -f "$SPEC" ]; then
  echo "error: RPM spec not found: $SPEC" >&2
  exit 1
fi

if [ "$IN_CONTAINER" -eq 0 ]; then
  if [ "$(uname -s)" != "Linux" ]; then
    echo "error: build-rpm.sh runs on Linux only" >&2
    exit 2
  fi
  if ! command -v "$DOCKER" >/dev/null 2>&1; then
    echo "error: docker not found (set DOCKER=... or run inside fedora:45 with --in-container)" >&2
    exit 1
  fi

  if [ -w "$ROOT" ] && { [ ! -e "$ROOT/.scratch" ] || [ -w "$ROOT/.scratch" ]; }; then
    mkdir -p "$ROOT/.scratch/rpm" "$ROOT/.scratch/cargo-home"
  fi
  CONTAINER_ARGS=(/freefall-src/clients/linux/packaging/rpm/build-rpm.sh --in-container)
  if [ "$NO_VENDOR" -eq 1 ]; then
    CONTAINER_ARGS+=(--no-vendor)
  fi

  # Mount at /freefall-src with isolated HOME/CARGO_HOME so host paths never enter the build.
  exec "$DOCKER" run --rm --security-opt label=disable \
    -v "$ROOT:/freefall-src" \
    -e HOME=/freefall-rpm-home \
    -e CARGO_HOME=/freefall-src/.scratch/cargo-home \
    -e HOST_UID="$(id -u)" \
    -e HOST_GID="$(id -g)" \
    "$IMAGE" \
    bash -euo pipefail -c '
      cleanup_ownership() {
        chown -R "${HOST_UID}:${HOST_GID}" /freefall-src/.scratch/rpm /freefall-src/.scratch/cargo-home 2>/dev/null || true
      }
      trap cleanup_ownership EXIT
      mkdir -p "$HOME" /freefall-src/.scratch/cargo-home /freefall-src/.scratch/rpm
      dnf -y -q --setopt=install_weak_deps=False install \
        rpm-build cargo rust pipewire-devel clang-devel pkgconf-pkg-config \
        libxkbcommon-devel python3-devel librsvg2-tools desktop-file-utils \
        tar gzip findutils binutils cpio >/dev/null
      "$@"
    ' -- "${CONTAINER_ARGS[@]}"
fi

NAME=$(awk '/^Name:/ {print $2; exit}' "$SPEC")
VERSION=$(awk '/^Version:/ {print $2; exit}' "$SPEC")
if [ -z "$NAME" ] || [ -z "$VERSION" ]; then
  echo "error: failed to parse Name/Version from $SPEC" >&2
  exit 1
fi

OUT="$ROOT/.scratch/rpm"
CACHE="$OUT/cache"
RPMBUILD_DIR="$OUT/rpmbuild"
mkdir -p "$OUT" "$CACHE" "$RPMBUILD_DIR"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}
rm -rf "$RPMBUILD_DIR"/BUILD/* "$RPMBUILD_DIR"/BUILDROOT/* "$RPMBUILD_DIR"/RPMS/* "$RPMBUILD_DIR"/SRPMS/*

cp "$SPEC" "$RPMBUILD_DIR/SPECS/${NAME}.spec"

echo "1/4 Creating clean source tarball (${NAME}-${VERSION}.tar.gz)"
SOURCE_TAR="$RPMBUILD_DIR/SOURCES/${NAME}-${VERSION}.tar.gz"
tar \
  --transform="flags=r;s,^\.,${NAME}-${VERSION}," \
  --exclude='./.git' \
  --exclude='./.scratch' \
  --exclude='./.venv' \
  --exclude='./clients/target' \
  --exclude='./target' \
  --exclude='./odd' \
  --exclude='./artifacts' \
  --exclude='*/__pycache__' \
  --exclude='*.pyc' \
  --exclude='*.pyo' \
  -czf "$SOURCE_TAR" \
  -C "$ROOT" .

RPMBUILD_OPTS=(--define "_topdir $RPMBUILD_DIR")
if [ "$NO_VENDOR" -eq 0 ]; then
  LOCK_HASH=$(sha256sum "$ROOT/clients/Cargo.lock" | awk '{print $1}')
  VENDOR_CACHE="$CACHE/${NAME}-${VERSION}-vendor-${LOCK_HASH}.tar.gz"
  if [ ! -f "$VENDOR_CACHE" ]; then
    echo "2/4 Vendoring Cargo dependencies (Cargo.lock ${LOCK_HASH:0:12})"
    VENDOR_TMP=$(mktemp -d)
    cargo vendor --locked --manifest-path "$ROOT/clients/Cargo.toml" "$VENDOR_TMP/vendor" >/dev/null
    tar -czf "${VENDOR_CACHE}.part" -C "$VENDOR_TMP" vendor
    mv "${VENDOR_CACHE}.part" "$VENDOR_CACHE"
    rm -rf "$VENDOR_TMP"
  else
    echo "2/4 Reusing cached vendored Cargo dependencies (${LOCK_HASH:0:12})"
  fi
  cp "$VENDOR_CACHE" "$RPMBUILD_DIR/SOURCES/${NAME}-${VERSION}-vendor.tar.gz"
else
  echo "2/4 Skipping Cargo vendoring (--no-vendor)"
  RPMBUILD_OPTS+=(--without vendor)
fi

echo "3/4 Running rpmbuild -ba"
rpmbuild -ba "${RPMBUILD_OPTS[@]}" "$RPMBUILD_DIR/SPECS/${NAME}.spec"

find "$RPMBUILD_DIR/RPMS" "$RPMBUILD_DIR/SRPMS" -type f -name '*.rpm' -exec cp -f {} "$OUT/" \;

BIN_RPM=$(find "$OUT" -maxdepth 1 -type f -name "${NAME}-${VERSION}-*.rpm" ! -name '*.src.rpm' | head -n 1)
SRC_RPM=$(find "$OUT" -maxdepth 1 -type f -name "${NAME}-${VERSION}-*.src.rpm" | head -n 1)
if [ -z "$BIN_RPM" ] || [ -z "$SRC_RPM" ]; then
  echo "error: expected binary .rpm and .src.rpm in $OUT" >&2
  exit 1
fi

echo "4/4 Verifying RPM payload and path-leak hygiene"
VERIFY_DIR=$(mktemp -d)
trap 'rm -rf "$VERIFY_DIR"' EXIT
(
  cd "$VERIFY_DIR"
  rpm2cpio "$BIN_RPM" | cpio -idmu --quiet
)

BIN_CLIENT="$VERIFY_DIR/usr/bin/freefall-linux"
if [ ! -x "$BIN_CLIENT" ]; then
  echo "error: missing /usr/bin/freefall-linux in RPM payload" >&2
  exit 1
fi

CARGO_HOME_DIR="${CARGO_HOME:-$HOME/.cargo}"
LEAK_CHECK=$(
  python3 - "$VERIFY_DIR" "$HOME" "$ROOT" "$CARGO_HOME_DIR" <<'PY'
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
forbidden_literals = [s for s in sys.argv[2:] if s and s != "/"]
forbidden_literals.extend(["/freefall-src", "/freefall-cargo-home", "/freefall-rpm-home"])
machine_re = re.compile(r"/Users/(?!Shared\b)[A-Za-z0-9._-]+|/home/[a-z][a-z0-9._-]+")
problems = []

for path in sorted(root.rglob("*")):
    if not path.is_file() or path.is_symlink():
        continue
    raw = path.read_bytes()
    text = raw.decode("utf-8", errors="ignore")
    rel = path.relative_to(root)
    rel_str = rel.as_posix()
    # Documentation intentionally includes the Docker mount example `-v "$PWD":/freefall-src`.
    if not rel_str.startswith("usr/share/doc/"):
        for lit in forbidden_literals:
            if lit in text:
                problems.append(f"{rel}: literal build path leak: {lit}")
    m = machine_re.search(text)
    if m:
        problems.append(f"{rel}: machine home path leak: {m.group(0)}")

if problems:
    print("\n".join(problems), file=sys.stderr)
    sys.exit(1)
print("clean: zero build-machine or home path leaks in RPM payload")
PY
)
echo "$LEAK_CHECK"

echo "Built artifacts:"
ls -lh "$BIN_RPM" "$SRC_RPM"
sha256sum "$BIN_RPM" "$SRC_RPM"
echo "RPM requires:"
rpm -qpR "$BIN_RPM"
echo "RPM file list summary:"
rpm -qpl "$BIN_RPM" | awk '!/__pycache__/ {c++; if (c <= 80) print}'
rpm_total=$(rpm -qpl "$BIN_RPM" | wc -l)
echo "Total packaged paths: $rpm_total"
