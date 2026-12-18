import logging
import ssl
from collections.abc import Sequence
from email.utils import parsedate_to_datetime

import anyio
from httpx2 import (
    AsyncBaseTransport,
    Auth,
    Request,
    RequestNotRead,
    Response,
    Timeout,
)

from .activity import ActivityClient
from .auth import BearerAuth
from .base import MAX_BUFFERED_RESPONSE_BYTES as MAX_BUFFERED_RESPONSE_BYTES
from .base import STREAMING_REQUEST_EXTENSION
from .base import ResponseTooLarge as ResponseTooLarge
from .calendar import CalendarClient
from .collectives import CollectivesClient
from .contacts import ContactsClient
from .cookbook import CookbookClient
from .deck import DeckClient
from .groups import GroupsClient
from .http import USER_AGENT, nextcloud_httpx_client, nextcloud_httpx_transport
from .lucarne import LucarneClient
from .mail import MailClient
from .news import NewsClient
from .notes import NotesClient
from .ocs import OCS_REQUEST_HEADERS
from .pantry import PantryClient
from .photos import PhotosClient
from .sharing import SharingClient
from .shopping_list import ShoppingListClient
from .tables import TablesClient
from .talk import TalkClient
from .unified_search import UnifiedSearchClient
from .users import UsersClient
from .webdav import WebDAVClient

logger = logging.getLogger(__name__)

# Headers that carry a credential. The Authorization header holds the user's
# app password (Basic) or OAuth token (Bearer): a full-account credential.
_SECRET_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


def _redacted_headers(headers) -> dict[str, str]:
    """``headers`` for a log line, with every credential replaced.

    The auth scheme stays visible ("Basic <redacted>"), which is what a
    debugging session needs to know; the credential never reaches the log.
    """
    redacted: dict[str, str] = {}
    for name, value in headers.items():
        if name.lower() not in _SECRET_HEADERS:
            redacted[name] = value
        elif name.lower() == "cookie":
            redacted[name] = "<redacted>"
        else:
            scheme = value.split(" ", 1)[0] if " " in value else ""
            redacted[name] = f"{scheme} <redacted>".strip()
    return redacted


async def log_request(request: Request) -> None:
    """Log the outgoing request at DEBUG, without touching a streamed body.

    httpx2 only buffers a request body up front when it is given as bytes, str,
    form data or JSON. For a streamed body (an async iterable, or multipart
    ``files=``) ``request.content`` raises ``RequestNotRead`` instead. It used
    to be evaluated as a log argument even with DEBUG off, so any such request
    on the shared client would fail in this hook before it was sent.
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    logger.debug(
        "Request event hook: %s %s - Waiting for content",
        request.method,
        request.url,
    )
    try:
        body: object = request.content
    except RequestNotRead:
        body = "<streaming; body not read>"
    logger.debug("Request body: %s", body)
    logger.debug("Headers: %s", _redacted_headers(request.headers))


async def log_response(response: Response):
    """Log the response body at DEBUG, without ever consuming a streamed one.

    Two bugs lived in the three lines this replaces, and together they defeated
    the entire streamed-download path in production:

    1. ``aread()`` ran **unconditionally**, while only the logging was gated by
       DEBUG. Every response in the app was therefore fully buffered and
       stringified regardless of log level, purely to serve a line nobody saw.
    2. httpx2 invokes response hooks BEFORE the body is fetched, so on a streamed
       GET that ``aread()`` pulled the whole document into memory and left the
       caller's ``aiter_bytes()`` loop with nothing to stream. A 1 GB ingest
       download became a 1 GB buffer plus its decoded ``.text`` copy -- ~3.6x the
       file size resident -- which OOMKilled the fast-tier ingest workers.

    So: bail out before the read when DEBUG is off, and never read a request the
    caller marked as streaming.
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    if response.request.extensions.get(STREAMING_REQUEST_EXTENSION):
        # Reading here would consume the stream the caller is about to iterate.
        logger.debug("Response [%s] <streaming; body not read>", response.status_code)
        return
    await response.aread()
    logger.debug("Response [%s] %s", response.status_code, response.text)


def _as_mime_tuple(value: str | Sequence[str] | None) -> tuple[str, ...]:
    """Normalise one-or-many MIME types to a tuple.

    A tuple specifically: it is passed straight to ``str.startswith``, which
    accepts a tuple of prefixes and so does the OR for free. A bare string is
    wrapped rather than iterated -- iterating it would match every file whose
    content type starts with any single letter of the type.
    """
    # One return, so the varying length is plainly a collection rather than a
    # record whose shape a caller might unpack (python:S8495).
    if value is None:
        types: Sequence[str] = ()
    elif isinstance(value, str):
        types = (value,)
    else:
        types = value
    return tuple(types)


