"""Admin payload-backfill endpoint (design §10.2)."""

import json

from nextcloud_mcp_server.api.management import AdminScopeRequired
from nextcloud_mcp_server.config import Settings
from nextcloud_mcp_server.vector import payload_keys
from nextcloud_mcp_server.vector.store import IsEmpty


def _request(mocker):
    return mocker.MagicMock()


async def test_backfill_requires_admin_scope(mocker):
    from nextcloud_mcp_server.admin import payload_backfill as mod

    mocker.patch.object(
        mod, "require_admin_scope", side_effect=AdminScopeRequired("nope")
    )
    resp = await mod.handle_payload_backfill(_request(mocker))
    assert resp.status_code == 403


async def test_backfill_unauthorized_on_auth_error(mocker):
    from nextcloud_mcp_server.admin import payload_backfill as mod

    mocker.patch.object(mod, "require_admin_scope", side_effect=ValueError("no token"))
    resp = await mod.handle_payload_backfill(_request(mocker))
    assert resp.status_code == 401


async def test_backfill_happy_path_sets_keys_and_sentinel(mocker):
    from nextcloud_mcp_server.admin import payload_backfill as mod

    mocker.patch.object(mod, "require_admin_scope", return_value="admin")
    mocker.patch.object(
        mod, "get_settings", return_value=Settings(vector_sync_enabled=True)
    )
    store = mocker.AsyncMock()
    mocker.patch.object(mod, "get_vector_store", return_value=store)
    embed = mocker.MagicMock()
    embed.get_dimension.return_value = 4
    # Patch the name bound in `mod`, not in nextcloud_mcp_server.providers: the
    # module does `from ...providers import get_provider` at import
    # time, so patching the source module leaves mod's reference pointing at the
    # real function. That made the real call raise, the endpoint's
    # `except Exception` swallow it, and the sentinel never get upserted.
    mocker.patch.object(mod, "get_provider", return_value=embed)

    resp = await mod.handle_payload_backfill(_request(mocker))
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["status"] == "ok"
    # processor_version, pipeline_tier, embedding_identity: one batched call
    # with one update per key, each limited to chunks missing that key.
    store.update_payloads.assert_awaited_once()
    [updates] = store.update_payloads.await_args.args
    assert [(u.changes, u.filter, u.ids) for u in updates] == [
        ({key: value}, IsEmpty(key), None)
        for key, value in {
            payload_keys.PROCESSOR_VERSION: "backfill",
            payload_keys.PIPELINE_TIER: "fast",
            payload_keys.EMBEDDING_IDENTITY: mocker.ANY,
        }.items()
    ]
    assert set(body["keys_applied"].values()) == {"set-where-missing"}
    store.set_collection_metadata.assert_awaited_once()
    assert store.set_collection_metadata.await_args.args[0]["dimension"] == 4
    assert body["sentinel_upserted"] is True
    assert body["keys_error"] is None


async def test_backfill_failed_batch_is_reported_as_a_whole(mocker):
    """A failing batched call marks every key unconfirmed, not "not written".

    The store may have applied part of the batch before it raised, so the
    report names the error once for the whole batch and the sentinel step
    still runs.
    """
    from nextcloud_mcp_server.admin import payload_backfill as mod

    mocker.patch.object(mod, "require_admin_scope", return_value="admin")
    mocker.patch.object(
        mod, "get_settings", return_value=Settings(vector_sync_enabled=True)
    )
    store = mocker.AsyncMock()
    store.update_payloads.side_effect = TimeoutError("store timed out")
    mocker.patch.object(mod, "get_vector_store", return_value=store)
    embed = mocker.MagicMock()
    embed.get_dimension.return_value = 4
    mocker.patch.object(mod, "get_provider", return_value=embed)

    resp = await mod.handle_payload_backfill(_request(mocker))
    assert resp.status_code == 200
    body = json.loads(resp.body)
    store.update_payloads.assert_awaited_once()
    assert body["keys_applied"] == dict.fromkeys(
        [
            payload_keys.PROCESSOR_VERSION,
            payload_keys.PIPELINE_TIER,
            payload_keys.EMBEDDING_IDENTITY,
        ],
        "unconfirmed",
    )
    assert body["keys_error"] == "store timed out"
    assert body["sentinel_upserted"] is True
