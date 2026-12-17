"""app_tool / register_view / build_apps (ADR-043 §2, §4)."""

from types import SimpleNamespace
from typing import Annotated

import pytest
from mcp.server.elicitation import (
    AcceptedElicitation,
    DeclinedElicitation,
    ElicitationResult,
)
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.resolve import Resolve
from mcp.types import ToolAnnotations
from pydantic import BaseModel

from nextcloud_mcp_server import apps as registry
from nextcloud_mcp_server.apps import (
    EFFECT_META_KEY,
    SCOPES_META_KEY,
    VERSION_META_KEY,
    app_tool,
    build_apps,
    inline_shared,
    register_view,
)
from nextcloud_mcp_server.auth.scope_authorization import InsufficientScopeError

pytestmark = pytest.mark.unit

URI = "ui://test/view.html"
SETTINGS = SimpleNamespace()


@pytest.fixture(autouse=True)
def fresh_registry(monkeypatch):
    monkeypatch.setattr(registry, "_VIEWS", {})
    # These tests are about effect, not scopes: run require_scopes in BasicAuth
    # mode whatever the environment's deployment mode is.
    monkeypatch.setattr(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        lambda: SimpleNamespace(enable_login_flow=False),
    )
    register_view(URI, lambda: "<p>v1</p>", title="Test view")


class Confirm(BaseModel):
    confirm: bool


async def _ask(ctx: Context) -> Confirm:
    return Confirm(confirm=True)


def _in_place_tool():
    @app_tool(URI, "files.write", effect="in_place", title="Edit")
    async def edit(
        ctx: Context,
        item: int,
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(_ask)],
    ) -> str:
        return f"edited {item}"

    return edit


def _ctx(elicitation: bool):
    caps = SimpleNamespace(elicitation=object() if elicitation else None)
    return SimpleNamespace(client_capabilities=caps)


def test_effect_is_required():
    with pytest.raises(TypeError):
        app_tool(URI, "files.read")  # ty: ignore[missing-argument]


def test_tools_bind_only_to_a_registered_view():
    with pytest.raises(ValueError, match="register_view"):
        app_tool("ui://test/other.html", effect="read")


def test_effect_sets_the_read_only_hint_and_is_published():
    @app_tool(URI, "files.read", effect="read")
    async def look(ctx: Context) -> str:
        return ""

    @app_tool(URI, "files.write", effect="copy")
    async def copy(ctx: Context) -> str:
        return ""

    tools = {b.fn.__name__: b for b in build_apps(SETTINGS).tools()}  # ty: ignore[invalid-argument-type]
    assert tools["look"].kwargs["annotations"].read_only_hint is True
    assert tools["copy"].kwargs["annotations"].read_only_hint is False
    assert tools["look"].meta[EFFECT_META_KEY] == "read"
    assert tools["copy"].meta[EFFECT_META_KEY] == "copy"


def test_a_record_tool_is_a_write_the_host_need_not_confirm():
    @app_tool(URI, "files.write", effect="record", title="Rename")
    async def rename_basket(ctx: Context) -> str:
        return "ok"

    (binding,) = build_apps(SETTINGS).tools()  # ty: ignore[invalid-argument-type]
    assert binding.kwargs["annotations"].read_only_hint is False
    assert binding.kwargs["annotations"].destructive_hint is not True
    assert binding.meta[EFFECT_META_KEY] == "record"


def test_shared_styles_and_scripts_are_inlined():
    html = inline_shared(
        '<link rel="stylesheet" href="../_shared/ui.css">'
        '<script src="../_shared/ui.js"></script>'
    )
    assert "../_shared/" not in html
    assert html.startswith("<style>") and "--accent" in html
    assert "const mcpUi" in html


def test_an_in_place_tool_is_marked_destructive():
    edit = _in_place_tool()
    (binding,) = build_apps(SETTINGS).tools()  # ty: ignore[invalid-argument-type]
    assert binding.fn is edit
    assert binding.kwargs["annotations"].destructive_hint is True
    assert binding.kwargs["annotations"].read_only_hint is False


@pytest.mark.parametrize(
    ("effect", "annotations"),
    [
        ("read", ToolAnnotations(read_only_hint=False)),
        ("copy", ToolAnnotations(read_only_hint=True)),
        ("in_place", ToolAnnotations(destructive_hint=False)),
    ],
)
def test_an_explicit_hint_that_contradicts_effect_raises(effect, annotations):
    with pytest.raises(ValueError, match="contradicts"):
        app_tool(URI, effect=effect, annotations=annotations)


