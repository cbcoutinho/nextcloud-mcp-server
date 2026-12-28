"""Run scripts/provision-greenmail-account.sh against stubbed docker/curl.

The script needs a live compose stack, so these replace ``docker``, ``curl``
and ``sleep`` on ``PATH`` with small shell stubs. They pin the two behaviours
single-user CI depends on (Deck card #2716): a re-run against an account that
already exists exits 0 without creating another, and a GreenMail that never
becomes ready fails the script instead of only warning.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest


_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "provision-greenmail-account.sh"
)

# The export output is long on purpose: a `grep -q` that stops reading early
# must not turn the "account exists" check into a failure.
_DOCKER_STUB = r"""#!/bin/bash
args="$*"
case "${args}" in
  *"mail:account:export"*)
    if [ -n "${STUB_HAS_ACCOUNT:-}" ]; then
      echo "Account 7:"
      for i in $(seq 1 5000); do echo "- line ${i}"; done
    fi ;;
  *"config:app:get mail installed_version"*) echo "6.0.0" ;;
  *"mail:account:create"*) echo create >> "${STUB_LOG}" ;;
  *" curl "*)
    cat >/dev/null
    case "${args}" in
      *"GET"*) echo '{"mailboxes":[{"databaseId":3,"name":"Trash"},{"databaseId":4,"name":"Archive"}]}' ;;
      *) echo '{"message":"exists"}' ;;
    esac ;;
esac
exit 0
"""


def _stub(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run(tmp_path: Path, *, ready: bool, has_account: bool):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir, "docker", _DOCKER_STUB)
    _stub(bin_dir, "curl", f"#!/bin/bash\nexit {0 if ready else 7}\n")
    _stub(bin_dir, "sleep", "#!/bin/bash\nexit 0\n")
    log = tmp_path / "calls.log"
    log.touch()
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "GREENMAIL_READINESS_ATTEMPTS": "2",
    }
    if has_account:
        env["STUB_HAS_ACCOUNT"] = "1"
    proc = subprocess.run(
        ["bash", str(_SCRIPT), "admin", "admin@example.org"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc, log.read_text()


pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        shutil.which("bash") is None or shutil.which("python3") is None,
        reason="needs bash and python3",
    ),
]


def test_second_run_against_existing_account_exits_zero(tmp_path):
    proc, calls = _run(tmp_path, ready=True, has_account=True)

    assert proc.returncode == 0, proc.stderr
    assert "already exists" in proc.stdout
    assert "create" not in calls


def test_first_run_creates_the_account(tmp_path):
    proc, calls = _run(tmp_path, ready=True, has_account=False)

    assert proc.returncode == 0, proc.stderr
    assert "create" in calls


def test_prints_the_mail_app_version(tmp_path):
    proc, _ = _run(tmp_path, ready=True, has_account=True)

    assert "Nextcloud Mail app version: 6.0.0" in proc.stdout


def test_readiness_timeout_fails_naming_the_url(tmp_path):
    proc, calls = _run(tmp_path, ready=False, has_account=False)

    assert proc.returncode != 0
    assert "http://localhost:8085/api/service/readiness" in proc.stderr
    assert "create" not in calls
