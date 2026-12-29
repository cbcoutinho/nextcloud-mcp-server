"""Unit tests for tag-based file exclusion (issue #710).

Tests in :class:`TestGetExcludedTagNames` patch ``os.environ`` and call
``_reload_config()`` to make dynaconf observe the patched value. Cleanup
is handled by the autouse ``_reload_dynaconf_after_test`` fixture in
``tests/unit/conftest.py``, which reloads dynaconf after every test.
"""

import logging
import os
from unittest.mock import AsyncMock, patch

import anyio
import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from mcp.server.mcpserver.exceptions import ToolError

from nextcloud_mcp_server.config import _reload_config
from nextcloud_mcp_server.server.tag_exclusion import (
    FileAccessPolicy,
    _normalise_path,
    configured_page_access_policy,
    file_access_policy,
    get_excluded_file_paths,
    get_excluded_tag_names,
    get_file_access_policy,
    is_path_excluded,
)
from tests.unit._collectives_policy_fakes import (
    AI_OK_TAG,
    COLLECTIVE_ID,
    COLLECTIVE_PATH,
    HOLIDAY_PLAN,
    NO_AI_TAG,
    ONBOARDING,
    PROJECTS_DIR,
    PROJECTS_README,
    ROADMAP,
    TE,
    holiday_plan,
    install_collectives,
    no_system_tags,
    not_found,
    onboarding,
    page,
    projects,
    set_tag_settings,
)


class TestNormalisePath:
    @pytest.mark.unit
    def test_strips_leading_and_trailing_slash(self):
        assert _normalise_path("/foo/bar/") == "foo/bar"

    @pytest.mark.unit
    def test_unchanged_when_already_clean(self):
        assert _normalise_path("foo/bar") == "foo/bar"

    @pytest.mark.unit
    def test_empty_string(self):
        assert _normalise_path("") == ""

    @pytest.mark.unit
    def test_keeps_dotdot_and_dot_prefixed_names(self):
        # `..` is left for _reject_path_traversal; names that merely start
        # with dots are ordinary names.
        assert _normalise_path("a/../b") == "a/../b"
        assert _normalise_path("./.hidden/..x/a..b") == ".hidden/..x/a..b"


# Path segments as Nextcloud stores them: no slashes/backslashes, and not
# the `.`/`..` special segments.
_segment = st.text(
    alphabet=st.characters(blacklist_characters="/\\", blacklist_categories=["Cs"]),
    min_size=1,
    max_size=8,
).filter(lambda s: s not in (".", ".."))

# Separators the URL layer collapses to a single `/` between segments.
_separator = st.sampled_from(["/", "//", "\\", "/./", "\\.\\", "/.//", "\\/"])
_prefix = st.sampled_from(["", "/", "./", ".\\", "\\", "//", "/./"])
_suffix = st.sampled_from(["", "/", "//", "\\", "/."])


@st.composite
def _spellings(draw) -> tuple[str, str]:
    """``(non_canonical_spelling, canonical_path)`` of the same file."""
    n = draw(st.integers(min_value=1, max_value=5))
    segments = [draw(_segment) for _ in range(n)]
    canonical = "/".join(segments)
    spelling = draw(_prefix)
    for i, seg in enumerate(segments):
        if i:
            spelling += draw(_separator)
        spelling += seg
    spelling += draw(_suffix)
    return spelling, canonical


class TestNonCanonicalSpellings:
    """GHSA-xg6j-v24f-jv8q: every spelling of an excluded path is excluded."""

    @pytest.mark.unit
    @given(_spellings())
    @example(("./Private/x.txt", "Private/x.txt"))
    @example((".//Private/x.txt", "Private/x.txt"))
    @example(("/./Private/x.txt", "Private/x.txt"))
    @example(("Public/./secret.txt", "Public/secret.txt"))
    @example(("Public//secret.txt", "Public/secret.txt"))
    @example(("\\Private\\x.txt", "Private/x.txt"))
    @example((".\\Private\\x.txt", "Private/x.txt"))
    def test_normalises_to_canonical(self, pair):
        spelling, canonical = pair
        assert _normalise_path(spelling) == canonical

    @pytest.mark.unit
    @given(_spellings())
    def test_idempotent(self, pair):
        once = _normalise_path(pair[0])
        assert _normalise_path(once) == once

    @pytest.mark.unit
    @given(_spellings())
    def test_excluded_file_spelling_is_excluded(self, pair):
        spelling, canonical = pair
        assert is_path_excluded(spelling, {canonical}) is True

    @pytest.mark.unit
    @given(_spellings(), _segment)
    def test_descendant_spelling_of_excluded_dir_is_excluded(self, pair, child):
        spelling, canonical = pair
        assert is_path_excluded(f"{spelling}/./{child}", {canonical}) is True

    @pytest.mark.unit
    @pytest.mark.parametrize("name", [".hidden", "..hidden", "a..b"])
    def test_dot_prefixed_names_not_falsely_excluded(self, name):
        assert is_path_excluded(name, {"Private", "Public/secret.txt"}) is False


