#!/bin/sh
# Download the prebuilt local native write engine (macOS ARM64) from a GitHub Release.
# Usage: scripts/install-writer.sh [--tag v1.2.1] [--dest bin/icost-realm-writer] [--sha256 HEX] [--force]
set -eu

REPO="${ICOST_REPO:-Uiye4096/icost-cli}"
TAG="v1.2.1"
DEST="bin/icost-realm-writer"
SHA256=""
FORCE=0
ASSET="icost-realm-writer-macos-arm64"

usage() {
  cat <<'EOF'
Usage: scripts/install-writer.sh [options]

Download the prebuilt `icost-realm-writer` binary from a GitHub Release and
install it to bin/icost-realm-writer (chmod +x).

Options:
  --tag <tag>       Release tag to download (default: v1.2.1)
  --dest <path>     Destination path (default: bin/icost-realm-writer)
  --sha256 <hex>    Expected SHA-256 of the asset; abort on mismatch.
                    When omitted, the matching <asset>.sha256 Release file is
                    fetched and verified (fail-closed if unavailable).
  --force           Overwrite an existing destination file
  -h, --help        Show this help

If the release asset is not published yet, build it from source instead:
  REALM_CORE_SRC=... REALM_CORE_BUILD=... ./scripts/build_realm_writer.sh
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --tag) [ $# -ge 2 ] || { echo "--tag requires a value" >&2; exit 2; }; TAG="$2"; shift 2 ;;
    --dest) [ $# -ge 2 ] || { echo "--dest requires a value" >&2; exit 2; }; DEST="$2"; shift 2 ;;
    --sha256) [ $# -ge 2 ] || { echo "--sha256 requires a value" >&2; exit 2; }; SHA256="$2"; shift 2 ;;
    --force) FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ "$(uname -s)" != "Darwin" ] || [ "$(uname -m)" != "arm64" ]; then
  echo "This release asset is built for macOS ARM64 (Darwin arm64); detected $(uname -s) $(uname -m)." >&2
  echo "Build from source instead: REALM_CORE_SRC=... REALM_CORE_BUILD=... ./scripts/build_realm_writer.sh" >&2
  exit 1
fi

if [ -e "$DEST" ] && [ "$FORCE" -ne 1 ]; then
  echo "Destination already exists: $DEST (pass --force to overwrite)" >&2
  exit 1
fi

URL="https://github.com/$REPO/releases/download/$TAG/$ASSET"
SHA_URL="$URL.sha256"
TMP="$(mktemp "${TMPDIR:-/tmp}/icost-realm-writer.XXXXXX")"
SHA_TMP="$(mktemp "${TMPDIR:-/tmp}/icost-realm-writer-sha.XXXXXX")"
trap 'rm -f "$TMP" "$SHA_TMP"' EXIT INT TERM

if [ -n "$SHA256" ]; then
  SHA256="$(printf '%s' "$SHA256" | tr 'A-F' 'a-f')"
else
  echo "Fetching checksum $SHA_URL"
  if ! curl -fL --retry 3 --connect-timeout 15 -o "$SHA_TMP" "$SHA_URL"; then
    echo "Checksum file unavailable: $SHA_URL" >&2
    echo "Pass --sha256 <hex> to verify manually, or build from source: ./scripts/build_realm_writer.sh" >&2
    exit 1
  fi
  SHA256="$(awk 'NF {print $1; exit}' "$SHA_TMP" | tr 'A-F' 'a-f')"
fi

case "$SHA256" in
  ''|*[!0-9a-f]*)
    echo "Invalid SHA-256 checksum: '$SHA256'" >&2
    exit 1
    ;;
esac
if [ "${#SHA256}" -ne 64 ]; then
  echo "Invalid SHA-256 length (${#SHA256}, expected 64)" >&2
  exit 1
fi

echo "Downloading $URL"
if ! curl -fL --retry 3 --connect-timeout 15 -o "$TMP" "$URL"; then
  echo "Download failed: $URL" >&2
  echo "If Release $TAG does not include $ASSET yet, build from source: ./scripts/build_realm_writer.sh" >&2
  exit 1
fi

ACTUAL="$(shasum -a 256 "$TMP" | awk '{print $1}' | tr 'A-F' 'a-f')"
if [ "$ACTUAL" != "$SHA256" ]; then
  echo "SHA-256 mismatch: expected $SHA256, got $ACTUAL" >&2
  exit 1
fi
echo "Verified SHA-256: $ACTUAL"

mkdir -p "$(dirname "$DEST")"
install -m 0755 "$TMP" "$DEST"
echo "Installed $DEST"
echo "SHA-256: $ACTUAL"
