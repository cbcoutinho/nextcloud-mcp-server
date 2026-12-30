"""With Nextcloud's brute-force protection on, one client's wrong passwords must
not get the MCP server blocked for everyone.
"""

import json
import subprocess

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.multi_user_basic]

SERVICE = "mcp-multi-user-basic"

# Runs inside the MCP container, so the last request comes from the address
# Nextcloud would block. Loopback is a trusted proxy by default, so the burst can
# claim a documentation address and leave the limits of other tests alone.
PROBE = """
import json, httpx2
HEADERS = {"OCS-APIRequest": "true", "Accept": "application/json"}
burst = [
    httpx2.post(
        "http://127.0.0.1:8000/mcp",
        auth=(f"nobody{i}", "wrong"),
        headers={"X-Forwarded-For": "198.51.100.77"},
        json={},
        timeout=30,
    ).status_code
    for i in range(20)
]
direct = httpx2.get(
    "http://app:80/ocs/v2.php/cloud/user",
    auth=("admin", "admin"), headers=HEADERS, timeout=30,
).status_code
print(json.dumps({"burst": burst, "direct": direct}))
"""


def _exec(service: str, *command: str, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", service, *command],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _protection(enabled: bool) -> None:
    _exec(
        "app",
        "php",
        "/var/www/html/occ",
        "config:system:set",
        "auth.bruteforce.protection.enabled",
        f"--value={str(enabled).lower()}",
        "--type=boolean",
    )


@pytest.fixture
def bruteforce_protection():
    """The dev stack ships with the protection off."""
    address = _exec(SERVICE, "hostname", "-i").split()[0]
    reset = ("php", "/var/www/html/occ", "security:bruteforce:reset", address)
    _protection(True)
    try:
        _exec("app", *reset)
        yield
    finally:
        _exec("app", *reset)
        _protection(False)


async def test_wrong_passwords_do_not_get_the_server_blocked(bruteforce_protection):
    result = json.loads(_exec(SERVICE, "python", "-", stdin=PROBE).splitlines()[-1])

    assert result["burst"][0] == 401
    assert result["burst"][-1] == 429, "the server must stop the burst itself"
    assert result["direct"] == 200, "Nextcloud blocked the MCP server"