class TestIsPathExcluded:
    @pytest.mark.unit
    def test_empty_set_excludes_nothing(self):
        assert is_path_excluded("/anything", set()) is False

    @pytest.mark.unit
    def test_direct_match(self):
        assert is_path_excluded("/Secret.txt", {"Secret.txt"}) is True

    @pytest.mark.unit
    def test_path_argument_is_normalised(self):
        # The path argument is normalised before comparison; the excluded
        # set is expected to already contain normalised entries (it always
        # is, in practice, because get_excluded_file_paths builds it).
        assert is_path_excluded("/Secret.txt/", {"Secret.txt"}) is True

    @pytest.mark.unit
    def test_descendant_of_excluded_directory(self):
        assert is_path_excluded("/Private/notes.md", {"Private"}) is True
        assert is_path_excluded("/Private/sub/file.txt", {"Private"}) is True

    @pytest.mark.unit
    def test_unrelated_path_not_excluded(self):
        assert is_path_excluded("/Public/notes.md", {"Private"}) is False

    @pytest.mark.unit
    def test_shared_prefix_is_not_a_match(self):
        # 'foobar' must NOT be excluded just because 'foo' is.
        # This is the bug a naive `startswith(exc)` would have.
        assert is_path_excluded("/foobar/x", {"foo"}) is False
        assert is_path_excluded("/foobar", {"foo"}) is False

    @pytest.mark.unit
    def test_excluded_path_itself(self):
        # The excluded entry itself is excluded (not just its descendants).
        assert is_path_excluded("/Private", {"Private"}) is True


class TestGetExcludedTagNames:
    @pytest.mark.unit
    @patch.dict(os.environ, {"EXCLUDED_TAGS": ""}, clear=False)
    def test_empty_returns_empty_list(self):
        _reload_config()
        assert get_excluded_tag_names() == []

    @pytest.mark.unit
    @patch.dict(os.environ, {"EXCLUDED_TAGS": "secret"}, clear=False)
    def test_single_tag(self):
        _reload_config()
        assert get_excluded_tag_names() == ["secret"]

    @pytest.mark.unit
    @patch.dict(os.environ, {"EXCLUDED_TAGS": "  a , b , c "}, clear=False)
    def test_strips_whitespace_around_each_tag(self):
        _reload_config()
        assert get_excluded_tag_names() == ["a", "b", "c"]

    @pytest.mark.unit
    @patch.dict(os.environ, {"EXCLUDED_TAGS": "a,,b,"}, clear=False)
    def test_skips_empty_entries(self):
        _reload_config()
        assert get_excluded_tag_names() == ["a", "b"]


