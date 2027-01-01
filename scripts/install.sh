#!/usr/bin/env bash
# One-line installer for icost-cli (macOS Apple Silicon).
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash -s -- --dry-run
#
# Options:
#   --dir <path>     Install directory (default: ~/.icost-cli)
#   --tag <vX.Y.Z>   Release tag to install (default: latest GitHub release tag)
#   --no-link        Do not create the global `icost` symlink
#   --dry-run        Print the steps without creating or changing any files
#   -h, --help       Show this help
set -euo pipefail

REPO="Uiye4096/icost-cli"
REPO_URL="https://github.com/${REPO}.git"
DEFAULT_TAG="v1.2.4"

INSTALL_DIR="${HOME}/.icost-cli"
TAG=""
TAG_EXPLICIT=0
NO_LINK=0
DRY_RUN=0
LINK_DIR=""

export GIT_TERMINAL_PROMPT=0

usage() {
  cat <<'EOF'
icost-cli one-line installer (macOS Apple Silicon)

Usage:
  curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/Uiye4096/icost-cli/main/scripts/install.sh | bash -s -- [options]

Options:
  --dir <path>     Install directory (default: ~/.icost-cli)
  --tag <vX.Y.Z>   Release tag to install (default: latest GitHub release tag)
  --no-link        Do not create the global `icost` symlink
  --dry-run        Print the steps without creating or changing any files
  -h, --help       Show this help

The installer:
  1. Checks macOS Apple Silicon (Darwin arm64) and git / node / npm / python3
  2. Clones the repository (or updates an existing checkout) and checks out <tag>
  3. Installs Node dependencies with REALM_DISABLE_ANALYTICS=1 npm install --no-audit --no-fund
  4. Downloads the prebuilt ARM64 Realm writer and verifies its Release .sha256
  5. Links `icost` into /opt/homebrew/bin, /usr/local/bin, or ~/.local/bin
  6. Prints the `icost doctor --json` self-check command
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)
      [ $# -ge 2 ] || { echo "error: --dir requires a path" >&2; exit 2; }
      INSTALL_DIR="$2"
      shift 2
      ;;
    --tag)
      [ $# -ge 2 ] || { echo "error: --tag requires a value such as v1.2.4" >&2; exit 2; }
      TAG="$2"
      TAG_EXPLICIT=1
      shift 2
      ;;
    --no-link)
      NO_LINK=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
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

# Expand a leading ~ so `--dir '~/somewhere'` behaves like the shell would.
case "$INSTALL_DIR" in
  "~") INSTALL_DIR="$HOME" ;;
  "~/"*) INSTALL_DIR="${HOME}/${INSTALL_DIR#\~/}" ;;
esac

if [ -z "$INSTALL_DIR" ] || [ "$INSTALL_DIR" = "/" ]; then
  echo "error: refusing unsafe install directory: '$INSTALL_DIR'" >&2
  exit 2
fi

resolve_latest_tag() {
  local latest=""
  if command -v git >/dev/null 2>&1; then
    latest="$(git ls-remote --tags --refs "$REPO_URL" 2>/dev/null \
      | awk '{print $2}' \
      | sed 's#^refs/tags/##' \
      | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' \
      | sort -V \
      | tail -n 1 || true)"
  fi
  if [ -n "$latest" ]; then
    printf '%s\n' "$latest"
  else
    printf '%s\n' "$DEFAULT_TAG"
  fi
}

if [ -z "$TAG" ]; then
  TAG="$(resolve_latest_tag)"
else
  case "$TAG" in
    v[0-9]*) ;;
    *) echo "error: --tag must look like v1.2.4 (got '$TAG')" >&2; exit 2 ;;
  esac
fi

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  C_GREEN='\033[32m'; C_YELLOW='\033[33m'; C_RED='\033[31m'; C_RESET='\033[0m'
else
  C_GREEN=''; C_YELLOW=''; C_RED=''; C_RESET=''
fi