def test_scopes_union_and_version_do_not_depend_on_declaration_order():
    apps_before = build_apps(SETTINGS)  # ty: ignore[invalid-argument-type]
    assert apps_before.resources()[0].resource.meta[SCOPES_META_KEY] == []

    @app_tool(URI, "files.write", effect="copy")
    async def late(ctx: Context) -> str:
        return ""

    apps = build_apps(SETTINGS)  # ty: ignore[invalid-argument-type]
    (res,) = apps.resources()
    (tool,) = apps.tools()
    assert res.resource.meta[SCOPES_META_KEY] == ["files.write"]
    assert tool.meta[VERSION_META_KEY] == res.resource.meta[VERSION_META_KEY]


def test_version_follows_the_served_html():
    v1 = build_apps(SETTINGS).resources()[0].resource.meta[VERSION_META_KEY]  # ty: ignore[invalid-argument-type]
    registry._VIEWS[URI].html = lambda: "<p>v2</p>"
    v2 = build_apps(SETTINGS).resources()[0].resource.meta[VERSION_META_KEY]  # ty: ignore[invalid-argument-type]
    assert v1 != v2


def test_a_disabled_view_and_its_tools_are_left_out(monkeypatch):
    monkeypatch.setattr(registry, "_VIEWS", {})
    register_view(URI, lambda: "", title="Off", enabled=lambda s: False)

    @app_tool(URI, effect="read")
    async def look(ctx: Context) -> str:
        return ""

    apps = build_apps(SETTINGS)  # ty: ignore[invalid-argument-type]
    assert not apps.resources() and not apps.tools()


def test_an_in_place_tool_needs_a_confirmation_parameter():
    with pytest.raises(TypeError, match="ElicitationResult"):

        @app_tool(URI, "files.write", effect="in_place")
        async def edit(ctx: Context, item: int) -> str:
            return ""


async def test_an_in_place_tool_is_refused_without_elicitation():
    edit = _in_place_tool()
    accepted = AcceptedElicitation(data=Confirm(confirm=True))
    res = await edit(ctx=_ctx(elicitation=False), item=1, confirmation=accepted)
    assert res.is_error and "elicitation" in res.content[0].text


async def test_an_in_place_tool_is_refused_on_a_plain_confirmation_value():
    """Only an AcceptedElicitation counts; a bare value passed straight in does not."""
    edit = _in_place_tool()
    res = await edit(
        ctx=_ctx(elicitation=True), item=1, confirmation=Confirm(confirm=True)
    )
    assert res.is_error and "Not changed" in res.content[0].text


async def test_an_in_place_tool_is_refused_when_the_user_declines():
    edit = _in_place_tool()
    res = await edit(
        ctx=_ctx(elicitation=True), item=1, confirmation=DeclinedElicitation()
    )
    assert res.is_error and "decline" in res.content[0].text


async def test_an_in_place_tool_runs_after_an_accepted_elicitation():
    edit = _in_place_tool()
    accepted = AcceptedElicitation(data=Confirm(confirm=True))
    assert await edit(ctx=_ctx(elicitation=True), item=1, confirmation=accepted) == (
        "edited 1"
    )


def test_an_in_place_tool_must_be_async():
    with pytest.raises(TypeError, match="must be async"):

        @app_tool(URI, "files.write", effect="in_place")
        def edit(
            ctx: Context,
            confirmation: Annotated[ElicitationResult[Confirm], Resolve(_ask)],
        ) -> str:
            return ""


def test_app_tool_rejects_a_caller_supplied_meta():
    with pytest.raises(ValueError, match="owns the tool's _meta"):
        app_tool(URI, effect="read", meta={"x": 1})


async def test_an_in_place_tool_checks_scopes_before_elicitation(monkeypatch):
    """A caller without the scope gets the scope error, not the elicitation refusal."""
    edit = _in_place_tool()
    monkeypatch.setattr(
        "nextcloud_mcp_server.auth.scope_authorization.get_settings",
        lambda: SimpleNamespace(enable_login_flow=True),
    )
    with pytest.raises(InsufficientScopeError):
        await edit(
            ctx=_ctx(elicitation=False),
            item=1,
            confirmation=AcceptedElicitation(data=Confirm(confirm=True)),
        )
