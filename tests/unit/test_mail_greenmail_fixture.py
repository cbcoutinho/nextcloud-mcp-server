"""The GreenMail fixture fails, rather than skips, while GreenMail is up.

Deck card #2716: a skip in ``provisioned_mail_account`` hid every GreenMail
test in single-user CI. The decision lives in ``_check_provisioning`` so it can
be tested without a live stack.
"""

import subprocess

import pytest

from tests.integration.test_mail_greenmail import _check_provisioning

pytestmark = pytest.mark.unit


def _proc(returncode: int) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["bash"], returncode=returncode, stdout="out-text", stderr="err-text"
    )


def test_success_neither_fails_nor_skips():
    _check_provisioning(_proc(0), lambda: pytest.fail("must not probe"))


def test_failure_while_greenmail_is_up_fails_with_output():
    with pytest.raises(pytest.fail.Exception) as exc:
        _check_provisioning(_proc(1), lambda: True)
    assert "out-text" in str(exc.value)
    assert "err-text" in str(exc.value)


def test_failure_while_greenmail_is_down_skips():
    with pytest.raises(pytest.skip.Exception):
        _check_provisioning(_proc(1), lambda: False)
