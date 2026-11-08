#!/bin/bash
# Build apcupsd with the kit's patch (Modbus WaitIdle fix + control socket).
# Usage: build.sh PREFIX WORKDIR   -> WORKDIR/apcupsd-3.14.14/src/apcupsd
# Uses Homebrew's configure arguments so the binary matches Homebrew's apcupsd.
set -euo pipefail
PREFIX="$1"; WORK="$2"
HERE="$(cd "$(dirname "$0")" && pwd)"
V=3.14.14
URL="https://downloads.sourceforge.net/project/apcupsd/apcupsd%20-%20Stable/$V/apcupsd-$V.tar.gz"
SHA256=db7748559b6b4c3784f9856561ef6ac6199ef7bd019b3edcd7e0a647bf8f9867

CACHE="$HOME/Library/Caches/mac-ups-kit"; mkdir -p "$CACHE"
TARBALL="$CACHE/apcupsd-$V.tar.gz"
[ -s "$TARBALL" ] || curl -fsSL --retry 3 -o "$TARBALL" "$URL"
if ! echo "$SHA256  $TARBALL" | shasum -a 256 -c - >/dev/null 2>&1; then
  rm -f "$TARBALL"; echo "apcupsd download checksum mismatch" >&2; exit 1
fi
mkdir -p "$WORK"
tar -xzf "$TARBALL" -C "$WORK"
SRC="$WORK/apcupsd-$V"
patch -d "$SRC" -p1 --quiet < "$HERE/apcupsd-patched.patch"
cd "$SRC"
PATH="$PREFIX/bin:$PATH" ./configure \
  --prefix="$PREFIX/Cellar/apcupsd/$V" --sbindir="$PREFIX/Cellar/apcupsd/$V/sbin" \
  --sysconfdir="$PREFIX/etc/apcupsd" --enable-usb --enable-modbus-usb \
  ac_cv_func_which_gethostbyname_r=no > "$WORK/configure.log" 2>&1 \
  || { echo "configure failed, see $WORK/configure.log" >&2; exit 1; }
make -j"$(sysctl -n hw.ncpu)" > "$WORK/make.log" 2>&1 \
  || { echo "build failed, see $WORK/make.log" >&2; exit 1; }
[ -x src/apcupsd ] || { echo "build produced no src/apcupsd" >&2; exit 1; }
src/apcupsd --version
