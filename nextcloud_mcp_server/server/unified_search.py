"""MCP tools for Nextcloud's Unified Search (GH #620, Deck card #2290).

The tools query Nextcloud's own search providers, as the calling user, through
the core OCS routes ``/ocs/v2.php/search/providers[/{id}/search]``. Nextcloud
enforces its ACLs, and the server never talks to a search engine directly. When
the fulltextsearch app is installed (with files_fulltextsearch and a backend
such as Elasticsearch), its provider ``fulltextsearch`` reaches file content,
OCR text included; the core ``files`` provider matches names and metadata only.

Nothing here needs vector sync or a database, so the tools work in every
deployment mode. They do not fall back to, or fuse with, ``nc_semantic_search``.

On top of Nextcloud's own ACLs, three local rules apply:

* **Excluded providers** (:data:`EXCLUDED_PROVIDERS`) are never listed or called.
* **Per-provider scopes** (:data:`PROVIDER_SCOPES`) hide a provider whose app
  scopes the caller lacks.
* **Tag policy** (``EXCLUDED_TAGS``/``ALLOWED_TAGS``): see
  :data:`POLICED_PROVIDERS` and :data:`EXEMPT_PROVIDERS`.
"""

import logging
import re
from collections.abc import Mapping
from typing import Annotated, Any
from urllib.parse import parse_qs, urlsplit

import anyio
from httpx2 import HTTPStatusError, RequestError
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from nextcloud_client.unified_search import UnifiedSearchError
from pydantic import Field

from nextcloud_mcp_server.auth import require_scopes
from nextcloud_mcp_server.auth.scope_authorization import check_scopes
from nextcloud_mcp_server.context import get_client
from nextcloud_mcp_server.models.unified_search import (
    ListSearchProvidersResponse,
    ProviderSearchResults,
    SearchProviderInfo,
    UnifiedSearchEntry,
    UnifiedSearchResponse,
)
from nextcloud_mcp_server.observability.metrics import instrument_tool
from nextcloud_mcp_server.server.tag_exclusion import (
    FileAccessPolicy,
    configured_file_access_policy,
)

logger = logging.getLogger(__name__)

#: Provider ids never listed nor called, with the reason given to the caller.
#: Astrolabe's provider (``lib/Search/SemanticSearchProvider.php``, id = app id
#: + ``_semantic``) calls back into this server's own Qdrant search: querying it
#: from here would loop, and ``nc_semantic_search`` already serves that index.
EXCLUDED_PROVIDERS: Mapping[str, str] = {
    "astrolabe_semantic": (
        "it is Astrolabe's semantic search, which calls back into this MCP "
        "server; use nc_semantic_search for that index instead"
    ),
}

#: Default fan-out with ``providers`` omitted: the first of these the caller can
#: see. fulltextsearch matches content; files matches names only.
DEFAULT_PROVIDERS: tuple[str, ...] = ("fulltextsearch", "files")

#: Scopes a caller needs, beyond ``search.read``, to see a provider. Unmapped
#: providers need ``search.read`` alone. Provider ids as registered upstream:
#:
#: * files: nextcloud/server ``apps/files/lib/Search/FilesSearchProvider.php``
#: * fulltextsearch: nextcloud/fulltextsearch ``lib/Search/UnifiedSearchProvider.php``
#: * Deck: deck ``lib/Search/DeckProvider.php``, ``lib/Search/CardCommentProvider.php``
#: * Mail: mail ``lib/Search/Provider.php``
#: * Talk: spreed ``lib/Search/ConversationSearch.php``, ``MessageSearch.php``,
#:   ``CurrentMessageSearch.php``
#: * Notes: notes ``lib/AppInfo/SearchProvider.php``
#: * Collectives: collectives ``lib/Search/*Provider.php``
#: * calendar, tasks, contacts: the Calendar and Contacts apps' providers; tasks
#:   need both scopes, as the task tools do.
PROVIDER_SCOPES: Mapping[str, tuple[str, ...]] = {
    "files": ("files.read",),
    "fulltextsearch": ("files.read",),
    "search-deck-card-board": ("deck.read",),
    "search-deck-comment": ("deck.read",),
    "mail": ("mail.read",),
    "talk-conversations": ("talk.read",),
    "talk-message": ("talk.read",),
    "talk-message-current": ("talk.read",),
    "notes": ("notes.read",),
    "collectives": ("collectives.read",),
    "collectives-pages": ("collectives.read",),
    "collectives-page-content": ("collectives.read",),
    "calendar": ("calendar.read",),
    "tasks": ("todo.read", "calendar.read"),
    "contacts": ("contacts.read",),
}

