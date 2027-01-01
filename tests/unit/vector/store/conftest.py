"""Shared fixtures of the vector store unit tests."""

import pytest


@pytest.fixture(autouse=True)
def _restore_lance_io_buffer(monkeypatch):
    """The commands set LANCE_DEFAULT_IO_BUFFER_SIZE in the process; undo it.

    ``setenv`` then ``delenv`` records the variable's original state, so the
    value a command sets during a test is removed (or restored) afterwards.
    """
    monkeypatch.setenv("LANCE_DEFAULT_IO_BUFFER_SIZE", "0")
    monkeypatch.delenv("LANCE_DEFAULT_IO_BUFFER_SIZE")


@pytest.fixture(autouse=True)
def _restore_lance_io_threads(monkeypatch):
    """The commands set LANCE_IO_THREADS in the process; undo it (as above)."""
    monkeypatch.setenv("LANCE_IO_THREADS", "0")
    monkeypatch.delenv("LANCE_IO_THREADS")


@pytest.fixture(autouse=True)
def _keep_test_logging(monkeypatch):
    """The ``vector-store`` commands call setup_logging, which replaces the
    root logger's handlers (caplog's included). Tests that need the real one
    set ``cli.setup_logging`` back themselves."""
    from nextcloud_mcp_server import cli  # noqa: PLC0415

    monkeypatch.setattr(cli, "setup_logging", lambda **_kwargs: None)
