"""BUI-1501: require-volume.sh gates a launchd job on an external mount."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "launchd" / "require-volume.sh"


def run(volume, *cmd, wait="0"):
    env = dict(os.environ, REQUIRE_VOLUME_WAIT=wait, REQUIRE_VOLUME_NOTIFY="0",
               REQUIRE_VOLUME_JOB="com.comics.test")
    return subprocess.run(["/bin/bash", str(SCRIPT), volume, *cmd],
                          capture_output=True, text=True, env=env)


def test_missing_volume_exits_75_without_running(tmp_path):
    marker = tmp_path / "ran"
    r = run("/Volumes/no-such-drive-bui-1501", "/usr/bin/touch", str(marker))
    assert r.returncode == 75
    assert "external drive not mounted (/Volumes/no-such-drive-bui-1501)" in r.stderr
    assert "com.comics.test" in r.stderr
    assert not marker.exists()


def test_plain_directory_is_not_a_mount(tmp_path):
    # A leftover mount-point folder under /Volumes must not count as mounted.
    r = run(str(tmp_path), "/usr/bin/true")
    assert r.returncode == 75


@pytest.mark.skipif(sys.platform != "darwin", reason="launchd wrapper reads macOS mount output")
def test_mounted_volume_runs_command_and_keeps_its_exit_code():
    # "/" is always a mount point ("... on / (...").
    assert run("/", "/usr/bin/true").returncode == 0
    assert run("/", "/bin/sh", "-c", "exit 3").returncode == 3


def test_usage_error():
    assert run("/").returncode == 64
