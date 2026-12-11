"""BUI-1508: em-batch-nightly.sh notify() alerts by Telegram, never by osascript."""
import os
import re
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "em-batch-nightly.sh"


def _run(tmp_path, stub_body):
    stub = tmp_path / "py"
    log = tmp_path / "args"
    stub.write_text(f'#!/bin/bash\nprintf "%s\\n" "$3" > "{log}"\n{stub_body}\n')
    stub.chmod(0o755)
    src = SCRIPT.read_text()
    fn = re.search(r"^notify\(\) \{.*?^\}", src, re.S | re.M).group(0)
    r = subprocess.run(
        ["/bin/bash", "-c", f'TITLE="Nightly comics run"\n{fn}\nnotify "boom \\"x\\" it"\necho rc=$?'],
        capture_output=True, text=True,
        env=dict(os.environ, EM_BATCH_NIGHTLY_ALERT_PYTHON=str(stub)))
    return r, log


def test_notify_sends_title_prefixed_message(tmp_path):
    r, log = _run(tmp_path, "exit 0")
    assert log.read_text().strip() == 'Nightly comics run: boom "x" it'
    assert "rc=0" in r.stdout and "not sent" not in r.stderr


def test_notify_failure_logs_stderr_and_returns_zero(tmp_path):
    r, _ = _run(tmp_path, "exit 1")
    assert "ERROR BUI-1508: Telegram alert not sent" in r.stderr
    assert "rc=0" in r.stdout


def test_no_osascript_left():
    assert "osascript" not in SCRIPT.read_text().replace("never shows", "")
