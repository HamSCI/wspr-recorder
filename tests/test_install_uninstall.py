"""install.sh --uninstall removes what the installer built and nothing else.

$INSTALL_DIR is the source checkout as well, so removing it whole took the
operator's local changes and this script with it.
"""

import subprocess
from pathlib import Path

INSTALL_SH = Path(__file__).resolve().parent.parent / "install.sh"


def test_uninstall_keeps_the_checkout(tmp_path):
    text = INSTALL_SH.read_text()
    body = text[text.index("uninstall() {"):text.index("show_status() {")]
    checkout = tmp_path / "wspr-recorder"
    (checkout / "venv" / "bin").mkdir(parents=True)
    (checkout / "local-change.py").write_text("mine")
    (tmp_path / "run").mkdir()
    # Commands that would touch the machine become no-ops, and `rm` refuses
    # anything outside the test's own folder.
    script = f"""set -e
info() {{ echo "$1"; }}
systemctl() {{ :; }}
id() {{ return 1; }}
rm() {{ local a; for a in "$@"; do
    [[ "$a" == -* || "$a" != "{tmp_path}"/* ]] || command rm -rf "$a"; done; }}
INSTALL_DIR={checkout} RUN_DIR={tmp_path}/run OUTPUT_DIR={tmp_path}/out
CONFIG_DIR={tmp_path}/etc SERVICE_USER=nobody-here
{body}
uninstall
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (checkout / "local-change.py").read_text() == "mine"
    assert not (checkout / "venv").exists()
    assert not (tmp_path / "run").exists()
    assert str(checkout) in r.stdout