#: With a tag policy set, entries of these providers are checked against it by
#: path, fail-closed: an entry whose path cannot be determined is withheld.
POLICED_PROVIDERS: frozenset[str] = frozenset(
    {
        "files",
        "fulltextsearch",
        "comments",
        "systemtags",
        "collectives",
        "collectives-pages",
        "collectives-page-content",
    }
)

#: With a tag policy set, entries of these providers are returned unfiltered,
#: as those apps' own tools do. Every provider in neither set is withheld whole
#: while a policy is set: it may be file-backed.
EXEMPT_PROVIDERS: frozenset[str] = frozenset(
    {
        "calendar",
        "tasks",
        "contacts",
        "search-deck-card-board",
        "search-deck-comment",
        "mail",
        "talk-conversations",
        "talk-message",
        "talk-message-current",
        "notes",
        "settings",
        "users",
        "appstore",
    }
)

#: Providers queried at once when several are named.
MAX_CONCURRENT_PROVIDERS = 4

#: Filters only sent to providers that advertise them (else Nextcloud answers 400).
_OPTIONAL_FILTERS = ("since", "until", "person")

_FULLTEXT_TITLE = re.compile(r"\((?P<source>[^()\s]+)\) (?P<rest>.*)", re.DOTALL)
_SHORT_LINK = re.compile(r"(?:^|/)f/(?P<id>[0-9]{1,19})/?$")
_FILES_APP = re.compile(r"(?:^|/)apps/files(?:/|$)")
# Bounded: int() refuses strings past sys.get_int_max_str_digits().
_DIGITS = re.compile(r"[0-9]{1,19}")
# The Notes provider's resourceUrl: route ``notes.page.indexnote`` (``/note/{id}``).
_NOTE_LINK = re.compile(r"(?:^|/)apps/notes/note/(?P<id>[0-9]{1,19})/?$")
_INT64_MAX = 2**63 - 1


def note_id_from_url(url: object) -> int | None:
    """The note id in a Notes search entry's ``resourceUrl``; ``None`` if absent.

    Accepts absolute URLs and bare paths, with or without ``/index.php/`` and a
    subfolder prefix, and ignores a trailing ``/``, query string or fragment.
    Returns a positive int64 or ``None``. Never raises.
    """
    if not isinstance(url, str):
        return None
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    match = _NOTE_LINK.search(path)
    if match is None:
        return None
    note_id = int(match["id"])
    return note_id if 0 < note_id <= _INT64_MAX else None


def _webdav_path(path: str) -> str | None:
    """*path* in the WebDAV tools' form: leading ``/``, no empty segments."""
    segments = [s for s in path.split("/") if s]
    if not segments:
        return None
    return "/" + "/".join(segments)


