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
