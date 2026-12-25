#!/usr/bin/env bash
# BUI-1657: fail when the installed eBay tools can't price a book.
#
# `ebay-sold-comps` reads SOLD_COMPS_KEY from apps/ebay/.env relative to its
# own source file. An install without --editable, or one made from a worktree,
# runs from somewhere else and finds no key. Free: no paid lookup, and the key
# is never printed.
#
# Usage: scripts/lib/check-ebay-install.sh <deploy-checkout>
set -euo pipefail

want="$(cd "${1:?usage: check-ebay-install.sh <deploy-checkout>}" && pwd -P)/apps/ebay/src/sold_comps.py"

# Drop any key exported in this shell: the scheduled jobs don't have it.
if ! out="$(env -u SOLD_COMPS_KEY ebay-sold-comps --check-key 2>&1)"; then
  echo "FAIL  ebay-tools: price key check failed: $out" >&2
  exit 1
fi
got="${out##*source }"
if [ "$got" != "$want" ]; then
  echo "FAIL  ebay-tools: not an editable install from this checkout (runs $got, expected $want)" >&2
  exit 1
fi
echo "OK    ebay-tools: editable install, SOLD_COMPS_KEY found"