say()  { printf '%s\n' "$*"; }
step() { printf '\n[%s] %s\n' "$1" "$2"; }
ok()   { printf '  %b✓%b %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn() { printf '  %b!%b %s\n' "$C_YELLOW" "$C_RESET" "$*"; }
fail() { printf '  %b✗%b %s\n' "$C_RED" "$C_RESET" "$*"; }

run() {
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '  [dry-run] %s\n' "$*"
  else
    printf '  + %s\n' "$*"
    "$@"
  fi
}

run_in() {
  local dir="$1"
  shift
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '  [dry-run] (cd %q && %s)\n' "$dir" "$*"
  else
    printf '  + (cd %s && %s)\n' "$dir" "$*"
    ( cd "$dir" && "$@" )
  fi
}

ensure_realm_native() {
  local dir="$1"
  local native="${dir}/node_modules/realm/prebuilds/node/realm.node"
  if [ "$DRY_RUN" -eq 1 ] || [ -f "$native" ]; then
    return 0
  fi
  local attempt
  for attempt in 1 2 3; do
    warn "Realm native module missing; retrying npm rebuild realm (attempt ${attempt}/3)"
    if run_in "$dir" env REALM_DISABLE_ANALYTICS=1 npm rebuild realm --foreground-scripts; then
      if [ -f "$native" ]; then
        ok "Realm native module installed"
        return 0
      fi
    fi
    sleep $((attempt * 2))
  done
  echo "error: Realm native module was not installed; check network access to GitHub Releases and retry." >&2
  return 1
}

choose_link_dir() {
  local candidate
  for candidate in /opt/homebrew/bin /usr/local/bin; do
    if [ -d "$candidate" ] && [ -w "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  printf '%s\n' "${HOME}/.local/bin"
}

say "icost-cli installer"
say "  repository : ${REPO}"
say "  release tag: ${TAG}$([ "$TAG_EXPLICIT" -eq 1 ] && printf ' (explicit)' || printf ' (latest release)')"
say "  install dir: ${INSTALL_DIR}"
if [ "$DRY_RUN" -eq 1 ]; then
  say "  mode       : DRY RUN — no files will be created or changed"
fi

# ---------------------------------------------------------------------------
step "1/6" "Checking prerequisites"
# ---------------------------------------------------------------------------
PREREQ_FAILED=0
OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
if [ "$OS_NAME" = "Darwin" ] && [ "$ARCH_NAME" = "arm64" ]; then
  ok "macOS Apple Silicon (Darwin arm64)"
else
  fail "macOS Apple Silicon required (detected ${OS_NAME} ${ARCH_NAME})"
  PREREQ_FAILED=1
fi

for tool in git node npm python3; do
  if command -v "$tool" >/dev/null 2>&1; then
    ok "$tool ($(command -v "$tool"))"
  else
    fail "$tool not found in PATH"
    PREREQ_FAILED=1
  fi
done

if [ "$PREREQ_FAILED" -ne 0 ]; then
  if [ "$DRY_RUN" -eq 1 ]; then
    warn "A real install would stop here. Install the missing prerequisites and retry."
  else
    echo "" >&2
    echo "error: prerequisites not satisfied; nothing was installed." >&2
    echo "Hint: install Node.js 24+ and Python 3.11+ (e.g. via Homebrew) and retry." >&2
    exit 1
  fi
fi

# ---------------------------------------------------------------------------
step "2/6" "Preparing source at ${INSTALL_DIR}"
# ---------------------------------------------------------------------------
if [ -d "${INSTALL_DIR}/.git" ]; then
  say "  existing git checkout detected; updating to ${TAG}"
  run git -C "$INSTALL_DIR" fetch --tags --force origin
  CURRENT_BRANCH="$(git -C "$INSTALL_DIR" symbolic-ref --short -q HEAD 2>/dev/null || true)"
  if [ "$CURRENT_BRANCH" = "main" ]; then
    run git -C "$INSTALL_DIR" pull --ff-only
  fi
  run git -C "$INSTALL_DIR" checkout "$TAG"
elif [ -e "$INSTALL_DIR" ] && [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null || true)" ]; then
  echo "error: ${INSTALL_DIR} exists and is not an empty directory; choose another --dir" >&2
  exit 1
else
  run git clone "$REPO_URL" "$INSTALL_DIR"
  run git -C "$INSTALL_DIR" fetch --tags --force origin
  run git -C "$INSTALL_DIR" checkout "$TAG"
fi

# ---------------------------------------------------------------------------
step "3/6" "Installing Node dependencies (Realm 20.2.0)"
# ---------------------------------------------------------------------------
run_in "$INSTALL_DIR" env REALM_DISABLE_ANALYTICS=1 npm install --no-audit --no-fund
ensure_realm_native "$INSTALL_DIR"

# ---------------------------------------------------------------------------
step "4/6" "Installing prebuilt ARM64 Realm writer (with SHA-256 verification)"
# ---------------------------------------------------------------------------
run_in "$INSTALL_DIR" ./scripts/install-writer.sh --tag "$TAG" --force

# ---------------------------------------------------------------------------
step "5/6" "Linking the global icost command"
# ---------------------------------------------------------------------------
NEED_FULL_PATH=0
if [ "$NO_LINK" -eq 1 ]; then
  say "  skipped (--no-link)"
  NEED_FULL_PATH=1
else
  LINK_DIR="$(choose_link_dir)"
  LINK_PATH="${LINK_DIR}/icost"
  if [ -e "$LINK_PATH" ] && [ ! -L "$LINK_PATH" ]; then
    echo "error: ${LINK_PATH} exists and is not a symlink; move it away or rerun with --no-link" >&2
    exit 1
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '  [dry-run] mkdir -p %q && ln -sfn %q %q\n' "$LINK_DIR" "${INSTALL_DIR}/bin/icost" "$LINK_PATH"
  else
    mkdir -p "$LINK_DIR"
    ln -sfn "${INSTALL_DIR}/bin/icost" "$LINK_PATH"
    ok "linked ${LINK_PATH} -> ${INSTALL_DIR}/bin/icost"
  fi
  case ":${PATH}:" in
    *":${LINK_DIR}:"*) ;;
    *)
      NEED_FULL_PATH=1
      warn "${LINK_DIR} is not in your PATH. Add it with:"
      say "      export PATH=\"${LINK_DIR}:\$PATH\""
      ;;
  esac
fi

# ---------------------------------------------------------------------------
step "6/6" "Next steps"
# ---------------------------------------------------------------------------
if [ "$NEED_FULL_PATH" -eq 1 ]; then
  ICOST_CMD="${INSTALL_DIR}/bin/icost"
else
  ICOST_CMD="icost"
fi
say "  Run the self-check:"
say "    ${ICOST_CMD} doctor --json"
say ""
say "  Then try a read-only query:"
say "    ${ICOST_CMD} books list --json"
say "    ${ICOST_CMD} records list --book default --limit 5 --json"
say ""
if [ "$DRY_RUN" -eq 1 ]; then
  say "Dry run complete. No files were created or changed."
else
  say "Done. icost-cli ${TAG} is installed at ${INSTALL_DIR}."
fi