def _normalise_search_result(item: dict) -> dict:
    """Normalise a webdav.search_files item to the get_files_by_tag shape."""
    path = item.get("path", "")
    if path and not path.startswith("/"):
        path = "/" + path

    last_modified_timestamp = item.get("last_modified_timestamp")
    last_modified = item.get("last_modified")
    if last_modified_timestamp is None and last_modified:
        try:
            last_modified_timestamp = int(
                parsedate_to_datetime(last_modified).timestamp()
            )
        except (TypeError, ValueError):
            last_modified_timestamp = None

    file_id = item.get("file_id") if item.get("file_id") is not None else item.get("id")

    return {
        "id": file_id,
        "path": path,
        "name": item.get("name") or (path.rsplit("/", 1)[-1] if path else ""),
        "size": item.get("size", 0),
        "content_type": item.get("content_type", ""),
        "last_modified": last_modified,
        "last_modified_timestamp": last_modified_timestamp,
        "etag": item.get("etag"),
        "is_directory": item.get("is_directory", False),
    }


class AsyncDisableCookieTransport(AsyncBaseTransport):
    """This Transport disable cookies from accumulating in the httpx2 AsyncClient

    Thanks to: https://github.com/encode/httpx2/issues/2992#issuecomment-2133258994
    """

    def __init__(self, transport: AsyncBaseTransport):
        self.transport = transport

    async def handle_async_request(self, request: Request) -> Response:
        response = await self.transport.handle_async_request(request)
        response.headers.pop("set-cookie", None)
        return response