class TestGetExcludedFilePaths:
    @pytest.mark.unit
    async def test_returns_empty_set_when_feature_disabled(self, mocker):
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=[],
        )
        webdav = AsyncMock()
        result = await get_excluded_file_paths(webdav)
        assert result == set()
        webdav.get_tag_by_name.assert_not_called()

    @pytest.mark.unit
    async def test_skips_unknown_tag(self, mocker, caplog):
        """A tag that cannot be found adds no paths, and logs a warning that
        its files are not hidden, naming both causes: the tag does not
        exist, or it is invisible to the non-admin account."""
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=["no-such-tag"],
        )
        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(return_value=None)

        caplog.set_level(
            logging.WARNING, logger="nextcloud_mcp_server.server.tag_exclusion"
        )
        result = await get_excluded_file_paths(webdav)

        assert result == set()
        webdav.get_tag_by_name.assert_awaited_once_with("no-such-tag")
        webdav.get_files_by_tag.assert_not_called()

        records = [
            r
            for r in caplog.records
            if r.name == "nextcloud_mcp_server.server.tag_exclusion"
            and r.levelno == logging.WARNING
        ]
        assert len(records) == 1
        message = records[0].getMessage()
        assert "'no-such-tag'" in message
        assert "not hidden" in message
        assert "does not exist" in message
        assert "typo" in message
        assert "invisible" in message

    @pytest.mark.unit
    async def test_skips_tag_with_missing_id(self, mocker, caplog):
        """If get_tag_by_name returns a dict with id=None (malformed
        PROPFIND response — <oc:systemtag> entry without <oc:id/>), skip
        the tag rather than dispatching <oc:systemtag>None</oc:systemtag>
        to get_files_by_tag (PR #764 review round 4), and warn that its
        files are not hidden."""
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=["malformed"],
        )
        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(
            return_value={
                "id": None,
                "name": "malformed",
                "userVisible": True,
                "userAssignable": True,
            }
        )

        caplog.set_level(
            logging.WARNING, logger="nextcloud_mcp_server.server.tag_exclusion"
        )
        result = await get_excluded_file_paths(webdav)

        assert result == set()
        webdav.get_tag_by_name.assert_awaited_once_with("malformed")
        webdav.get_files_by_tag.assert_not_called()

        records = [
            r
            for r in caplog.records
            if r.name == "nextcloud_mcp_server.server.tag_exclusion"
            and r.levelno == logging.WARNING
        ]
        assert len(records) == 1
        message = records[0].getMessage()
        assert "'malformed'" in message
        assert "not hidden" in message

    @pytest.mark.unit
    async def test_unresolved_tag_does_not_block_valid_tag(self, mocker, caplog):
        """One tag that cannot be found and one valid tag: the valid tag's
        paths are still returned, and only the missing tag is warned about."""
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=["no-such-tag", "secret"],
        )
        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(
            side_effect=lambda name: (
                None if name == "no-such-tag" else {"id": 11, "name": name}
            )
        )
        webdav.get_files_by_tag = AsyncMock(
            return_value=[{"path": "/Private/plan.txt", "is_directory": False}]
        )

        caplog.set_level(
            logging.WARNING, logger="nextcloud_mcp_server.server.tag_exclusion"
        )
        result = await get_excluded_file_paths(webdav)

        assert result == {"Private/plan.txt"}
        webdav.get_files_by_tag.assert_awaited_once_with(11)
        assert "'no-such-tag'" in caplog.text
        assert "'secret'" not in caplog.text

    @pytest.mark.unit
    async def test_fail_open_when_tag_lookup_raises(self, mocker, caplog):
        """If get_tag_by_name raises (e.g. 5xx from systemtags endpoint),
        the offending tag is skipped with a warning rather than the error
        propagating and disabling all WebDAV tools (PR review #764)."""
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=["broken", "ok"],
        )
        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(
            side_effect=[
                RuntimeError("upstream 503"),
                {"id": 7, "name": "ok"},
            ]
        )
        webdav.get_files_by_tag = AsyncMock(
            return_value=[{"path": "/ok.txt", "is_directory": False}]
        )

        caplog.set_level(
            logging.WARNING, logger="nextcloud_mcp_server.server.tag_exclusion"
        )
        result = await get_excluded_file_paths(webdav)

        assert result == {"ok.txt"}
        assert "Tag exclusion lookup failed" in caplog.text
        assert "broken" in caplog.text

    @pytest.mark.unit
    async def test_fail_open_when_file_enumeration_raises(self, mocker, caplog):
        """If get_files_by_tag raises (e.g. REPORT timeout), the
        offending tag is skipped with a warning. Other tags are still
        resolved (PR review #764)."""
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=["broken", "ok"],
        )
        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(
            side_effect=[
                {"id": 1, "name": "broken"},
                {"id": 2, "name": "ok"},
            ]
        )
        webdav.get_files_by_tag = AsyncMock(
            side_effect=[
                RuntimeError("REPORT timeout"),
                [{"path": "/ok.txt", "is_directory": False}],
            ]
        )

        caplog.set_level(
            logging.WARNING, logger="nextcloud_mcp_server.server.tag_exclusion"
        )
        result = await get_excluded_file_paths(webdav)

        assert result == {"ok.txt"}
        assert "Tag exclusion file enumeration failed" in caplog.text
        assert "broken" in caplog.text

    @pytest.mark.unit
    async def test_collects_paths_from_multiple_tags(self, mocker):
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=["secret", "no-ai"],
        )
        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(
            side_effect=[
                {"id": 1, "name": "secret"},
                {"id": 2, "name": "no-ai"},
            ]
        )
        webdav.get_files_by_tag = AsyncMock(
            side_effect=[
                [
                    {"path": "/Secret.txt", "is_directory": False},
                    {"path": "/Private/", "is_directory": True},
                ],
                [
                    # Same dir under a second tag — set dedupes it.
                    {"path": "/Private", "is_directory": True},
                    {"path": "/Other/notes.md", "is_directory": False},
                ],
            ]
        )

        result = await get_excluded_file_paths(webdav)

        assert result == {"Secret.txt", "Private", "Other/notes.md"}
        assert webdav.get_files_by_tag.await_count == 2

    @pytest.mark.unit
    async def test_resolves_tags_concurrently(self, mocker):
        """Per-tag resolution must run under a task group so the 2N
        network calls overlap (PR review #764). The barrier event below
        only completes if all three tags' ``get_tag_by_name`` invocations
        are in flight simultaneously — sequential resolution would block
        the first task forever and trip ``fail_after``.
        """
        tags = ["a", "b", "c"]
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=tags,
        )

        all_started = anyio.Event()
        started_count = 0

        async def fake_get_tag(tag_name: str):
            nonlocal started_count
            started_count += 1
            if started_count == len(tags):
                all_started.set()
            with anyio.fail_after(2.0):
                await all_started.wait()
            return {"id": ord(tag_name), "name": tag_name}

        async def fake_get_files(tag_id: int):
            return [{"path": f"/tag-{tag_id}.txt", "is_directory": False}]

        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(side_effect=fake_get_tag)
        webdav.get_files_by_tag = AsyncMock(side_effect=fake_get_files)

        with anyio.fail_after(5.0):
            result = await get_excluded_file_paths(webdav)

        assert result == {f"tag-{ord(t)}.txt" for t in tags}

    @pytest.mark.unit
    async def test_fail_open_under_task_group(self, mocker, caplog):
        """One tag failing must not abort sibling tasks in the task group
        (PR review #764). Uses callable side_effects keyed by tag name so
        the assertion is independent of the order in which the task group
        schedules the per-tag coroutines.
        """
        mocker.patch(
            "nextcloud_mcp_server.server.tag_exclusion.get_excluded_tag_names",
            return_value=["good-1", "broken", "good-2"],
        )

        async def fake_get_tag(tag_name: str):
            if tag_name == "broken":
                raise RuntimeError("upstream 503")
            return {"id": hash(tag_name) & 0xFFFF, "name": tag_name}

        async def fake_get_files(tag_id: int):
            # Map tag_id back to a deterministic path.
            return [{"path": f"/tagged-by-{tag_id}.txt", "is_directory": False}]

        webdav = AsyncMock()
        webdav.get_tag_by_name = AsyncMock(side_effect=fake_get_tag)
        webdav.get_files_by_tag = AsyncMock(side_effect=fake_get_files)

        caplog.set_level(
            logging.WARNING, logger="nextcloud_mcp_server.server.tag_exclusion"
        )
        result = await get_excluded_file_paths(webdav)

        # Both healthy tags must contribute one path each; the broken
        # tag is silently skipped.
        good_1_id = hash("good-1") & 0xFFFF
        good_2_id = hash("good-2") & 0xFFFF
        assert result == {
            f"tagged-by-{good_1_id}.txt",
            f"tagged-by-{good_2_id}.txt",
        }
        assert "Tag exclusion lookup failed" in caplog.text
        assert "broken" in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize("allowed", [None, {"AI"}])
