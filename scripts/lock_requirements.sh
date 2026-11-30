#!/usr/bin/env bash
# Regenerate requirements.lock from requirements.txt (dev machine, needs uv).
#
#   scripts/lock_requirements.sh
#
# The lock pins every transitive dependency with sha256 hashes for all
# platforms and Python 3.10+ (--universal), so install.sh / update.sh install
# exactly the same set on every deploy (`pip install --require-hashes`).
#
# Transitive packages are resolved only from releases at least 14 days old
# (--exclude-newer), the same rule the hand-written pins follow. The top-level
# pins of requirements.txt are reviewed by hand and exempted from the cutoff.
#
# Run it after every change to requirements.txt (including Dependabot bumps):
# tests/test_requirements_lock.py fails while the two disagree.

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if ! command -v uv >/dev/null 2>&1; then
  echo "ERROR: uv is required (https://docs.astral.sh/uv/)" >&2
  exit 1
fi

CUTOFF="$(python3 -c 'import datetime as d; print((d.date.today() - d.timedelta(days=14)).isoformat())')"
TODAY="$(python3 -c 'import datetime as d; print((d.date.today() + d.timedelta(days=1)).isoformat())')"

EXEMPT=()
while IFS= read -r line || [[ -n "$line" ]]; do
  line="${line%%#*}"
  line="${line//[[:space:]]/}"
  [[ "$line" == *"=="* ]] || continue
  EXEMPT+=(--exclude-newer-package "${line%%==*}=$TODAY")
done < requirements.txt

uv pip compile requirements.txt \
  --universal \
  --python-version 3.10 \
  --generate-hashes \
  --exclude-newer "$CUTOFF" \
  "${EXEMPT[@]}" \
  --custom-compile-command "scripts/lock_requirements.sh" \
  --quiet \
  -o requirements.lock

echo "requirements.lock regenerated (transitive cutoff: $CUTOFF)"
