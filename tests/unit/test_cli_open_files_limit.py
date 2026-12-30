"""Unit tests for raising the open files limit at startup (Deck #2881)."""

from __future__ import annotations

import logging
import sys
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from nextcloud_mcp_server import cli
from nextcloud_mcp_server.config import Settings

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform == "win32", reason="no resource module"),
]

UNLIMITED = -1


@pytest.fixture
def limits(mocker):
    """A fake ``resource`` module, so no test changes the real limit."""
    fake = mocker.patch.object(cli, "resource")
    fake.RLIM_INFINITY = UNLIMITED
    return fake


@pytest.mark.parametrize(
    ("soft", "hard", "expected"),
    [
        (1024, 524288, 65536),
        (1024, 4096, 4096),  # the hard limit is lower than the target
        (1024, UNLIMITED, 65536),
    ],
)
def test_a_low_limit_is_raised(limits, soft, hard, expected):
    limits.getrlimit.return_value = (soft, hard)
    cli._raise_open_files_limit()
    limits.setrlimit.assert_called_once_with(limits.RLIMIT_NOFILE, (expected, hard))


@pytest.mark.parametrize(
    ("soft", "hard"),
    [(65536, 524288), (100000, 524288), (4096, 4096), (UNLIMITED, UNLIMITED)],
)
def test_a_high_enough_limit_is_left_alone(limits, soft, hard):
    limits.getrlimit.return_value = (soft, hard)
    cli._raise_open_files_limit()
    limits.setrlimit.assert_not_called()


@pytest.mark.parametrize("error", [ValueError("no"), OSError("no")])
def test_a_refused_change_only_warns(limits, caplog, error):
    limits.getrlimit.return_value = (1024, 524288)
    limits.setrlimit.side_effect = error
    with caplog.at_level(logging.WARNING, logger=cli.logger.name):
        cli._raise_open_files_limit()
    assert "stays at 1024" in caplog.text


class _Raised(Exception):
    pass


def test_run_raises_the_limit_before_serving(mocker):
    mocker.patch.object(cli, "set_override")  # keep dynaconf pristine
    mocker.patch.object(cli, "get_app")
    mocker.patch.object(cli, "get_settings", return_value=Settings())
    mocker.patch("logging.config.dictConfig")
    mocker.patch.object(cli, "_raise_open_files_limit", side_effect=_Raised)
    serve = mocker.patch.object(cli.uvicorn, "run")

    result = CliRunner().invoke(cli.run, [])

    assert isinstance(result.exception, _Raised)
    serve.assert_not_called()


def test_worker_raises_the_limit_before_taking_jobs(mocker):
    mocker.patch.object(
        cli, "get_settings", return_value=SimpleNamespace(ingest_queue="postgres")
    )
    mocker.patch.object(cli, "semantic_installed", return_value=True)
    mocker.patch.object(cli, "_init_worker_observability")
    mocker.patch.object(cli, "_raise_open_files_limit", side_effect=_Raised)
    run_worker = mocker.patch.object(cli, "_run_worker")

    result = CliRunner().invoke(cli.worker, [])

    assert isinstance(result.exception, _Raised)
    run_worker.assert_not_called()
