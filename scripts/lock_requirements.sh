#!/usr/bin/env bash
# Regenerate requirements.lock from requirements.txt (needs uv).
#
#   scripts/lock_requirements.sh [REPO_ROOT]
#
# REPO_ROOT defaults to the checkout this script lives in. The Dependabot
# relock workflow (.github/workflows/dependabot-lock.yml) runs main's copy of
# this script against the PR checkout, so it never executes a script from the
# PR it is processing.
#
# The lock pins every transitive dependency with sha256 hashes for all
# platforms and Python 3.10+ (--universal), so install.sh / update.sh install
# exactly the same set on every deploy (`pip install --require-hashes`).
#
# Transitive packages are resolved only from releases at least 14 days old
# (--exclude-newer), the same rule the hand-written pins follow. The top-level
# pins of requirements.txt are reviewed by hand and exempted from the cutoff.
# LOCK_EXEMPT="pkg1 pkg2" exempts more packages: for an urgent security fix in
# an indirect dependency (Dependabot cannot propose those; GitHub's dependency
# graph does not read requirements.lock).
#
# Run it after every change to requirements.txt (the relock workflow does this
# for Dependabot PRs): tests/test_requirements_lock.py fails while they disagree.

set -euo pipefail

ROOT="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
if [[ ! -f "$ROOT/requirements.txt" ]]; then
  echo "ERROR: $ROOT/requirements.txt not found (pass the repository root)" >&2
  exit 1
fi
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
read -r -a EXTRA <<< "${LOCK_EXEMPT:-}"
for pkg in ${EXTRA[@]+"${EXTRA[@]}"}; do
  EXEMPT+=(--exclude-newer-package "$pkg=$TODAY")
done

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
