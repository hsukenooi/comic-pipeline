"""BUI-1657: deploy.sh fails on a copied eBay tools install or a missing key."""
import os
import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
SCRIPT = SCRIPTS / "lib" / "check-ebay-install.sh"


def run(tmp_path, body):
    """Run the check against a stand-in `ebay-sold-comps` on PATH."""
    repo, bin_dir = tmp_path / "repo", tmp_path / "bin"
    repo.mkdir()
    bin_dir.mkdir()
    tool = bin_dir / "ebay-sold-comps"
    tool.write_text("#!/bin/bash\n" + body.format(repo=repo.resolve()))
    tool.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:/usr/bin:/bin", SOLD_COMPS_KEY="from-shell")
    return subprocess.run(["/bin/bash", str(SCRIPT), str(repo)],
                          capture_output=True, text=True, env=env)


FOUND = 'echo "SOLD_COMPS_KEY found; source {repo}/apps/ebay/src/sold_comps.py"\n'


def test_editable_install_with_key_passes(tmp_path):
    r = run(tmp_path, '[ "$1" = --check-key ] || exit 9\n' + FOUND)
    assert r.returncode == 0 and r.stdout.startswith("OK")


def test_copied_install_fails(tmp_path):
    r = run(tmp_path, 'echo "SOLD_COMPS_KEY found; source /x/site-packages/sold_comps.py"\n')
    assert r.returncode == 1
    assert "not an editable install" in r.stderr and "site-packages" in r.stderr


def test_missing_key_fails(tmp_path):
    r = run(tmp_path, 'echo "Error: SOLD_COMPS_KEY not found." >&2\nexit 2\n')
    assert r.returncode == 1 and "SOLD_COMPS_KEY not found" in r.stderr


def test_key_exported_in_the_shell_does_not_hide_a_missing_one(tmp_path):
    # The scheduled jobs run without the deployer's shell environment.
    r = run(tmp_path, '[ -n "$SOLD_COMPS_KEY" ] || exit 2\n' + FOUND)
    assert r.returncode == 1


def test_deploy_runs_the_check():
    assert 'lib/check-ebay-install.sh" "$REPO_ROOT" || fail=1' in (
        SCRIPTS / "deploy.sh").read_text()
