"""``LANCE_*`` startup checks (ADR-047): a local folder only."""

import logging
import re
import subprocess
import sys

import pytest

from nextcloud_mcp_server import lance_settings as lance_options
from nextcloud_mcp_server.config import Settings

pytestmark = pytest.mark.unit


def _lance(**kwargs) -> Settings:
    return Settings(vector_backend="lance", **kwargs)


def test_missing_table_uri_fails_naming_the_setting():
    with pytest.raises(ValueError, match="LANCE_TABLE_URI"):
        _lance()


@pytest.mark.parametrize("uri", ["gs://b/i", "az://c/i", "http://h/i"])
def test_other_schemes_fail_without_a_card_number(uri):
    with pytest.raises(ValueError, match="LANCE_TABLE_URI") as exc:
        _lance(lance_table_uri=uri)
    assert not re.search(r"#\d", str(exc.value))


# --- S3 (AC-1, AC-26) -------------------------------------------------------------

_AWS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


@pytest.fixture
def no_aws(monkeypatch):
    for key in _AWS:
        monkeypatch.delenv(key, raising=False)


def test_s3_uri_accepted_with_both_keys(no_aws, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    settings = _lance(
        lance_table_uri="s3://bucket/index",
        lance_access_key_id="id",
        lance_secret_access_key="secret",
    )
    assert settings.lance_s3_settings().access_key_id == "id"


def test_s3_uri_accepted_without_any_key(no_aws):
    assert _lance(lance_table_uri="s3://bucket/index").lance_commit == "auto"


@pytest.mark.parametrize(
    "keys",
    [{"lance_access_key_id": "id"}, {"lance_secret_access_key": "secret"}],
)
def test_one_key_alone_fails_naming_both(no_aws, keys):
    with pytest.raises(ValueError) as exc:
        _lance(lance_table_uri="s3://bucket/index", **keys)
    assert "LANCE_ACCESS_KEY_ID" in str(exc.value)
    assert "LANCE_SECRET_ACCESS_KEY" in str(exc.value)


@pytest.mark.parametrize("ambient", [(_AWS[0],), (_AWS[1],), _AWS])
def test_ambient_aws_keys_without_lance_keys_fail(no_aws, monkeypatch, ambient):
    for key in ambient:
        monkeypatch.setenv(key, "ambient")
    with pytest.raises(ValueError) as exc:
        _lance(lance_table_uri="s3://bucket/index")
    message = str(exc.value)
    assert "LANCE_ACCESS_KEY_ID" in message
    assert "LANCE_SECRET_ACCESS_KEY" in message
    assert not re.search(r"#\d", message)


def test_ambient_aws_keys_do_not_matter_for_a_local_folder(
    no_aws, monkeypatch, tmp_path
):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient")
    assert _lance(lance_table_uri=str(tmp_path)).lance_table_uri == str(tmp_path)


def test_lance_commit_refuses_unknown_values(tmp_path):
    with pytest.raises(ValueError, match="LANCE_COMMIT") as exc:
        _lance(lance_table_uri=str(tmp_path), lance_commit="dynamo")
    assert "must be one of" in str(exc.value)
    assert not re.search(r"#\d", str(exc.value))


def test_storage_options_hold_what_is_set():
    s3 = lance_options.S3Settings(
        endpoint="http://minio:9000",
        region="eu-west-1",
        access_key_id="id",
        secret_access_key="secret",
        path_style=True,
        unsigned_payload=True,
    )
    assert lance_options.storage_options(s3) == {
        "aws_endpoint": "http://minio:9000",
        "allow_http": "true",
        "aws_region": "eu-west-1",
        "aws_access_key_id": "id",
        "aws_secret_access_key": "secret",
        "aws_virtual_hosted_style_request": "false",
        "aws_unsigned_payload": "true",
    }


def test_storage_options_without_keys_leave_login_to_lance():
    s3 = lance_options.S3Settings(endpoint="https://s3.example.test", region="r")
    opts = lance_options.storage_options(s3)
    assert opts == {"aws_endpoint": "https://s3.example.test", "aws_region": "r"}
    assert not any("key" in k for k in opts)


def test_settings_build_storage_options(no_aws):
    settings = _lance(
        lance_table_uri="s3://bucket/index",
        lance_endpoint="http://minio:9000",
        lance_path_style=True,
        lance_s3_unsigned_payload=True,
    )
    opts = lance_options.storage_options(settings.lance_s3_settings())
    assert opts["aws_unsigned_payload"] == "true"
    assert opts["allow_http"] == "true"


# --- caches, preload, candidates (AC-29) ------------------------------------------


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("lance_index_cache_size_bytes", "LANCE_INDEX_CACHE_SIZE_BYTES"),
        ("lance_metadata_cache_size_bytes", "LANCE_METADATA_CACHE_SIZE_BYTES"),
        ("lance_preload_timeout_seconds", "LANCE_PRELOAD_TIMEOUT_SECONDS"),
    ],
)
@pytest.mark.parametrize("value", [0, -1, "big"])
def test_cache_and_preload_settings_must_be_positive(tmp_path, field, name, value):
    with pytest.raises(ValueError, match=name):
        _lance(lance_table_uri=str(tmp_path), **{field: value})


def test_cache_defaults_are_well_below_lance_defaults(tmp_path):
    settings = _lance(lance_table_uri=str(tmp_path))
    gib = 1024**3
    assert settings.lance_index_cache_size_bytes <= 6 * gib // 8
    assert settings.lance_metadata_cache_size_bytes <= gib // 8


@pytest.mark.parametrize("value", [-1, "many"])
def test_search_candidates_must_not_be_negative(tmp_path, value):
    with pytest.raises(ValueError, match="LANCE_SEARCH_CANDIDATES"):
        _lance(lance_table_uri=str(tmp_path), lance_search_candidates=value)


