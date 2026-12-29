"""``VECTOR_BACKEND`` (ADR-047): default ``qdrant``, ``lance`` accepted with
its settings, anything else fails."""

import pytest

from nextcloud_mcp_server.config import Settings, _reload_config, get_settings
from nextcloud_mcp_server.vector.store import VECTOR_BACKENDS

pytestmark = pytest.mark.unit


def test_default_is_qdrant(monkeypatch):
    monkeypatch.delenv("VECTOR_BACKEND", raising=False)
    _reload_config()
    assert get_settings().vector_backend == "qdrant"


def test_env_var_is_read(monkeypatch):
    monkeypatch.setenv("VECTOR_BACKEND", "qdrant")
    _reload_config()
    assert get_settings().vector_backend == "qdrant"


@pytest.mark.parametrize("value", ["LANCE", "QDRANT", ""])
def test_other_values_fail_naming_the_setting(value):
    with pytest.raises(ValueError, match="VECTOR_BACKEND"):
        Settings(vector_backend=value)


def test_unknown_env_value_fails_at_startup(monkeypatch):
    monkeypatch.setenv("VECTOR_BACKEND", "elsewhere")
    _reload_config()
    with pytest.raises(ValueError, match="VECTOR_BACKEND"):
        get_settings()


def test_config_and_store_package_agree(tmp_path):
    for backend in VECTOR_BACKENDS:
        settings = Settings(vector_backend=backend, lance_table_uri=str(tmp_path))
        assert settings.vector_backend == backend
