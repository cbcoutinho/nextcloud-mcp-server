"""Settings isolation for the unit tier: reload dynaconf after a test only when
the test changed config. Used by the autouse fixture in ``conftest.py`` and
tested in ``test_settings_isolation.py``. See docs/testing.md, "Settings
isolation"."""

import copy
import os

from nextcloud_mcp_server import config as _config


def env_without_pytest_bookkeeping() -> dict[str, str]:
    """``os.environ`` minus ``PYTEST_CURRENT_TEST``, which pytest rewrites for
    every phase of every test and so always differs."""
    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    return env


def settings_baseline() -> dict:
    """A fresh load of the current environment's settings. Deep-copied, so a
    test mutating a nested value in place can't also change the baseline."""
    _config._dynaconf.reload()
    return copy.deepcopy(_config._dynaconf.as_dict())


def restore_settings(env_before: dict[str, str], baseline: dict) -> bool:
    """Reload dynaconf if the environment or the settings drifted from
    ``baseline``. Returns whether it reloaded."""
    if (
        env_without_pytest_bookkeeping() == env_before
        and _config._dynaconf.as_dict() == baseline
    ):
        return False
    _config._dynaconf.reload()
    # A key set with set_override() survives reload(). Left in place, a new
    # key would make every later test differ from the baseline and pay the
    # reload, as TEST_CACHE_INVALIDATION_PROBE once did for ~2,700 tests, and
    # an override of a declared key (the CLI sets NEXTCLOUD_HOST and others)
    # would leak its value into later tests on the same worker. So unset
    # every key that is new or still differs after the reload, then reload
    # again so the declared ones come back from the defaults and the env.
    # Re-setting a changed key to its baseline value instead would pin an
    # override that a later monkeypatch.setenv can't beat.
    current = _config._dynaconf.as_dict()
    changed = {
        key for key in current.keys() & baseline.keys() if current[key] != baseline[key]
    }
    # set() of a new key also records it in dynaconf's defaults, from which
    # every later reload() would bring it back, so drop it there too.
    defaults = _config._dynaconf.__core__.config.defaults
    for key in current.keys() - baseline.keys():
        _config._dynaconf.unset(key, force=True)
        defaults.pop(key, None)
    for key in changed:
        _config._dynaconf.unset(key, force=True)
    if changed:
        _config._dynaconf.reload()
    return True
