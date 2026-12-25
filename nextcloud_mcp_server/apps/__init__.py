"""MCP App views and the tools bound to them (ADR-043 §2, §4).

``register_view`` declares a ``ui://`` view and ``app_tool`` binds a tool to it,
or, with ``opens_view=False``, marks a tool the view may call without opening it.
Both only record; ``build_apps`` assembles the ``Apps`` extension at server
start, once every view module has been imported. Only then are the scopes
union and the content version complete, so neither depends on declaration
order.
"""

import hashlib
import importlib
import inspect
import logging
import pkgutil
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, Literal, TypeVar, get_args

from mcp.server.apps import APP_MIME_TYPE, Apps, ResourceCsp, TextResource
from mcp.server.elicitation import AcceptedElicitation
from mcp.server.extension import ToolBinding
from mcp.server.mcpserver.resolve import find_resolved_parameters
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, model_validator

from nextcloud_mcp_server.apps.approvals import require_approval
from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.auth.scope_authorization import (
    InsufficientScopeError,
    check_scopes,
)
from nextcloud_mcp_server.config import Settings

logger = logging.getLogger(__name__)

# Namespaced _meta keys a host may read and must be able to ignore (ADR-043 §4).
SCOPES_META_KEY = "nextcloud-mcp/scopes"
VERSION_META_KEY = "nextcloud-mcp/version"
EFFECT_META_KEY = "nextcloud-mcp/effect"
LAUNCH_META_KEY = "nextcloud-mcp/launch"
# true on a person=True tool: a host must have a person confirm it (ADR-047).
PERSON_META_KEY = "nextcloud-mcp/person"
# The views that may call a tool without the tool opening them (ADR-043 §4).
VIEWS_META_KEY = "nextcloud-mcp/views"

# The marker's bounds, as a host checks them: 1..16 distinct ui:// URIs of at
# most 512 bytes, without whitespace, control characters, '"', '<' or '>'.
_MAX_MARKED_VIEWS = 16
_MAX_VIEW_URI_BYTES = 512
_VIEW_URI = re.compile(r'ui://[^\s\x00-\x1f\x7f-\x9f"<>]+')

# read: changes nothing. copy: creates new data and never modifies or deletes
# existing data (the author's promise; pin both collision paths in tests).
# record: changes only records this server keeps for the user (a basket's rows),
# never Nextcloud data, so a host may run it without asking (ADR-046 §4).
# in_place: changes or deletes existing data; refused without elicitation.
Effect = Literal["read", "copy", "record", "in_place"]

_F = TypeVar("_F", bound=Callable[..., Any])


class AppliesTo(BaseModel):
    """Narrows an action placement: ``mime_types`` for ``file_action``,
    ``doc_types`` for ``record_action``. Absent means every item."""

    model_config = ConfigDict(extra="forbid")

    mime_types: list[str] | None = None
    doc_types: list[str] | None = None


class Launch(BaseModel):
    """Where a host may offer a view's launch tool (ADR-044 §3).

    ``label`` is plain text, ``icon`` a Material Design Icons name, never a URL:
    a host renders both as data, so a plugin can't inject into its chrome.
    """

    model_config = ConfigDict(extra="forbid")

    placement: Literal["navigation", "file_action", "record_action"]
    label: str = Field(min_length=1, max_length=40, pattern=r"^[^\x00-\x1f<>]+$")
    icon: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)
    applies_to: AppliesTo | None = None

    @model_validator(mode="after")
    def _filter_fits_placement(self) -> "Launch":
        allowed = {"file_action": "mime_types", "record_action": "doc_types"}
        given = self.applies_to.model_fields_set if self.applies_to else set()
        if wrong := given - {allowed.get(self.placement)}:
            raise ValueError(
                f"applies_to.{sorted(wrong)} does not fit {self.placement}"
            )
        return self


