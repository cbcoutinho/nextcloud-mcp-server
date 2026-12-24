"""The PDF worker subprocess must not import the server (Deck #1474).

anyio starts a worker by re-running the parent's ``__main__`` (the console
script) and then unpickling the worker function, which imports its module. Both
used to pull in the whole server: seconds of CPU and hundreds of MiB before the
first page. Each probe runs in a fresh interpreter, because the test process has
long since imported everything.
"""

import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.unit


def _run(script: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]


def test_worker_imports_exclude_the_server():
    """Loads the installed console script's target and the worker module."""
    _run(
        """
        import sys
        from importlib.metadata import entry_points

        (script,) = entry_points(group="console_scripts", name="nextcloud-mcp-server")
        script.load()
        from nextcloud_mcp_server.document_processors._isolation import (
            _parse_pdf_worker, _slice_pdf_worker, load_classic_pymupdf4llm,
        )
        load_classic_pymupdf4llm()

        allowed = {
            "nextcloud_mcp_server",
            "nextcloud_mcp_server._entry",
            "nextcloud_mcp_server.document_processors",
            "nextcloud_mcp_server.document_processors._isolation",
            "nextcloud_mcp_server.document_processors._pymupdf4llm_classic",
        }
        loaded = {m for m in sys.modules if m.split(".")[0] in ("nextcloud_mcp_server", "mcp")}
        assert loaded == allowed, sorted(loaded - allowed)
        """
    )


def test_processors_register_after_a_submodule_was_imported_first():
    """A submodule import alone registers nothing; the first public name does."""
    _run(
        """
        from nextcloud_mcp_server.document_processors import _isolation, registry

        assert not registry.get_registry().supported_mime_types()

        from nextcloud_mcp_server.document_processors import get_registry

        assert get_registry() is registry.get_registry()
        assert "application/pdf" in get_registry().supported_mime_types()
        """
    )


def test_every_public_name_resolves():
    from nextcloud_mcp_server import document_processors

    for name in document_processors.__all__:
        assert getattr(document_processors, name) is not None
    with pytest.raises(AttributeError):
        _ = document_processors.no_such_name
