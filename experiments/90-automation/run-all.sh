#!/usr/bin/env bash
# Non-interactive end-to-end runner for Built-in Automation PoC (S1~S11).
# Exit codes:
#   0 - All required criteria passed
#   1 - One or more verification checks failed
#   2 - Usage or environment error
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DATE_TAG=${1:-$(date +%Y-%m-%d)}
EVIDENCE_DIR="$HERE/evidence/linux-x64-$DATE_TAG"

for cmd in dotnet node python3 ss; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    printf 'ERROR: required tool not found: %s\n' "$cmd" >&2
    exit 2
  fi
done

BUILD_DIR=$(mktemp -d -t ludivium-90-run-XXXXXX)
cleanup() {
  rm -rf "$BUILD_DIR"
}
trap cleanup EXIT

mkdir -p "$EVIDENCE_DIR"
STATUS=0
python3 "$HERE/verify_all.py" --evidence-dir "$EVIDENCE_DIR" --build-dir "$BUILD_DIR" || STATUS=$?

rm -rf "$BUILD_DIR"
if [ -e "$BUILD_DIR" ]; then
  printf 'ERROR: failed to clean temporary build directory: %s\n' "$BUILD_DIR" >&2
  exit 1
fi

exit "$STATUS"