def test_config_index_types_are_the_store_list():
    from nextcloud_mcp_server.vector.store.lance import store  # noqa: PLC0415

    assert store.VECTOR_INDEX_TYPES is lance_options.VECTOR_INDEX_TYPES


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
        ("lance_write_batch_max_rows", "LANCE_WRITE_BATCH_MAX_ROWS"),
        ("lance_write_conflict_rounds", "LANCE_WRITE_CONFLICT_ROUNDS"),
    ],
)
@pytest.mark.parametrize("value", [0, -3, "many"])
def test_numeric_settings_must_be_positive_integers(tmp_path, field, name, value):
    with pytest.raises(ValueError, match=name):
        _lance(lance_table_uri=str(tmp_path), **{field: value})


@pytest.mark.parametrize(
    ("field", "name"),
    [
        ("lance_nprobes", "LANCE_NPROBES"),
        ("lance_vector_index_partitions", "LANCE_VECTOR_INDEX_PARTITIONS"),
    ],
)
def test_auto_settings_take_auto_or_a_positive_integer(tmp_path, field, name):
    for value in ("auto", "AUTO", 1, 64):
        assert getattr(_lance(lance_table_uri=str(tmp_path), **{field: value}), field)
    for value in (0, -1, "automatic", "", 2.5, True):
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


def test_write_conflict_rounds_default_to_five(tmp_path):
    assert _lance(lance_table_uri=str(tmp_path)).lance_write_conflict_rounds == 5


@pytest.mark.parametrize(("queue", "default"), [("", 50_000), ("postgres", 200_000)])
def test_upkeep_vector_build_cap_default_and_explicit(
    tmp_path, monkeypatch, queue, default
):
    """The measured peak (about 1.5 GB at 200,000 rows) is above 0.9 GB: the
    default is 50,000 where the API server runs the upkeep, 200,000 in the
    worker; an explicit value wins in both."""
    from nextcloud_mcp_server.vector.store.lance.maintenance import (  # noqa: PLC0415
        schedules_here,
    )

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/app")
    base = {
        "vector_backend": "lance",
        "lance_table_uri": str(tmp_path),
        "ingest_queue": queue,
    }
    settings = Settings(**base)
    assert schedules_here(settings, worker=False) is (queue == "")
    assert settings.lance_upkeep_vector_build_max_rows_value() == default
    explicit = Settings(**base, lance_upkeep_vector_build_max_rows="50000")
    assert explicit.lance_upkeep_vector_build_max_rows_value() == 50_000


def test_key_index_unindexed_rows_default_and_off(tmp_path):
    s = _lance(lance_table_uri=str(tmp_path / "t"))
    assert s.lance_key_index_unindexed_rows_value() == 2_000
    off = _lance(lance_table_uri=str(tmp_path / "t"), lance_key_index_unindexed_rows=0)
    assert off.lance_key_index_unindexed_rows_value() == 0


@pytest.mark.parametrize("value", [-1, "many", True])
def test_invalid_key_index_unindexed_rows_stops_startup(tmp_path, value):
    with pytest.raises(ValueError, match="LANCE_KEY_INDEX_UNINDEXED_ROWS"):
        _lance(
            lance_table_uri=str(tmp_path / "t"), lance_key_index_unindexed_rows=value
        )


def test_settled_upkeep_settings_default_and_off(tmp_path):
    s = _lance(lance_table_uri=str(tmp_path / "t"))
    assert s.lance_upkeep_settle_seconds() == 60
    assert s.lance_upkeep_settled_unindexed_rows_value() == 2_000
    off = _lance(
        lance_table_uri=str(tmp_path / "t"),
        lance_upkeep_settle="0",
        lance_upkeep_settled_unindexed_rows=0,
    )
    assert off.lance_upkeep_settle_seconds() == 0
    assert off.lance_upkeep_settled_unindexed_rows_value() == 0


@pytest.mark.parametrize(
    ("field", "name", "value"),
    [
        ("lance_upkeep_settle", "LANCE_UPKEEP_SETTLE", "-1"),
        ("lance_upkeep_settle", "LANCE_UPKEEP_SETTLE", "soon"),
        (
            "lance_upkeep_settled_unindexed_rows",
            "LANCE_UPKEEP_SETTLED_UNINDEXED_ROWS",
            -1,
        ),
        (
            "lance_upkeep_settled_unindexed_rows",
            "LANCE_UPKEEP_SETTLED_UNINDEXED_ROWS",
            "many",
        ),
        (
            "lance_upkeep_settled_unindexed_rows",
            "LANCE_UPKEEP_SETTLED_UNINDEXED_ROWS",
            True,
        ),
    ],
)
def test_invalid_settled_upkeep_setting_stops_startup(tmp_path, field, name, value):
    with pytest.raises(ValueError, match=name):
        _lance(lance_table_uri=str(tmp_path / "t"), **{field: value})


def test_payload_rewrite_max_rows_default_and_off(tmp_path):
    s = _lance(lance_table_uri=str(tmp_path / "t"))
    assert s.lance_payload_rewrite_max_rows_value() == 5_000
    off = _lance(lance_table_uri=str(tmp_path / "t"), lance_payload_rewrite_max_rows=0)
    assert off.lance_payload_rewrite_max_rows_value() == 0


@pytest.mark.parametrize("value", [-1, "many", True, 1.5])
def test_invalid_payload_rewrite_max_rows_stops_startup(tmp_path, value):
    with pytest.raises(ValueError, match="LANCE_PAYLOAD_REWRITE_MAX_ROWS"):
        _lance(
            lance_table_uri=str(tmp_path / "t"), lance_payload_rewrite_max_rows=value
        )
