"""Unit test configuration — shared fixtures for all unit tests."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from nextcloud_mcp_server.api import management

# Re-export the parametrized storage backend fixture so it's auto-discovered
# by every unit test that names it as a parameter, without each test module
# having to import it explicitly.
from tests.fixtures.storage_backend import storage_backend  # noqa: F401
from tests.unit._settings_isolation import (
    env_without_pytest_bookkeeping,
    restore_settings,
    settings_baseline,
)

_UNIT_DIR = Path(__file__).parent


def pytest_collection_modifyitems(items):
    """Mark everything under ``tests/unit/`` as ``unit``.

    CI selects this tier by marker (``pytest -m unit``), not by path, so a file
    that forgot ``pytestmark = pytest.mark.unit`` was silently deselected and
    never ran — 263 tests across 9 files were invisible this way, two of them
    failing on master for over a week. Applying the marker by location makes the
    directory the single source of truth, so a new file cannot reopen the hole
    by omission.

    Note this hook fires once with *every* collected item, not just this
    directory's, so it must filter by path.
    """
    for item in items:
        if _UNIT_DIR in item.path.parents:
            item.add_marker(pytest.mark.unit)


@pytest.fixture
def metric_sample():
    """Return a callable reading a Prometheus sample value (0.0 if absent).

    Shared across the metric unit tests so the helper isn't duplicated per
    module.
    """
    from prometheus_client import REGISTRY

    def _sample(name: str, labels: dict[str, str]) -> float:
        return REGISTRY.get_sample_value(name, labels) or 0.0

    return _sample


@pytest.fixture
def provisioned_searcher(mocker):
    """Let the /api/v1 search endpoints run without a Nextcloud: the caller has
    an app password, no incoming shares, and every result verifies."""
    from nextcloud_mcp_server.api import visualization  # noqa: PLC0415
    from nextcloud_mcp_server.search.access_filter import (  # noqa: PLC0415
        AccessibleScope,
    )

    client = mocker.MagicMock()
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    for name, double in {
        "get_user_client_basic_auth": AsyncMock(return_value=client),
        "list_accessible_scope": AsyncMock(
            side_effect=lambda _sharing, user_id: AccessibleScope(
                owners=[user_id], share_root_ids=[]
            )
        ),
        "verify_search_results": AsyncMock(side_effect=lambda _nc, rows: (rows, 0)),
    }.items():
        mocker.patch.object(visualization, name, double)


@pytest.fixture(scope="session")
def _dynaconf_baseline() -> dict:
    """The settings every test should start from: a fresh load of the
    session's environment."""
    return settings_baseline()


@pytest.fixture(autouse=True)
def _reload_dynaconf_after_test(_dynaconf_baseline: dict):
    """Ensure dynaconf cache is clean between tests.

    Dynaconf caches env var values at load time. Tests that modify os.environ
    must call _reload_config() to refresh the cache. This fixture reloads
    after each test to prevent leaked state.

    A reload costs ~40 ms. Doing it after every one of ~5,000 tests was about
    half of the unit tier's run time, so it now runs only when the test left
    something different: the environment, or the loaded settings (a test that
    reloaded with a patched env, or called ``set_override``). Both checks cost
    well under a millisecond. Autouse fixtures are torn down last, so
    ``monkeypatch`` has already restored ``os.environ`` by this point.

    Uses _dynaconf.reload() directly (without validate_all) since the
    real env may have values that don't pass validators. Tests that need
    validation should call _reload_config() explicitly.
    """
    env_before = env_without_pytest_bookkeeping()
    yield
    from nextcloud_mcp_server import config as _config

    restore_settings(env_before, _dynaconf_baseline)
    # get_settings()/get_nextcloud_ssl_verify()/get_nextcloud_http_keepalive()
    # are @functools.cache'd; reloading dynaconf alone won't refresh them, so
    # clear the settings caches too or a cached value leaks into later tests.
    _config._clear_settings_caches()
    _config._bg_ops_advisories_logged = False


@pytest.fixture(autouse=True)
def _no_stored_scope_restriction(monkeypatch):
    """HTTP routes see no stored app-password scopes, so no test reads the
    developer's token database. Scope tests patch the lookup themselves."""
    monkeypatch.setattr(management, "_get_stored_scopes", AsyncMock(return_value="all"))