# The id arguments an action launch tool may require; a host passes only these.
_LAUNCH_ARGS: dict[str, tuple[frozenset[str], ...]] = {
    "navigation": (frozenset(),),
    "file_action": (frozenset({"file_id"}),),
    "record_action": (frozenset({"doc_type", "doc_id"}),),
}


def _check_launch_args(fn: Callable[..., Any], launch: Launch) -> None:
    """A launch tool requires at most what a host passes for its placement."""
    skip = {find_context_parameter(fn), *find_resolved_parameters(fn)}
    required = {
        name
        for name, p in inspect.signature(fn).parameters.items()
        if p.default is inspect.Parameter.empty and name not in skip
    }
    if not any(required <= ok for ok in _LAUNCH_ARGS[launch.placement]):
        raise ValueError(
            f"launch tool {getattr(fn, '__name__', fn)!r} requires {sorted(required)}; "
            f"a {launch.placement} tool may require only "
            f"{sorted(_LAUNCH_ARGS[launch.placement][0])}"
        )


@dataclass
class _Tool:
    fn: Callable[..., Any]
    scopes: list[str]
    effect: Effect
    kwargs: dict[str, Any]
    launch: Launch | None = None
    views: tuple[str, ...] = ()
    """The views a view-callable tool is marked for; empty for a bound tool."""
    person: bool = False

    @property
    def name(self) -> str:
        return self.kwargs.get("name") or getattr(self.fn, "__name__", "")


@dataclass
class _View:
    uri: str
    html: Callable[[], str]
    title: str
    csp: ResourceCsp | None
    enabled: Callable[[Settings], bool]
    tools: list[_Tool] = field(default_factory=list)


_VIEWS: dict[str, _View] = {}


def register_view(
    uri: str,
    html: Callable[[], str],
    *,
    title: str,
    csp: ResourceCsp | None = None,
    enabled: Callable[[Settings], bool] = lambda _settings: True,
) -> str:
    """Declare a view. ``html`` builds the page as served (inlining included);
    ``enabled`` gates the view and its tools per deployment. Returns ``uri``."""
    if uri in _VIEWS:
        raise ValueError(f"view {uri!r} is already registered")
    _VIEWS[uri] = _View(uri, html, title, csp, enabled)
    return uri


def _check_marked(
    views: tuple[str, ...],
    launch: Launch | dict[str, Any] | None,
    approval: bool,
    visibility: Any,
) -> None:
    """The rules for a tool that doesn't open its view (``opens_view=False``)."""
    if launch is not None:
        raise ValueError("a launch tool opens its view: drop opens_view=False")
    if approval:
        raise ValueError(
            "approval=True needs a bound app-only tool, not opens_view=False"
        )
    if visibility is not None and set(visibility) != {"model", "app"}:
        raise ValueError(
            "opens_view=False is for a tool both the model and the view call: "
            'leave visibility out or give ["model", "app"]'
        )
    if not 1 <= len(views) <= _MAX_MARKED_VIEWS or len(set(views)) != len(views):
        raise ValueError(
            f"opens_view=False needs 1 to {_MAX_MARKED_VIEWS} distinct views"
        )
    for uri in views:
        if (
            not _VIEW_URI.fullmatch(uri)
            or len(uri.encode("utf-8")) > _MAX_VIEW_URI_BYTES
        ):
            raise ValueError(f"{uri!r} is not a view URI a host accepts")


