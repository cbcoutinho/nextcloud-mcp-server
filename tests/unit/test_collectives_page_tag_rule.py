"""The two-source page rule (``FileAccessPolicy.page_denial``) and the
Collectives tag-name resolver. Every name and path here is invented."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nextcloud_mcp_server.models.collectives import (
    CollectiveTagNames,
    CollectiveTagsUnavailable,
    page_tag_ids,
)
from nextcloud_mcp_server.server.tag_exclusion import FileAccessPolicy

pytestmark = pytest.mark.unit

PATH = "Collectives/Team/Ops/Runbook.md"
NAMES = {"excluded_names": frozenset({"no-ai"}), "allowed_names": frozenset({"ai-ok"})}


def _policy(**kwargs) -> FileAccessPolicy:
    return FileAccessPolicy(**{**NAMES, **kwargs})


@pytest.mark.parametrize(
    ("policy", "tag_names", "error"),
    [
        # Each source alone denies.
        (_policy(excluded={"Collectives/Team/Ops"}), [], "Access denied"),
        (_policy(), ["no-ai"], "Access denied"),
        # An allowed name from either source permits.
        (_policy(allowed={"Collectives/Team"}), [], None),
        (_policy(allowed=set()), ["ai-ok"], None),
        (_policy(allowed=set()), ["misc"], "File not found"),
        # Exclusion wins over an allowed name from the other source.
        (_policy(allowed=set(), excluded={PATH}), ["ai-ok"], "Access denied"),
        (_policy(allowed={"Collectives"}), ["no-ai"], "Access denied"),
        # A failed allowlist lookup denies whatever the Collectives tags say.
        (_policy(deny_all=True), ["ai-ok"], "File not found"),
        # Names compare exactly, as system tag names resolve.
        (_policy(), ["No-AI"], None),
        (_policy(allowed=set()), ["AI-OK"], "File not found"),
    ],
)
def test_page_denial(policy, tag_names, error):
    denial = policy.page_denial(PATH, tag_names)

    if error is None:
        assert denial is None
    else:
        assert denial is not None and error in str(denial)
    assert policy.permits_page(PATH, tag_names) is (error is None)


def _client(**get_tags) -> SimpleNamespace:
    return SimpleNamespace(collectives=SimpleNamespace(get_tags=AsyncMock(**get_tags)))


async def test_tag_list_is_fetched_once_per_collective():
    client = _client(
        side_effect=lambda cid: [{"id": 1, "name": f"tag-{cid}"}, {"id": 2}]
    )
    names = CollectiveTagNames(client)

    assert await names.names(4, [1, 2, 99]) == ["tag-4"]
    assert await names.names(4, [1]) == ["tag-4"]
    assert await names.names(5, [1]) == ["tag-5"]
    assert [c.args for c in client.collectives.get_tags.await_args_list] == [(4,), (5,)]


async def test_a_page_without_tags_fetches_nothing():
    client = _client(return_value=[])

    assert await CollectiveTagNames(client).names(4, []) == []
    client.collectives.get_tags.assert_not_awaited()


async def test_a_failed_tag_list_raises_and_is_not_refetched():
    client = _client(side_effect=RuntimeError("down"))
    names = CollectiveTagNames(client)

    for _ in range(2):
        with pytest.raises(CollectiveTagsUnavailable):
            await names.names(4, [1])
    client.collectives.get_tags.assert_awaited_once()


def test_page_tag_ids_skips_malformed_entries():
    assert page_tag_ids({"tags": [1, "2", None, "x"]}) == [1, 2]
    assert page_tag_ids({"tags": None}) == []
    assert page_tag_ids("not a page") == []
