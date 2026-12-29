#!/usr/bin/env bash
# The five-minute job (com.comics.late-bids):
#
#   1. ebay-leftovers   cancel what losses leave stranded with a seller (BUI-1686)
#   2. ebay-late-bids   save the last hours' bids, research only (BUI-1656)
#
# Leftovers go first: a cancel has to land before that seller's next auction ends.
# Each step runs whatever the other did. The script exits non-zero if either failed.
set -u

status=0
ebay-leftovers || { echo "ebay-leftovers exited $?. Stranded snipes stay live." >&2; status=1; }
ebay-late-bids || { echo "ebay-late-bids exited $?. Some bid history was not saved." >&2; status=1; }
exit "$status"
