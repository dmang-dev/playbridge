#!/usr/bin/env bash
# Build shairport-sync 3.3.9 (classic AirPlay) for Windows inside MSYS2.
#
# Run from an "MSYS2 MSYS" shell (not MINGW64: shairport needs the POSIX layer):
#   pacman -S --needed git make autoconf automake libtool gcc pkgconf \
#             openssl-devel popt-devel libiconv-devel gettext-devel
#   bash scripts/build-shairport-windows.sh [workdir]
#
# Output: <workdir>/shairport-sync/shairport-sync.exe. Then, from Windows Python:
#   python scripts/vendor_windows.py --exe <workdir>/shairport-sync/shairport-sync.exe \
#          --libconfig-src <workdir>/libconfig --shairport-src <workdir>/shairport-sync
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
WORK="${1:-$HERE/build/windows}"
mkdir -p "$WORK"
cd "$WORK"

# libconfig (shairport's config file parser); MSYS2 does not package it for the msys runtime.
# Pinned to the commit the published build used (libconfig 1.8.3 development tree).
LIBCONFIG_COMMIT=3eccc7bd56c0a027e93f7fe68bf61c4fa7019343
if [ ! -d libconfig ]; then
  git clone https://github.com/hyperrealm/libconfig.git
fi
( cd libconfig
  git checkout -f "$LIBCONFIG_COMMIT"
  autoreconf -fi
  ./configure --prefix=/usr/local --disable-examples
  make -j"$(nproc)"
  make install )

if [ ! -d shairport-sync ]; then
  git clone https://github.com/mikebrady/shairport-sync.git
fi
cd shairport-sync
git checkout -f 3.3.9
# common.c: replace the OpenSSL BIO base64 helpers (they crash on the msys runtime) with plain C.
# mdns_tinysvcmdns.c: skip tinysvcmdns registration; playbridge announces the service itself
# because tinysvcmdns picks the wrong adapter on machines with several.
git apply "$HERE/patches/shairport-sync-3.3.9-windows.patch"

autoreconf -fi
PKG_CONFIG_PATH=/usr/local/lib/pkgconfig ./configure \
  --with-os=linux --with-stdout --with-tinysvcmdns --with-ssl=openssl
make CFLAGS="-std=gnu17 -g -O2" -j"$(nproc)"

./shairport-sync.exe -V
echo "Built $PWD/shairport-sync.exe"
