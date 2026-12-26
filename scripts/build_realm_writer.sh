#!/bin/bash
# Build the Realm Core 13.22.0 Object Store C API writer used by `icost record edit/delete`,
# `icost account rename` and `icost account balance-adjust`.
#
# Requires the official realm-core v13.22.0 source (Sync=OFF, arm64 Release build).
# Point REALM_CORE_SRC / REALM_CORE_BUILD at your own realm-core v13.22.0 source and build dir.
# For a binary without local build paths, build realm-core with:
#   -ffile-prefix-map=$REALM_CORE_SRC=realm-core-13.22.0 (and -fmacro/-fdebug variants)
# ICOST_WRITER_OUTPUT overrides the output path.
# ICOST_WRITER_STRIP=1 runs `strip -x` and ad-hoc re-signs the output.
# ICOST_WRITER_ENABLE_CREATE_ASSET=1 compiles the development-only create-asset command
# (used once to create the dedicated test account; the production binary omits it).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="${REALM_CORE_SRC:-$HOME/realm-core-13.22.0}"
BUILD="${REALM_CORE_BUILD:-$HOME/realm-core-13.22.0/build}"
OUT="${ICOST_WRITER_OUTPUT:-$ROOT/bin/icost-realm-writer}"
EXTRA_DEFINES=""
if [ "${ICOST_WRITER_ENABLE_CREATE_ASSET:-0}" = "1" ]; then
  EXTRA_DEFINES="-DICost_WRITER_ENABLE_CREATE_ASSET"
fi
PREFIX_MAPS=(
  "-ffile-prefix-map=$SRC=realm-core-13.22.0"
  "-fmacro-prefix-map=$SRC=realm-core-13.22.0"
  "-fdebug-prefix-map=$SRC=realm-core-13.22.0"
  "-ffile-prefix-map=$ROOT=icost-cli"
  "-fmacro-prefix-map=$ROOT=icost-cli"
  "-fdebug-prefix-map=$ROOT=icost-cli"
)

if [ ! -f "$SRC/src/realm.h" ]; then
  echo "realm-core 13.22.0 source not found at $SRC (set REALM_CORE_SRC)" >&2
  exit 1
fi
if [ ! -f "$BUILD/src/realm/object-store/c_api/librealm-ffi-static.a" ]; then
  echo "realm-core build not found at $BUILD (set REALM_CORE_BUILD)" >&2
  exit 1
fi

clang++ -std=c++17 -O2 -arch arm64 -DNDEBUG -DRLM_NO_DLLIMPORT -D_LARGEFILE_SOURCE -D_LARGEFILE64_SOURCE $EXTRA_DEFINES \
  "${PREFIX_MAPS[@]}" \
  -I"$SRC/src" -I"$BUILD/src" \
  "$ROOT/native/realm_writer.cpp" \
  "$BUILD/src/realm/object-store/c_api/librealm-ffi-static.a" \
  "$BUILD/src/realm/object-store/librealm-object-store.a" \
  "$BUILD/src/realm/parser/librealm-parser.a" \
  "$BUILD/src/realm/librealm.a" \
  -lz -framework Foundation -framework Security \
  -o "$OUT"
if [ "${ICOST_WRITER_STRIP:-0}" = "1" ]; then
  strip -x "$OUT"
  codesign --force --sign - "$OUT" >/dev/null 2>&1 || true
fi
echo "built $OUT"
