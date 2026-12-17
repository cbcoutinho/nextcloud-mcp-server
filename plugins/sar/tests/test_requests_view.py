"""Subject access requests: the tools over a real database, and the redaction
processor with a faked export."""

from types import SimpleNamespace

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_mcp_sar import requests_view, workflow
from nextcloud_mcp_sar.export import ExportCancelled, ExportError

from nextcloud_mcp_server.auth import storage
from nextcloud_mcp_server.auth.storage import RefreshTokenStorage
from nextcloud_mcp_server.baskets import store

pytestmark = pytest.mark.unit


@pytest.fixture
async def sar(monkeypatch, tmp_path):
    """The tools without their scope check, which needs a real request."""
    shared = RefreshTokenStorage(db_path=str(tmp_path / "server.db"))
    await shared.initialize()
    monkeypatch.setattr(storage, "_shared_instance", shared)
    monkeypatch.setattr(store, "_uids", {})
    monkeypatch.setattr(store, "_BEAT_SECONDS", 0.01)
    workflow.register()
    folders: list[str] = []

    async def nothing(*_args, **_kwargs):
        return None

    async def create_directory(path):
        folders.append(path)
        return {"status_code": 201}

    async def folder_id(_path):
        return "7"

    async def find_folder(_ids):
        return [{"path": folders[-1]}]

    nc = SimpleNamespace(
        username="u",
        close=nothing,
        webdav=SimpleNamespace(
            _ensure_principal_id=nothing,
            _principal_discovered=True,
            _principal_or_username=lambda: "u",
            create_directory=create_directory,
            get_fileid=folder_id,
            find_files_by_ids=find_folder,
        ),
    )

    async def client(*_):
        return nc

    monkeypatch.setattr(requests_view, "get_client", client)
    monkeypatch.setattr(requests_view, "resolve_background_client", client)
    monkeypatch.setattr(workflow, "get_ner_client", nothing)
    tools = SimpleNamespace(folders=folders, export=None, patch=monkeypatch.setattr)
    for name, fn in vars(requests_view).items():
        if name.startswith("sar_request_"):
            setattr(tools, name.removeprefix("sar_request_"), fn.__wrapped__)
    return tools


async def _in_review(sar) -> int:
    made = await sar.create(None, "Case 1", ["Ann Example"])
    docs = [{"doc_type": "file", "doc_id": str(i)} for i in range(3)]
    add = [requests_view.SarRequestItem(**d) for d in docs]
    await sar.items(None, made.basket_id, add, None, "Ann")
    await sar.transition(None, made.basket_id, "submit")
    return made.basket_id


async def _redact(sar, request_id: int, run_export, then=None):
    sar.patch(workflow, "run_export", run_export)
    async with anyio.create_task_group() as tg:
        sar.patch(requests_view, "background_task_group", lambda: tg)
        await sar.transition(None, request_id, "redact")
        if then is not None:
            await then()
    return (await sar.get(None, request_id)).basket


async def test_a_request_from_collecting_to_disclosed(sar):
    async def export(nc, ner, status, name, keep, items, queries, cancelled):
        assert (keep, len(items), queries) == (["Ann Example"], 3, ["Ann"])
        status.failed_items.append(
            SimpleNamespace(doc_type="file", doc_id="1", error="cannot be read")
        )

    request_id = await _in_review(sar)
    basket = await _redact(sar, request_id, export)
    assert basket.state == "audit"
    assert basket.runs[0].counts == {"ok": 2, "failed": 1}
    assert (
        basket.runs[0]
        .summary["archive_path"]
        .startswith("/Subject access requests/Case 1/")
    )
    assert sar.folders == [workflow.ROOT, f"{workflow.ROOT}/Case 1"]
    with pytest.raises(ToolError, match="acknowledge"):
        await sar.transition(None, request_id, "disclose")
    done = await sar.transition(None, request_id, "disclose", acknowledge_failures=True)
    assert done.basket.state == "disclosed"
    await sar.archive(None, request_id)
    assert (await sar.home(None)).baskets == []


async def test_only_the_list_describes_the_workflow(sar):
    made = await sar.create(None, "Case 1", ["Ann Example"])
    assert "workflow" not in made.model_dump()
    assert [t.id for t in made.transitions] == ["submit", "withdraw"]
    assert (await sar.home(None)).workflow.id == "sar"


async def test_a_redaction_that_cannot_finish_goes_back_to_review(sar):
    async def export(*_args, **_kwargs):
        raise ExportError("name detection is unavailable")

    basket = await _redact(sar, await _in_review(sar), export)
    assert (basket.state, basket.runs[0].state) == ("review", "failed")
    assert basket.runs[0].message == "name detection is unavailable"


async def test_stopping_a_redaction_discloses_nothing(sar):
    started = anyio.Event()

    async def export(*_args, cancelled):
        started.set()
        while not cancelled():
            await anyio.sleep(0.01)
        raise ExportCancelled

    request_id = await _in_review(sar)

    async def stop():
        await started.wait()
        await sar.cancel(None, request_id)

    basket = await _redact(sar, request_id, export, stop)
    assert (basket.state, basket.runs[0].state) == ("review", "cancelled")
    assert basket.runs[0].summary == {}


@pytest.mark.parametrize(
    ("asked", "sent"),
    [
        ({}, ("hybrid", "document", 0.0)),
        ({"min_relevance": 0.4}, ("hybrid", "document", 0.4)),
        # Dense search cannot group by document, and an exact match has no ranking.
        ({"algorithm": "semantic"}, ("semantic", "chunk", 0.0)),
        ({"algorithm": "exact", "min_relevance": 0.4}, ("exact", "document", 0.0)),
    ],
)
async def test_the_search_options_reach_the_search(sar, asked, sent):
    seen = {}

    async def search(**kwargs):
        seen.update(kwargs)

    sar.patch(requests_view, "semantic_search", search)
    await sar.search(None, "Ann", folders=["/HR"], doc_types=["file"], **asked)
    assert (seen["algorithm"], seen["granularity"], seen["min_relevance"]) == sent
    assert (seen["path_prefixes"], seen["doc_types"]) == (["/HR"], ["file"])


async def test_the_archives_go_to_the_folder_chosen_for_the_request(sar):
    made = await sar.create(None, "Case 2", ["Ann Example"], "/Team/HR")
    assert made.basket.output_folder == "/Team/HR/Case 2"
    assert sar.folders == ["/Team/HR/Case 2"]
