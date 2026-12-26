#!/usr/bin/env bash
# Builds the screen-mirroring library for this computer, with sanitizers, and sends it normal and hostile input.
#
#   tools/airplay/hosttest/run.sh [--only NAME] [--list] [--jobs N]     (the options are hosttest.py's)
#
# Builds into $HOSTTEST_BUILD, by default a folder of this checkout's in the system's temporary directory; a later run
# only compiles what changed. CC picks another compiler. Exits 1 if a case fails. See README.md.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
# CMake refuses a build folder of another checkout, so the path's checksum is in the name.
BUILD=${HOSTTEST_BUILD:-${TMPDIR:-/tmp}/glassos-airplay-hosttest-$(printf %s "$HERE" | cksum | cut -d' ' -f1)}
BUILD=${BUILD%/}

mkdir -p "$BUILD"
if ! { cmake -S "$HERE" -B "$BUILD" && cmake --build "$BUILD" --parallel; } > "$BUILD/build.log" 2>&1; then
    cat "$BUILD/build.log" >&2
    exit 2
fi
exec python3 "$HERE/hosttest.py" "$BUILD/hosttest_server" "$@"
