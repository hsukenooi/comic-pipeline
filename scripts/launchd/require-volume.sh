#!/bin/bash
# BUI-1501: run a launchd job only when an external volume is mounted, and fail
# loudly when it is not.
#
#   require-volume.sh "/Volumes/<name>" <command> [args...]
#
# This file must live on the internal disk. A job whose own script sits on the
# external drive cannot check for that drive: when the drive is missing, bash
# cannot even open the script, exits 127, and nobody is told.
#
# Behavior:
#   - Waits up to REQUIRE_VOLUME_WAIT seconds (default 60) for the mount, so a
#     job that fires at wake does not race a drive that is still spinning up.
#   - Mounted: execs the command (its exit code is the job's exit code).
#   - Missing: writes a line to stderr (the plist's StandardErrorPath), sends a
#     Telegram alert, and exits 75 (EX_TEMPFAIL) without running anything.
#
# REQUIRE_VOLUME_NOTIFY=0 skips the alert (tests use it). REQUIRE_VOLUME_PYTHON
# overrides the interpreter that has slab_alerts (default: the ebay-tools env).
set -u

if [ "$#" -lt 2 ]; then
  echo "usage: require-volume.sh <volume-path> <command> [args...]" >&2
  exit 64
fi

VOLUME="$1"; shift
WAIT="${REQUIRE_VOLUME_WAIT:-60}"
PY="${REQUIRE_VOLUME_PYTHON:-$HOME/.local/share/uv/tools/ebay-tools/bin/python}"
JOB="${REQUIRE_VOLUME_JOB:-${XPC_SERVICE_NAME:-$(basename "$1")}}"

mounted() { [ -d "$VOLUME" ] && /sbin/mount | grep -qF " on $VOLUME ("; }

waited=0
until mounted; do
  if [ "$waited" -ge "$WAIT" ]; then
    msg="$JOB skipped: external drive not mounted ($VOLUME)"
    echo "$(date '+%Y-%m-%d %H:%M:%S') ERROR BUI-1501: $msg" >&2
    if [ "${REQUIRE_VOLUME_NOTIFY:-1}" != "0" ]; then
      # Telegram, through the same notify_failure that slab-alerts uses: it reaches
      # the phone when nobody is at the Mac Mini. A macOS banner from launchd is
      # dropped silently (osascript exits 0 and nothing shows), so it is not the alert.
      if ! "$PY" -c 'import sys, slab_alerts; sys.exit(0 if slab_alerts.notify_failure(sys.argv[1]) else 1)' \
           "Comics job failed. $msg" >&2; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') ERROR BUI-1501: Telegram alert not sent" >&2
      fi
    fi
    exit 75
  fi
  sleep 5
  waited=$((waited + 5))
done

exec "$@"