def _file_id(value: Any) -> int | None:
    """A positive file id from an int or a string of ASCII digits."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and _DIGITS.fullmatch(value):
        return int(value) or None
    return None


def map_file_location(
    attributes: Mapping[str, Any], resource_url: str | None
) -> tuple[int | None, str | None]:
    """``(file_id, path)`` of a search hit, for the ``nc_webdav_*`` tools. No I/O.

    In order:

    1. ``attributes.fileId`` / ``attributes.path`` (the ``files`` provider);
    2. a Files short link ``…/f/{id}`` gives the id;
    3. a Files app URL with ``dir`` and ``scrollto`` gives the path: both are
       URL-decoded and joined with exactly one ``/``. files_fulltextsearch builds
       ``dir`` with a trailing ``/``, so a naive join would double it;
    4. anything else: ``(None, None)``.
    """
    file_id = _file_id(attributes.get("fileId"))
    raw_path = attributes.get("path")
    path = _webdav_path(raw_path) if isinstance(raw_path, str) else None
    if file_id is not None or path is not None:
        return file_id, path
    if not isinstance(resource_url, str):
        return None, None
    try:
        parts = urlsplit(resource_url)
    except ValueError:
        return None, None
    if match := _SHORT_LINK.search(parts.path):
        return _file_id(match["id"]), None
    if _FILES_APP.search(parts.path):
        query = parse_qs(parts.query)
        directory, name = query.get("dir"), query.get("scrollto")
        if directory and name:
            return None, _webdav_path(f"{directory[0]}/{name[0]}")
    return None, None


def split_fulltext_title(
    title: str, subline: str
) -> tuple[str | None, str | None, str | None]:
    """``(source, excerpt, document_title)`` of a fulltextsearch entry.

    fulltextsearch's provider titles every entry ``"(<provider id>) "`` plus the
    first excerpt (with the document title in the subline) or, without an
    excerpt, the document title (with an empty subline). A content provider can
    override both; without the prefix nothing is parsed.
    """
    match = _FULLTEXT_TITLE.fullmatch(title)
    if match is None:
        return None, None, None
    if subline:
        return match["source"], match["rest"], subline
    return match["source"], None, match["rest"]


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def parse_entry(provider_id: str, raw: Any) -> UnifiedSearchEntry | None:
    """One raw search entry as a :class:`UnifiedSearchEntry`; ``None`` if not an object.

    Never raises: the body comes from whatever provider an app registered.
    """
    if not isinstance(raw, dict):
        return None
    title = _str_or_none(raw.get("title")) or ""
    subline = _str_or_none(raw.get("subline")) or ""
    url = _str_or_none(raw.get("resourceUrl"))
    raw_attributes = raw.get("attributes")
    attributes = {
        k: v
        for k, v in (raw_attributes.items() if isinstance(raw_attributes, dict) else [])
        if isinstance(k, str)
    }
    file_id, path = map_file_location(attributes, url)
    last_modified = attributes.pop("lastModified", None)
    attributes.pop("fileId", None)
    attributes.pop("path", None)
    source = excerpt = document_title = None
    if provider_id == "fulltextsearch":
        source, excerpt, document_title = split_fulltext_title(title, subline)
    return UnifiedSearchEntry(
        title=title,
        subline=subline,
        url=url,
        source=source,
        excerpt=excerpt,
        document_title=document_title,
        file_id=file_id,
        path=path,
        last_modified=(
            str(last_modified)
            if isinstance(last_modified, (str, int))
            and not isinstance(last_modified, bool)
            else None
        ),
        attributes=attributes,
    )


def _filter_names(filters: Any) -> list[str]:
    """Filter names from ``filters``: a ``{name: type}`` map, or ``[]`` from PHP."""
    if isinstance(filters, dict):
        return [k for k in filters if isinstance(k, str)]
    if isinstance(filters, list):
        return [f for f in filters if isinstance(f, str)]
    return []


def parse_provider(raw: dict[str, Any]) -> SearchProviderInfo | None:
    """One provider from the discovery payload; ``None`` without a string id."""
    provider_id = raw.get("id")
    if not isinstance(provider_id, str) or not provider_id:
        return None
    order = raw.get("order")
    return SearchProviderInfo(
        id=provider_id,
        app_id=_str_or_none(raw.get("appId")),
        name=_str_or_none(raw.get("name")) or provider_id,
        order=order if isinstance(order, int) and not isinstance(order, bool) else None,
        filters=_filter_names(raw.get("filters")),
    )


async def _caller_may_use(ctx: Context, provider_id: str) -> bool:
    """Whether the caller holds the scopes :data:`PROVIDER_SCOPES` maps it to.

    ``check_scopes`` grants everything where scopes are not enforced (BasicAuth).
    """
    scopes = PROVIDER_SCOPES.get(provider_id)
    return not scopes or (await check_scopes(ctx, *scopes))[0]


async def _visible_providers(ctx: Context, client: Any) -> list[SearchProviderInfo]:
    """Discovered providers minus excluded ones and those out of the caller's scopes."""
    providers = []
    for raw in await client.unified_search.list_providers():
        provider = parse_provider(raw)
        if provider is None or provider.id in EXCLUDED_PROVIDERS:
            continue
        if await _caller_may_use(ctx, provider.id):
            providers.append(provider)
    return providers