class NextcloudClient:
    """Main Nextcloud client that orchestrates all app clients."""

    def __init__(
        self,
        base_url: str,
        username: str,
        auth: Auth | None = None,
        *,
        auth_username: str | None = None,
        password: str | None = None,
        token: str | None = None,
        verify: bool | ssl.SSLContext = True,
        keepalive: bool = True,
        user_agent: str = USER_AGENT,
    ):
        # ``verify`` is httpx2's: False disables TLS verification, and an
        # SSLContext carries a custom CA. ``keepalive=False`` opens a fresh
        # connection per request (see ``http.nextcloud_httpx_transport``).
        # ``user_agent`` is sent as ``User-Agent`` on every request, CalDAV
        # included. It defaults to ``http.USER_AGENT`` (``nextcloud-client/<version>``).
        #
        # ``username`` is the Nextcloud UID and DAV path fallback. Discovery can
        # replace that fallback with the canonical principal id when Nextcloud
        # exposes a different DAV identity. ``auth_username`` is the credential
        # identity Nextcloud authenticates the app password against (the
        # loginName), which differs from the UID for OIDC-provisioned users.
        # Defaults to ``username`` so single-user and OAuth modes are unchanged.
        # Callers pass the matching ``auth=BasicAuth(auth_username, ...)`` for
        # the httpx2 leg; ``auth_username`` is threaded to the CalDAV client,
        # which builds its own auth object from the raw credential.
        self.username = username
        auth_username = auth_username or username
        self._client = nextcloud_httpx_client(
            base_url=base_url,
            auth=auth,
            verify=verify,
            user_agent=user_agent,
            transport=AsyncDisableCookieTransport(
                nextcloud_httpx_transport(verify=verify, keepalive=keepalive)
            ),
            event_hooks={"request": [log_request], "response": [log_response]},
            timeout=Timeout(timeout=30, connect=5),
        )

        # Initialize app clients
        self.notes = NotesClient(self._client, username)
        self.webdav = WebDAVClient(self._client, username)
        self.tables = TablesClient(self._client, username)
        # CalendarClient takes raw credentials so caldav (which uses niquests as
        # its preferred backend in v3.x) builds a backend-compatible auth object
        # itself — passing httpx2.BasicAuth here breaks under niquests (#731).
        self.calendar = CalendarClient(
            base_url,
            username,
            auth_username=auth_username,
            password=password,
            token=token,
            verify=verify,
            user_agent=user_agent,
        )
        self.contacts = ContactsClient(self._client, username)
        self.cookbook = CookbookClient(self._client, username)
        self.collectives = CollectivesClient(self._client, username)
        self.deck = DeckClient(self._client, username)
        self.news = NewsClient(self._client, username)
        self.mail = MailClient(self._client, username)
        self.talk = TalkClient(self._client, username)
        self.users = UsersClient(self._client, username)
        self.groups = GroupsClient(self._client, username)
        self.sharing = SharingClient(self._client, username)
        self.shopping_list = ShoppingListClient(self._client, username)
        self.pantry = PantryClient(self._client, username)
        self.lucarne = LucarneClient(self._client, username)
        self.activity = ActivityClient(self._client, username)
        self.photos = PhotosClient(self._client, username)
        self.unified_search = UnifiedSearchClient(self._client, username)

    @classmethod
    def from_token(
        cls,
        base_url: str,
        token: str,
        username: str,
        *,
        verify: bool | ssl.SSLContext = True,
        keepalive: bool = True,
        user_agent: str = USER_AGENT,
    ):
        """Create NextcloudClient with OAuth bearer token.

        Args:
            base_url: Nextcloud base URL
            token: OAuth access token
            username: Nextcloud username
            verify: TLS verification, as for ``__init__``
            keepalive: Connection reuse, as for ``__init__``
            user_agent: ``User-Agent`` header, as for ``__init__``

        Returns:
            NextcloudClient configured with bearer token authentication
        """
        logger.info("Creating NC Client for user '%s' using OAuth token", username)
        return cls(
            base_url=base_url,
            username=username,
            auth=BearerAuth(token),
            token=token,
            verify=verify,
            keepalive=keepalive,
            user_agent=user_agent,
        )

    async def capabilities(self):
        response = await self._client.get(
            "/ocs/v2.php/cloud/capabilities",
            headers=dict(OCS_REQUEST_HEADERS),
        )
        response.raise_for_status()

        return response.json()

    async def get_enabled_apps(self) -> set[str]:
        """Return the set of app ids enabled for the authenticated user.

        Uses the per-user core navigation endpoint, which lists only apps the
        current user can access (respecting group restrictions). The vector
        scanner uses this to skip polling apps the user lacks, which would 404
        and flood tenant logs. Preferred over ``/cloud/capabilities`` because
        the News app advertises no capability and so never appears there.
        """
        response = await self._client.get(
            "/ocs/v2.php/core/navigation/apps",
            headers=dict(OCS_REQUEST_HEADERS),
        )
        response.raise_for_status()
        data = response.json()
        # ``X or {}``/``or []`` (not ``.get(k, default)``) so a present-but-null
        # ``ocs``/``data`` (``{"ocs": null}``) coerces to empty instead of
        # raising AttributeError on ``None.get``.
        ocs = data.get("ocs") or {}
        # A 200 carrying ``meta.status != "ok"`` is an OCS-level failure (auth /
        # permission edge cases) that ``raise_for_status`` can't see. Raise so
        # the scanner's ``_get_enabled_apps_or_none`` catches it and falls back
        # to scanning every app, rather than silently gating all apps off for a
        # cycle on an empty ``data``. Tolerate a missing/empty meta (our own
        # mocks, and any envelope that omits it).
        status = (ocs.get("meta") or {}).get("status")
        if status and status != "ok":  # falsy (missing/None/"") tolerated
            raise ValueError(f"OCS navigation returned status={status!r}")
        entries = ocs.get("data") or []
        enabled: set[str] = set()
        for entry in entries:
            # ``app`` is the canonical app id; ``id`` matches it for the apps we
            # gate. Union both so an unexpected nav-entry shape never hides an
            # enabled app — a false "disabled" would skip real indexing.
            for key in ("app", "id"):
                value = entry.get(key)
                if value:
                    enabled.add(value)
        return enabled

    async def _walk_tagged_dir(
        self,
        dir_path: str,
        mime_types: tuple[str, ...],
        tag_name: str,
    ) -> tuple[list[dict], bool]:
        """Descendants of ``dir_path`` matching any of ``mime_types``.

        Nextcloud's SEARCH takes a single content type per query, so this is one
        request per type -- issued concurrently rather than in sequence, or a
        tagged folder would cost six sequential round-trips at the default type
        list where it used to cost one, and discovery latency scales with the
        number of tagged folders.

        Returns the descendants found plus whether any type's walk failed; each
        failure is logged per type, and ``find_files_by_tag`` turns any failure
        into an error rather than a partial result.
        """
        results: list[list[dict]] = [[] for _ in mime_types]
        failed = False

        async def walk(index: int, mime_type: str) -> None:
            nonlocal failed
            try:
                # find_all_by_type pages past Nextcloud's default ~100-result
                # SEARCH page so every tagged-folder descendant is discovered;
                # find_by_type would silently cap a large folder.
                results[index] = await self.webdav.find_all_by_type(
                    mime_type, scope=dir_path
                )
            except Exception as e:
                failed = True
                logger.warning(
                    "Tag-based directory walk failed for %r (tag %r, mime %s): "
                    "%s. Files of that type under this folder will NOT be "
                    "indexed until the walk succeeds.",
                    dir_path,
                    tag_name,
                    mime_type,
                    e,
                )

        # Results are collected by index rather than appended, so the order does
        # not depend on which request finished first -- discovery output stays
        # deterministic for the same corpus.
        async with anyio.create_task_group() as tg:
            for index, mime_type in enumerate(mime_types):
                tg.start_soon(walk, index, mime_type)

        return [row for rows in results for row in rows], failed

    async def find_files_by_tag(
        self,
        tag_name: str,
        mime_type_filter: str | Sequence[str] | None = None,
    ) -> list[dict]:
        """Return files carrying ``tag_name``, expanding tagged folders into matching descendants when ``mime_type_filter`` is set.

        ``mime_type_filter`` accepts one MIME type or several. Several are
        OR-ed: a tagged folder is expanded once per type, because Nextcloud's
        SEARCH takes a single content type per query.
        """
        mime_types = _as_mime_tuple(mime_type_filter)
        tag = await self.webdav.get_tag_by_name(tag_name)
        if not tag:
            logger.debug("Tag %r not found, returning empty list", tag_name)
            return []

        items = await self.webdav.get_files_by_tag(tag["id"])
        if not items:
            logger.debug("No items found with tag %r", tag_name)
            return []

        logger.debug(
            "Found %d directly-tagged item(s) with tag %r", len(items), tag_name
        )

        # Split into directly-tagged files vs tagged directories.
        by_id: dict[int, dict] = {}
        tagged_dirs: list[dict] = []
        for item in items:
            if item.get("is_directory"):
                tagged_dirs.append(item)
                continue
            if mime_types and not item.get("content_type", "").startswith(mime_types):
                continue
            file_id = item.get("id")
            if file_id is None:
                continue
            by_id[file_id] = item

        # Expand each tagged directory into its descendant files matching
        # the MIME filter. Skip when no MIME filter is set — see docstring.
        if mime_types and tagged_dirs:
            for dir_info in tagged_dirs:
                dir_path = dir_info.get("path", "").strip("/")
                descendants, walk_failed = await self._walk_tagged_dir(
                    dir_path, mime_types, tag_name
                )
                # Never return a short list as if complete: the scanner treats
                # every indexed file missing from it as deleted (Deck #1373).
                if walk_failed:
                    raise RuntimeError(
                        f"Tag {tag_name!r} discovery incomplete: walk of "
                        f"{dir_path!r} failed"
                    )

                added = 0
                for d in descendants:
                    if d.get("is_directory"):
                        continue
                    file_id = (
                        d.get("file_id")
                        if d.get("file_id") is not None
                        else d.get("id")
                    )
                    if file_id is None:
                        continue
                    if file_id in by_id:
                        # Directly-tagged entry already wins; keeps the
                        # canonical shape from get_files_by_tag.
                        continue
                    by_id[file_id] = _normalise_search_result(d)
                    added += 1

                logger.debug(
                    "Tag %r: directory %r expanded to %d descendant %s file(s)",
                    tag_name,
                    dir_path,
                    added,
                    ", ".join(mime_types),
                )

        files = list(by_id.values())
        if mime_types:
            logger.info(
                "Returning %d file(s) with tag %r (mime_type=%s, "
                "%d directly-tagged folder(s) expanded)",
                len(files),
                tag_name,
                ", ".join(mime_types),
                len(tagged_dirs),
            )
        else:
            logger.info("Returning %d file(s) with tag %r", len(files), tag_name)
        return files

    def _get_webdav_base_path(self) -> str:
        """Helper to get the base WebDAV path for the authenticated user."""
        return self.webdav._get_webdav_base_path()

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit - closes all clients."""
        await self.close()
        return False  # Don't suppress exceptions

    async def close(self):
        """Close the HTTP client and CalDAV client."""
        await self._client.aclose()
        await self.calendar.close()