def app_tool(
    view: str | tuple[str, ...],
    *scopes: str,
    effect: Effect,
    any_scope: bool = False,
    launch: Launch | dict[str, Any] | None = None,
    approval: bool = False,
    person: bool = False,
    opens_view: bool = True,
    **tool_kwargs: Any,
) -> Callable[[_F], _F]:
    """Bind a tool to ``view``, enforcing and publishing ``scopes`` and ``effect``.

    ``any_scope=True`` publishes ``scopes`` as the set a call may need, without
    requiring all of them: the tool checks the one each call needs itself, and
    as a floor a caller holding none of them is refused before it runs. A
    host mints each call's token from the published set (Astrolabe lists no
    viewer tool that publishes none), so it must never be empty.

    ``effect`` sets ``annotations.read_only_hint`` (true only for ``"read"``) and,
    for ``"in_place"``, ``destructive_hint`` (ADR-017), so the hints hosts use to
    classify writes can't drift from the declaration. An explicit hint that
    contradicts ``effect`` raises.

    ``launch`` marks the view's launch tool and where a host may offer it,
    published as ``nextcloud-mcp/launch`` (ADR-044 §3). It is validated here,
    at import, including that the tool requires no argument a host can't pass.

    ``approval=True`` (ADR-046) lets an ``in_place`` tool run in a host
    that cannot elicit. The tool takes an ``approval`` argument: a single-use
    token from ``approvals.mint``, which the view got along with the exact
    changes it shows. The tool receives what the token approved in its place,
    and must refuse when that no longer matches.

    ``person=True`` (ADR-047, only with ``approval=True``) is for a change a
    person must decide, such as an inbox submit: the token alone proves the
    page was shown, not that anybody looked. The tool then also runs only when
    its token was minted with a ``summary`` and Astrolabe hands over the
    confirmation its host page recorded when the person accepted the dialog
    showing that summary. It is published as ``nextcloud-mcp/person: true``.
    Such a tool works only from the Astrolabe host page: any other client,
    whatever it declares, is refused.

    ``opens_view=False`` publishes the tool without ``_meta.ui.resourceUri``,
    so a host doesn't open a view when the model calls it, and with
    ``nextcloud-mcp/views`` naming the views that may call it. ``view`` may
    then be a tuple of view URIs; the tool's scopes join each view's union.
    It is for a model-visible tool a view also calls, so it takes no
    ``launch`` or ``approval``, and ``visibility`` must keep both ``"model"``
    and ``"app"``. Everything else (scopes, effect, elicitation) is as for a
    bound tool.
    """
    if person and not approval:
        raise ValueError("person=True needs approval=True")
    views = (view,) if isinstance(view, str) else tuple(view)
    if opens_view:
        if len(views) != 1:
            raise ValueError("a bound tool opens one view; pass opens_view=False")
    else:
        _check_marked(views, launch, approval, tool_kwargs.pop("visibility", None))
    for uri in views:
        if uri not in _VIEWS:
            raise ValueError(f"register_view({uri!r}) before binding tools to it")
    if any_scope and not scopes:
        raise ValueError("any_scope needs the scopes a call may need")
    if effect not in get_args(Effect):
        raise ValueError(f"unknown effect {effect!r}")
    if approval and (effect != "in_place" or tool_kwargs.get("visibility") != ["app"]):
        raise ValueError('approval=True is for in_place tools with visibility=["app"]')
    if "meta" in tool_kwargs:
        raise ValueError("app_tool owns the tool's _meta (scopes, effect, version)")
    annotations = tool_kwargs.pop("annotations", None) or ToolAnnotations(
        open_world_hint=True
    )
    derived = {"read_only_hint": effect == "read"}
    if effect == "in_place":
        derived["destructive_hint"] = True
    for hint, value in derived.items():
        given = getattr(annotations, hint)
        if given is not None and given != value:
            raise ValueError(f"{hint}={given} contradicts effect={effect!r}")
    tool_kwargs["annotations"] = annotations.model_copy(update=derived)
    launch = Launch.model_validate(launch) if isinstance(launch, dict) else launch

    def decorator(fn: _F) -> _F:
        if launch is not None:
            _check_launch_args(fn, launch)
        # Scopes outermost: a caller without them gets the scope error, not the
        # elicitation refusal.
        inner: Callable[..., Any] = fn
        if approval:
            inner = require_approval(fn, person=person)
        elif effect == "in_place":
            inner = _require_elicitation(fn)
        gated: Any = (
            _require_any_scope(inner, scopes)
            if any_scope
            else require_scopes(*scopes)(inner)
        )
        tool = _Tool(
            gated,
            list(scopes),
            effect,
            tool_kwargs,
            launch,
            () if opens_view else views,
            person,
        )
        # A marked tool sits in each view it names, so it joins each one's
        # scopes union; build_apps lists it once.
        for uri in views:
            _VIEWS[uri].tools.append(tool)
        return gated

    return decorator


