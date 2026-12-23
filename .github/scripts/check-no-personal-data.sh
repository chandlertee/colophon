#!/usr/bin/env bash
#
# Guard against personal data leaking into this public repo. It matches the
# *shape* of personal data — real email addresses and absolute home/volume
# paths — so this file itself carries no personal information. Use generic
# placeholders in docs (e.g. /path/to/Calibre Library). A couple of well-known
# generic example paths are allowlisted.
#
# Run locally via pre-commit (see .pre-commit-config.yaml) or in CI.
set -euo pipefail

PATTERN='[a-z0-9._%+-]+@(gmail|yahoo|outlook|hotmail|icloud|aol|protonmail|proton)\.(com|me)|/Users/[A-Za-z0-9._-]+|/Volumes/[A-Za-z0-9]'

# Generic documentation placeholders that are fine to keep.
ALLOW='/Users/me[/"]|/Volumes/Disk/'

matches="$(git grep -n -i -E "$PATTERN" -- . ':(exclude).github/scripts/check-no-personal-data.sh' | grep -viE "$ALLOW" || true)"
if [ -n "$matches" ]; then
  echo "$matches"
  echo "::error::Possible personal data in tracked files (see above). Use a generic placeholder, or extend the allowlist if this is a false positive." >&2
  exit 1
fi
echo "✓ no personal data found"