def apply_tag_policy(
    group: ProviderSearchResults, policy: FileAccessPolicy | None
) -> ProviderSearchResults:
    """Withhold the entries the tag policy denies, counting them on *group*."""
    if policy is None or group.provider_id in EXEMPT_PROVIDERS:
        return group
    if group.provider_id in POLICED_PROVIDERS:
        kept = [e for e in group.entries if e.path and policy.permits(e.path)]
    else:
        kept = []
    group.withheld_count += len(group.entries) - len(kept)
    group.entries = kept
    return group


def _cursor(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return str(value)


async def _search_one(
    client: Any,
    provider: SearchProviderInfo,
    term: str,
    filters: dict[str, str],
    limit: int | None,
    cursor: str | None,
) -> ProviderSearchResults:
    """Run one provider; a failure becomes the group's ``error``."""
    group = ProviderSearchResults(provider_id=provider.id, name=provider.name)
    try:
        data = await client.unified_search.search(
            provider.id, term, limit=limit, cursor=cursor, **filters
        )
    except UnifiedSearchError as e:
        group.error = f"Nextcloud rejected the search: {e.message}"
        return group
    except HTTPStatusError as e:
        logger.warning("Unified Search provider %r failed: %s", provider.id, e)
        group.error = f"Provider failed with HTTP {e.response.status_code}"
        return group
    except RequestError as e:
        logger.warning("Unified Search provider %r unreachable: %r", provider.id, e)
        group.error = f"Provider request failed: {type(e).__name__}"
        return group
    except ValueError as e:
        logger.warning("Unified Search provider %r sent bad JSON: %s", provider.id, e)
        group.error = "Provider returned an unreadable response"
        return group
    except Exception:  # keep one provider's failure out of the others' groups
        logger.warning(
            "Unified Search provider %r failed unexpectedly", provider.id, exc_info=True
        )
        group.error = "Provider failed unexpectedly"
        return group
    if not isinstance(data, dict):
        group.error = "Provider returned an unreadable response"
        return group
    name = data.get("name")
    if isinstance(name, str) and name:
        group.name = name
    group.is_paginated = data.get("isPaginated") is True
    group.cursor = _cursor(data.get("cursor"))
    entries = data.get("entries")
    for raw in entries if isinstance(entries, list) else []:
        if (entry := parse_entry(provider.id, raw)) is not None:
            group.entries.append(entry)
    return group


def configure_unified_search_tools(mcp: MCPServer) -> None:
    """Register the Unified Search tools (core routes: no capability gate)."""

    @mcp.tool(
        title="List Search Providers",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("search.read")
    @instrument_tool
    async def nc_search_list_providers(ctx: Context) -> ListSearchProvidersResponse:
        """List the Nextcloud search providers available to you, for nc_search.

        Each has an id to pass in nc_search's ``providers`` and the filters it
        supports. ``fulltextsearch`` (when installed) searches file content,
        ``files`` searches file names. Providers outside your granted scopes are
        not listed.
        """
        client = await get_client(ctx)
        return ListSearchProvidersResponse(
            providers=await _visible_providers(ctx, client)
        )

    @mcp.tool(
        title="Nextcloud Search",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    @require_scopes("search.read")
    @instrument_tool
    async def nc_search(  # NOSONAR(S107): the parameter list is the tool schema
        ctx: Context,
        term: Annotated[str, Field(min_length=1)],
        providers: list[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        person: str | None = None,
        limit: Annotated[int | None, Field(ge=1, le=25)] = None,
        cursor: str | None = None,
    ) -> UnifiedSearchResponse:
        """Search Nextcloud through its own Unified Search providers, as you.

        Needs no vector sync. With ``providers`` omitted, one provider is
        queried: ``fulltextsearch`` (file content, OCR text included) when it is
        installed, else ``files``, which matches file names and metadata only,
        not content. Name other providers (see nc_search_list_providers), e.g.
        ``["mail", "search-deck-card-board"]``, to search them instead.

        An empty ``fulltextsearch`` result can also mean its search backend is
        down: Nextcloud reports that as no hits.

        Results are grouped per provider. A file hit's ``path`` can be passed to
        the nc_webdav_* tools (e.g. nc_webdav_read_file). ``withheld_count``
        counts hits hidden by the server's tag policy, and ``error`` says why a
        provider failed or was skipped.

        Args:
            term: What to search for (not blank). For fulltextsearch, several
                words match ANY of them. Use +word to require a word, -word to
                exclude one, "two words" for a phrase and prefix* for a prefix
            providers: Provider ids to query. Omit for the default above
            since: ISO 8601 lower bound. Providers without this filter are skipped
            until: ISO 8601 upper bound. Providers without this filter are skipped
            person: Only results involving this user id, where supported
            limit: Results per provider, 1-25 (Nextcloud caps it, 25 by default)
            cursor: A group's ``cursor``, to read its next page, only with
                exactly one provider. If that provider is unknown, excluded or
                skipped for a filter, its group carries the ``error`` instead
        """
        if not term.strip():
            raise ToolError("term must not be blank")
        requested = list(dict.fromkeys(providers)) if providers is not None else None
        if requested is not None and not requested:
            raise ToolError("providers must not be empty; omit it for the default")
        if cursor is not None and requested is not None and len(requested) != 1:
            raise ToolError("cursor needs exactly one provider in providers")

        client = await get_client(ctx)
        visible = {p.id: p for p in await _visible_providers(ctx, client)}
        if requested is None:
            default = next((p for p in DEFAULT_PROVIDERS if p in visible), None)
            if default is None:
                raise ToolError(
                    "Neither 'fulltextsearch' nor 'files' is available to you; "
                    "call nc_search_list_providers and pass providers"
                )
            requested = [default]

        filters = {
            name: value
            for name, value in zip(_OPTIONAL_FILTERS, (since, until, person))
            if value is not None
        }
        groups: dict[str, ProviderSearchResults] = {}
        to_query: list[SearchProviderInfo] = []
        for provider_id in requested:
            if provider_id in EXCLUDED_PROVIDERS:
                groups[provider_id] = ProviderSearchResults(
                    provider_id=provider_id,
                    error=f"Provider is excluded: {EXCLUDED_PROVIDERS[provider_id]}",
                )
            elif (provider := visible.get(provider_id)) is None:
                groups[provider_id] = ProviderSearchResults(
                    provider_id=provider_id,
                    error=(
                        "Unknown provider, or not available to you; see "
                        "nc_search_list_providers"
                    ),
                )
            elif missing := [f for f in filters if f not in provider.filters]:
                groups[provider_id] = ProviderSearchResults(
                    provider_id=provider_id,
                    name=provider.name,
                    error=(
                        "Skipped: the provider does not support the "
                        f"{', '.join(missing)} filter"
                    ),
                )
            else:
                to_query.append(provider)

        limiter = anyio.CapacityLimiter(MAX_CONCURRENT_PROVIDERS)

        async def run(provider: SearchProviderInfo) -> None:
            async with limiter:
                groups[provider.id] = await _search_one(
                    client, provider, term, filters, limit, cursor
                )

        async with anyio.create_task_group() as tg:
            for provider in to_query:
                tg.start_soon(run, provider)

        results = [groups[p] for p in requested]
        if any(g.entries for g in results):
            policy = await configured_file_access_policy(client.webdav)
            results = [apply_tag_policy(g, policy) for g in results]
        return UnifiedSearchResponse(term=term, results=results)