def _require_any_scope(
    fn: Callable[..., Any], scopes: tuple[str, ...]
) -> Callable[..., Any]:
    """Refuse a caller holding none of ``scopes`` (the floor for ``any_scope``)."""
    ctx_param = find_context_parameter(fn)
    if ctx_param is None:
        raise TypeError(f"any_scope tool {fn!r} needs a Context parameter")
    signature = inspect.signature(fn)

    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        ctx = signature.bind_partial(*args, **kwargs).arguments.get(ctx_param)
        for s in scopes:
            if (await check_scopes(ctx, s))[0]:  # ty: ignore[invalid-argument-type]
                break
        else:
            raise InsufficientScopeError(
                list(scopes), f"Needs one of these scopes: {', '.join(scopes)}"
            )
        return await fn(*args, **kwargs)

    # tools/list filtering (has_required_scopes) hides the tool from a caller
    # holding none of these, as require_scopes' _required_scopes does.
    wrapper._any_scopes = list(scopes)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    return wrapper


def _refusal(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _require_elicitation(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Fail closed unless the client elicits and the user accepted (ADR-043 §4).

    The tool must take its confirmation as a ``Resolve``-d ``ElicitationResult``
    parameter. A resolver may return a plain value without asking, and the SDK
    passes that on as an ``AcceptedElicitation`` too, so the client's
    elicitation capability is checked here as well: no host's own UI is trusted
    to have confirmed an in-place write.

    Parameters are resolved before this wrapper runs. That ordering is harmless:
    a client that can elicit passes the capability check anyway, and one that
    can't was never prompted.
    """
    name = getattr(fn, "__name__", repr(fn))
    confirmations = list(find_resolved_parameters(fn))
    if not confirmations:
        raise TypeError(
            f"in_place tool {name!r} needs a Resolve-d ElicitationResult "
            "parameter for its confirmation"
        )
    ctx_param = find_context_parameter(fn)
    if ctx_param is None:
        raise TypeError(f"in_place tool {name!r} needs a Context parameter")
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(f"in_place tool {name!r} must be async")
    signature = inspect.signature(fn)

    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        # A missing argument leaves its name out of `bound`; for the context or
        # a confirmation that reads as "not asked", so the call is refused.
        bound = signature.bind_partial(*args, **kwargs).arguments
        ctx = bound.get(ctx_param)
        caps = getattr(ctx, "client_capabilities", None)
        if caps is None or caps.elicitation is None:
            logger.info("Refused %s: the client cannot elicit", name)
            return _refusal(
                "Not changed: this edits existing data, which needs a client "
                "that can ask you to confirm (elicitation)."
            )
        for p in confirmations:
            answer = bound.get(p)
            if not isinstance(answer, AcceptedElicitation):
                action = getattr(answer, "action", "no answer")
                return _refusal(f"Not changed: {action}.")
        return await fn(*args, **kwargs)

    return wrapper


_SHARED_DIR = Path(__file__).with_name("_shared")
_SHARED_TAG = re.compile(
    r'<script src="\.\./_shared/([\w.-]+\.js)"></script>'
    r'|<link rel="stylesheet" href="\.\./_shared/([\w.-]+\.css)">'
)


def inline_shared(html: str) -> str:
    """Inline each ``<script src="../_shared/X.js">`` tag (ADR-043 §8), and each
    ``<link rel="stylesheet" href="../_shared/X.css">``.

    Views stay self-contained as served, and the relative tag still loads the
    file when a view is opened on its own from the source tree. A missing file
    raises, which ``build_apps`` turns into a failed start.
    """

    def inline(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        tag = "script" if m.group(1) else "style"
        code = (_SHARED_DIR / name).read_text()
        if f"</{tag}" in code.lower():
            raise ValueError(f"_shared/{name} must not contain '</{tag}'")
        return f"<{tag}>\n{code}</{tag}>"

    return _SHARED_TAG.sub(inline, html)


def view_version(html: str) -> str:
    """Content version of a view as served, so a vendored-asset bump changes it."""
    return hashlib.sha256(html.encode("utf-8")).hexdigest()[:16]


def register_core_views() -> None:
    """Import every view package under ``apps/`` (``<view>/tools.py``), which
    registers its view and tools. Idempotent: an import runs once.

    The views need the semantic extra installed (the document viewer: pymupdf;
    the record viewer: the chunk-context fetchers), but not vector sync enabled: without the index they render without passages.
    """
    for info in pkgutil.iter_modules(__path__):
        if not info.ispkg or info.name.startswith("_"):
            continue
        try:
            importlib.import_module(f"{__name__}.{info.name}.tools")
        except ModuleNotFoundError as e:
            name = e.name or ""
            if name == "nextcloud_mcp_server" or name.startswith(
                "nextcloud_mcp_server."
            ):
                raise  # our own module missing: a bug, not a missing extra
            logger.info("%s not offered: %s is not installed", info.name, e.name)


class _Apps(Apps):
    """``Apps`` plus the view-callable tools, which ``Apps.tool`` can't
    publish: it always stamps ``_meta.ui.resourceUri``."""

    def __init__(self) -> None:
        super().__init__()
        self.view_callable: list[ToolBinding] = []

    def tools(self) -> list[ToolBinding]:
        return [*super().tools(), *self.view_callable]


def build_apps(settings: Settings) -> Apps:
    """Assemble the extension from every registered view this deployment enables.

    Each view's HTML is built here, at server start, so an exception from a
    view's ``html()`` stops the server instead of failing the first
    ``resources/read``. (The document viewer itself degrades rather than
    raising when a vendored asset is missing or off its pin.)

    A view-callable tool is listed once, marked for those of its views that
    are enabled, and left out when none is.
    """
    apps = _Apps()
    enabled = {uri for uri, view in _VIEWS.items() if view.enabled(settings)}
    marked: dict[int, _Tool] = {}
    for view in _VIEWS.values():
        if view.uri not in enabled:
            continue
        html = view.html()
        version = view_version(html)
        for t in view.tools:
            if t.views:
                marked.setdefault(id(t), t)
                continue
            meta: dict[str, Any] = {
                SCOPES_META_KEY: t.scopes,
                EFFECT_META_KEY: t.effect,
                VERSION_META_KEY: version,
            }
            if t.launch is not None:
                meta[LAUNCH_META_KEY] = t.launch.model_dump(exclude_none=True)
            if t.person:
                meta[PERSON_META_KEY] = True
            apps.tool(resource_uri=view.uri, meta=meta, **t.kwargs)(t.fn)
        ui = (
            {"csp": view.csp.model_dump(by_alias=True, exclude_none=True)}
            if view.csp
            else {}
        )
        # add_resource rather than add_html_resource: only this way can _meta
        # carry our keys next to the "ui" entry.
        apps.add_resource(
            TextResource(
                uri=view.uri,
                name=view.uri,
                title=view.title,
                mime_type=APP_MIME_TYPE,
                text=html,
                meta={
                    "ui": ui,
                    SCOPES_META_KEY: sorted({s for t in view.tools for s in t.scopes}),
                    VERSION_META_KEY: version,
                },
            )
        )
    for t in marked.values():
        apps.view_callable.append(
            ToolBinding(
                fn=t.fn,
                meta={
                    SCOPES_META_KEY: t.scopes,
                    EFFECT_META_KEY: t.effect,
                    VIEWS_META_KEY: [u for u in t.views if u in enabled],
                },
                kwargs=t.kwargs,
            )
        )
    return apps
