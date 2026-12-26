#!/usr/bin/env bash
# BUI-1267: the every-3-days job (com.comics.ebay-shipped-submit) runs both
# unattended halves of the post-win workflow:
#
#   1. ebay-shipped --auto-submit   shipped orders -> EZShip (BUI-1238)
#   2. gixen record-wins            new Gixen wins -> the collection
#   3. ezship-bound --submit        non-eBay orders -> EZShip (BUI-1425)
#
# Each step runs whatever the others did, and each pings its own heartbeat
# (ebay-shipped-submit, record-wins, ezship-bound-submit), so one failing
# never hides another. The script exits non-zero if any step failed.
set -u

status=0

# A failing step exits non-zero and pings its heartbeat as failed. The failure watch
# on the Mini (claude-config, scripts/failure-watch) sees both and opens a thread in the
# Automations project, which starts from this log (BUI-1666). What only needs a
# person, a held win or order, is in the Comics morning report (BUI-1667). So this
# script posts nothing to Telegram. The one exception inside a step is `gixen
# record-wins`, which still sends wins held on a self-collision there.
failed() {
  # failed <step> <exit code> <impact> <fix>
  echo "$1 exited $2. $3 $4" >&2
  status=1
}

echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) ebay-shipped --auto-submit"
ebay-shipped --auto-submit || {
  rc=$?
  if [ "$rc" -eq 3 ]; then
    failed "ebay-shipped" "$rc" "Won orders stop reaching EZShip." \
      "Log in to ezbuy in the automation Chrome, then copy its cookies into the ezship config."
  else
    failed "ebay-shipped" "$rc" "Won orders stop reaching EZShip." "Read the log and rerun ebay-shipped --auto-submit."
  fi
}

echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) gixen record-wins"
gixen record-wins || failed "gixen record-wins" "$?" "New wins stop reaching the collection." "Run /comic:collection-add."

echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) ezship-bound --submit"
ezship-bound --submit; rc=$?
if [ "$rc" -ne 0 ]; then
  if [ "$rc" -eq 3 ]; then
    failed "ezship-bound" "$rc" "Non-eBay orders stop reaching EZShip." \
      "Log in to ezbuy in the automation Chrome, then copy its cookies into the ezship config."
  else
    failed "ezship-bound" "$rc" "Non-eBay orders stop reaching EZShip." "Read the log and rerun ezship-bound --submit."
  fi
fi

exit "$status"
