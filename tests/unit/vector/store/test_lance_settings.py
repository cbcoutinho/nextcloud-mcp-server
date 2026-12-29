"""``LANCE_*`` startup checks (ADR-047): a local folder only."""

import logging
import re
import subprocess
import sys

import pytest

from nextcloud_mcp_server.config import Settings

pytestmark = pytest.mark.unit


def _lance(**kwargs) -> Settings:
    return Settings(vector_backend="lance", **kwargs)


def test_missing_table_uri_fails_naming_the_setting():
    with pytest.raises(ValueError, match="LANCE_TABLE_URI"):
        _lance()


@pytest.mark.parametrize("uri", ["s3://bucket/index", "gs://b/i", "az://c/i"])
def test_object_storage_uri_fails_without_a_card_number(uri):
    with pytest.raises(ValueError, match="LANCE_TABLE_URI") as exc:
        _lance(lance_table_uri=uri)
    message = str(exc.value)
    assert "Object storage is not available yet" in message
    assert not re.search(r"#\d", message)


def test_unknown_index_type_fails_naming_the_setting(tmp_path):
    with pytest.raises(ValueError, match="LANCE_VECTOR_INDEX_TYPE"):
        _lance(lance_table_uri=str(tmp_path), lance_vector_index_type="HNSW")


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("lance_exact_scan_max_rows", "LANCE_EXACT_SCAN_MAX_ROWS"),
        ("lance_nprobes", "LANCE_NPROBES"),
        ("lance_vector_index_partitions", "LANCE_VECTOR_INDEX_PARTITIONS"),
        ("lance_vector_index_num_bits", "LANCE_VECTOR_INDEX_NUM_BITS"),
        ("lance_vector_index_sample_rate", "LANCE_VECTOR_INDEX_SAMPLE_RATE"),
    ],
)
@pytest.mark.parametrize("value", [0, -3, "many"])
def test_numeric_settings_must_be_positive_integers(tmp_path, field, name, value):
    with pytest.raises(ValueError, match=name):
        _lance(lance_table_uri=str(tmp_path), **{field: value})


def test_plain_path_and_file_uri_are_accepted(tmp_path):
    assert _lance(lance_table_uri=str(tmp_path)).lance_table_uri == str(tmp_path)
    uri = f"file://{tmp_path}"
    assert _lance(lance_table_uri=uri).lance_table_uri == uri


def test_lance_settings_with_qdrant_warn(caplog, tmp_path):
    with caplog.at_level(logging.WARNING, logger="nextcloud_mcp_server.config"):
        Settings(
            vector_backend="qdrant", lance_table_uri=str(tmp_path), lance_nprobes=5
        )
    assert "LANCE_TABLE_URI" in caplog.text and "LANCE_NPROBES" in caplog.text


def test_qdrant_backend_never_imports_pylance():
    code = (
        "import sys\n"
        "from nextcloud_mcp_server.config import Settings\n"
        "import nextcloud_mcp_server.vector.store.factory\n"
        "import nextcloud_mcp_server.vector.store.qdrant\n"
        "Settings(vector_backend='qdrant')\n"
        "assert 'lance' not in sys.modules, 'lance imported'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


async def test_lance_without_the_extra_fails_naming_it(monkeypatch, tmp_path):
    from nextcloud_mcp_server.vector.store import factory

    monkeypatch.setenv("VECTOR_BACKEND", "lance")
    monkeypatch.setenv("LANCE_TABLE_URI", str(tmp_path))
    from nextcloud_mcp_server.config import _reload_config

    _reload_config()
    # The extra is missing: ``import lance`` fails.
    monkeypatch.setitem(sys.modules, "lance", None)
    for name in list(sys.modules):
        if name.startswith("nextcloud_mcp_server.vector.store.lance"):
            monkeypatch.delitem(sys.modules, name)
    try:
        with pytest.raises(RuntimeError, match=r"'lance' extra"):
            await factory.get_vector_store()
    finally:
        monkeypatch.delenv("VECTOR_BACKEND")
        _reload_config()