@pytest.mark.parametrize(
    ("path", "refused"),
    [
        ("AI/Proj", True),
        ("./AI//Proj/", True),
        ("AI", True),
        ("/", True),
        ("", True),
        ("AI/Proj/Private", False),  # the excluded folder itself: check() refuses it
        ("AI/Proj/Private/x.txt", False),
        ("AI/Proj/notes.txt", False),
        ("AI/Projects", False),
    ],
)
def test_check_contents_refuses_only_folders_above_an_excluded_entry(
    allowed, path, refused
):
    """With or without ALLOWED_TAGS, only a path strictly above an excluded
    entry is refused, in any spelling."""
    policy = FileAccessPolicy(excluded={"AI/Proj/Private"}, allowed=allowed)
    if refused:
        with pytest.raises(ToolError, match="contains a path tagged"):
            policy.check_contents(path)
    else:
        policy.check_contents(path)


# ── Collectives tags in the path policy (GHSA-595j-6r48-4344) ───────────


class TestCollectivesTagsInPathPolicy:
    """``file_access_policy`` adds the paths of Collectives-tagged pages.

    A page is also a file under ``.Collectives/<collective>/``, so a page whose
    Collectives tag has an excluded name must be refused by the path checks
    the WebDAV tools use, not only by the Collectives tools.
    """

    pytestmark = pytest.mark.unit

    async def test_excluded_collectives_tag_denies_the_page_file(self, mocker):
        set_tag_settings(mocker, excluded="no-ai")
        install_collectives(mocker, [onboarding([NO_AI_TAG]), holiday_plan([])])

        policy = await get_file_access_policy(no_system_tags())

        assert not policy.permits(ONBOARDING)
        assert not policy.is_navigable(ONBOARDING)
        with pytest.raises(ToolError, match="excluded tag"):
            policy.check(ONBOARDING)
        assert policy.permits(HOLIDAY_PLAN)
        assert policy.is_navigable(HOLIDAY_PLAN)
        policy.check(HOLIDAY_PLAN)

    async def test_page_with_subpages_hides_its_folder(self, mocker):
        set_tag_settings(mocker, excluded="no-ai")
        install_collectives(mocker, [projects([NO_AI_TAG]), holiday_plan([])])

        policy = await get_file_access_policy(no_system_tags())

        assert PROJECTS_DIR in policy.excluded
        assert not policy.permits(PROJECTS_README)
        assert not policy.permits(ROADMAP)
        assert policy.permits(HOLIDAY_PLAN)
        with pytest.raises(ToolError, match="contains a path tagged"):
            policy.check_contents(COLLECTIVE_PATH)

    async def test_landing_page_covers_only_its_file(self, mocker):
        set_tag_settings(mocker, excluded="no-ai")
        landing = page(1, "Team Handbook", [NO_AI_TAG], file_name="Readme.md")
        install_collectives(mocker, [landing, holiday_plan([])])

        policy = await get_file_access_policy(no_system_tags())

        assert not policy.permits(f"{COLLECTIVE_PATH}/Readme.md")
        assert policy.permits(HOLIDAY_PLAN)

    async def test_allowed_collectives_tag_admits_and_exclusion_wins(self, mocker):
        set_tag_settings(mocker, excluded="no-ai", allowed="ai-ok")
        install_collectives(
            mocker,
            [onboarding([AI_OK_TAG]), holiday_plan([AI_OK_TAG, NO_AI_TAG])],
        )

        policy = await get_file_access_policy(no_system_tags())

        assert not policy.deny_all
        assert policy.permits(ONBOARDING)
        assert policy.is_navigable(COLLECTIVE_PATH)
        assert not policy.permits(HOLIDAY_PLAN)
        assert not policy.permits(f"{COLLECTIVE_PATH}/Untagged.md")

    async def test_allowed_page_with_subpages_admits_its_folder(self, mocker):
        set_tag_settings(mocker, allowed="ai-ok")
        install_collectives(mocker, [projects([AI_OK_TAG])])

        policy = await get_file_access_policy(no_system_tags())

        assert policy.permits(ROADMAP)

    async def test_no_setting_makes_no_collectives_request(self, mocker):
        set_tag_settings(mocker)
        fake = install_collectives(mocker, [onboarding([NO_AI_TAG])])
        build = mocker.patch(f"{TE}._collectives_client", return_value=fake)
        webdav = no_system_tags()

        policy = await file_access_policy(webdav, set())

        assert not policy.active
        build.assert_not_called()
        assert fake.mock_calls == []
        assert webdav.mock_calls == []

    async def test_page_builder_skips_the_enumeration(self, mocker):
        set_tag_settings(mocker, excluded="no-ai")
        fake = install_collectives(mocker, [onboarding([NO_AI_TAG])])

        policy = await configured_page_access_policy(no_system_tags())

        assert policy is not None and policy.permits(ONBOARDING)
        assert fake.mock_calls == []

    async def test_tag_list_fetched_only_for_tagged_pages(self, mocker):
        set_tag_settings(mocker, excluded="no-ai")
        fake = install_collectives(mocker, [holiday_plan([]), projects([])])

        await get_file_access_policy(no_system_tags())

        fake.get_pages.assert_awaited_once_with(COLLECTIVE_ID)
        fake.get_tags.assert_not_called()

    async def test_tag_list_fetched_once_per_collective(self, mocker):
        set_tag_settings(mocker, excluded="no-ai")
        fake = install_collectives(
            mocker, [onboarding([NO_AI_TAG]), holiday_plan([AI_OK_TAG])]
        )

        policy = await get_file_access_policy(no_system_tags())

        fake.get_tags.assert_awaited_once_with(COLLECTIVE_ID)
        assert not policy.permits(ONBOARDING)
        assert policy.permits(HOLIDAY_PLAN)

    @pytest.mark.parametrize("failing", ["get_collectives", "get_pages", "get_tags"])
    async def test_exclusion_only_lookup_failure_fails_open(
        self, mocker, caplog, failing
    ):
        set_tag_settings(mocker, excluded="no-ai")
        fake = install_collectives(mocker, [onboarding([NO_AI_TAG])])
        getattr(fake, failing).side_effect = RuntimeError("boom")

        with caplog.at_level(logging.WARNING, logger=TE):
            policy = await get_file_access_policy(no_system_tags())

        assert policy.permits(ONBOARDING)
        assert not policy.deny_all
        assert "will be visible" in caplog.text

    @pytest.mark.parametrize("failing", ["get_collectives", "get_pages", "get_tags"])
    async def test_allowlist_lookup_failure_denies_all(self, mocker, caplog, failing):
        set_tag_settings(mocker, allowed="ai-ok")
        fake = install_collectives(mocker, [onboarding([AI_OK_TAG])])
        getattr(fake, failing).side_effect = RuntimeError("boom")

        with caplog.at_level(logging.WARNING, logger=TE):
            policy = await get_file_access_policy(no_system_tags())

        assert policy.deny_all
        assert not policy.permits(ONBOARDING)
        assert "denying all file access" in caplog.text

    @pytest.mark.parametrize(
        ("excluded", "allowed"), [("no-ai", ""), ("no-ai", "ai-ok")]
    )
    async def test_missing_collectives_app_changes_nothing(
        self, mocker, caplog, excluded, allowed
    ):
        set_tag_settings(mocker, excluded=excluded, allowed=allowed)
        fake = install_collectives(mocker, [])
        fake.get_collectives.side_effect = not_found()
        webdav = no_system_tags()

        with caplog.at_level(logging.WARNING, logger=TE):
            policy = await get_file_access_policy(webdav)

        assert not policy.deny_all
        assert policy.excluded == set()
        assert policy.allowed == (set() if allowed else None)
        assert "collectives" not in caplog.text.lower()


async def test_resolve_tool_file_info_uses_a_given_policy_without_rebuilding():
    """A tool checking several paths builds the policy once and passes it."""
    from nextcloud_mcp_server.server.tag_exclusion import (  # noqa: PLC0415
        resolve_tool_file_info,
    )

    webdav = AsyncMock()
    webdav.get_file_info.return_value = {"id": 7, "is_directory": False}
    policy = FileAccessPolicy(excluded={"Private"})

    with patch(
        "nextcloud_mcp_server.server.tag_exclusion.get_file_access_policy"
    ) as build:
        info = await resolve_tool_file_info(
            webdav, "/Docs/a.pdf", "folder", policy=policy
        )
        with pytest.raises(ToolError):
            await resolve_tool_file_info(
                webdav, "/Private/b.pdf", "folder", policy=policy
            )

    build.assert_not_called()
    assert info["id"] == 7
