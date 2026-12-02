#!/usr/bin/env bash
# Build the CalcIA add-in (calc/CalcIA.g1a) on Kali / Debian / Ubuntu.
#
# First run: installs the fxSDK toolchain (sh-elf-binutils, sh-elf-gcc,
# OpenLibm, fxlibc, gint, fxsdk) into ~/.local with GiteaPC, Lephenixnoir's
# installer. GCC is compiled from source: about 30-60 minutes on 4 cores.
# Later runs only rebuild the add-in (a few seconds).
#
# Usage:  bash tools/build_on_kali.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
TAG=$'\e[36m[calcia]\e[0m'

# 1. System packages (needs root once)
PKGS=(build-essential cmake pkg-config git curl wget bzip2 xz-utils flex bison
      texinfo python3 python3-pil libpng-dev libusb-1.0-0-dev libncurses-dev
      libsdl2-dev)
MISSING=()
for p in "${PKGS[@]}"; do
  dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q "install ok installed" \
    || MISSING+=("$p")
done
if (( ${#MISSING[@]} )); then
  echo "$TAG Paquets manquants: ${MISSING[*]}"
  echo "$TAG Lance d'abord (en root):"
  echo "    apt-get install -y ${MISSING[*]}"
  exit 1
fi

# 2. The filesystem must be writable (the VM once booted with / read-only)
if ! touch "$HOME/.calcia-rw-test" 2>/dev/null; then
  echo "$TAG $HOME est en lecture seule. En root: mount -o remount,rw /"
  exit 1
fi
rm -f "$HOME/.calcia-rw-test"

# 3. GiteaPC
if ! command -v giteapc >/dev/null; then
  echo "$TAG Installation de GiteaPC..."
  SRC="$(mktemp -d)"
  git clone --depth=1 https://git.planet-casio.com/Lephenixnoir/GiteaPC.git "$SRC/giteapc"
  (cd "$SRC/giteapc" && python3 giteapc.py install -y Lephenixnoir/GiteaPC)
fi

# 4. The SH cross-compiler. GCC 14 does not build with a host GCC >= 15 in
#    its default C23 / C++20 modes: libcody hits char8_t errors because the
#    top-level Makefile passes a bare $(CXX) to it. The language standard
#    therefore goes into CC/CXX themselves (not CFLAGS/CXXFLAGS, which would
#    also override libcody's own -std=c++11 check), for this step only.
if ! command -v sh-elf-gcc >/dev/null; then
  echo "$TAG Compilation de binutils et GCC pour SH (le plus long)..."
  HOST_GCC_MAJOR=$(gcc -dumpversion | cut -d. -f1)
  if (( HOST_GCC_MAJOR >= 15 )); then
    export CC="gcc -std=gnu17" CXX="g++ -std=gnu++17"
  fi
  giteapc install -y Lephenixnoir/sh-elf-binutils Lephenixnoir/sh-elf-gcc
  unset CC CXX
fi

# 5. fxSDK + gint (pulls OpenLibm and fxlibc as dependencies)
if ! command -v fxsdk >/dev/null || ! command -v sh-elf-gcc >/dev/null \
   || [[ ! -f "$(fxsdk path lib 2>/dev/null)/libgint-fx.a" ]]; then
  echo "$TAG Installation du fxSDK et de gint..."
  giteapc install -y Lephenixnoir/fxsdk:noudisks2 Lephenixnoir/gint
fi

# 6. The add-in
echo "$TAG Compilation de CalcIA..."
cd "$ROOT/calc"
fxsdk build-fx
ls -l "$ROOT/calc/CalcIA.g1a"
echo "$TAG OK: $ROOT/calc/CalcIA.g1a"
