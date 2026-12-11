"""Tag-based file exclusion for MCP file operations (issue #710).

Resolves the configured ``EXCLUDED_TAGS`` to a set of file paths that
should be hidden from WebDAV MCP tools (list, read, search) and rejected
by mutating tools (write, delete, move, copy).

The flow per call:

1. Parse ``EXCLUDED_TAGS`` (comma-separated tag names) from config.
2. For each tag name, resolve to a tag ID via ``get_tag_by_name``.
3. For each tag ID, fetch all tagged file/folder paths via
   ``get_files_by_tag``.
4. Collect normalised paths into a single ``set[str]``.

Tagging a *folder* excludes the folder itself and every descendant via
prefix match in :func:`is_path_excluded`.

Threat model: this is a defence-in-depth control to prevent accidental
exfiltration via the LLM tool surface. A user controlling the Nextcloud
account whose credentials the server uses can untag files unless the tag
is created with ``user_assignable=false``.

Allowlist mode (GH #2051): ``ALLOWED_TAGS`` is the opposite control. When
set, the file tools show only entries that carry an allowed tag themselves or
through an ancestor folder. Unlike the exclusion lookup it fails *closed*: any
lookup error denies every path for that call. :class:`FileAccessPolicy`
combines both lists, and exclusion wins over the allowlist.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import anyio
from httpx2 import HTTPStatusError
from mcp.server.mcpserver.exceptions import ToolError
from nextcloud_client.webdav import WebDAVClient

from nextcloud_mcp_server.config import get_settings
from nextcloud_mcp_server.utils.parsing import split_csv

logger = logging.getLogger(__name__)


def get_excluded_tag_names() -> list[str]:
    """Return the configured excluded tag names (empty list if disabled)."""
    return split_csv(get_settings().excluded_tags)


async def _resolve_one_tag(
    tag_name: str,
    webdav: WebDAVClient,
    results: list[set[str]],
) -> None:
    """Resolve a single tag's paths and append them as a set to *results*.

    Each task appends its own set to the shared list; ``list.append`` is
    atomic between cooperative yields under anyio (single-threaded
    between awaits) so no explicit lock is needed. Swallows its own
    exceptions so a failure for one tag does not abort the surrounding
    task group (preserves fail-open per-tag semantics).
    """
    try:
        tag = await webdav.get_tag_by_name(tag_name)
    except Exception as e:
        logger.warning(
            "Tag exclusion lookup failed for tag %r (%s); "
            "skipping — files tagged with this tag will be visible",
            tag_name,
            e,
        )
        return

    if tag is None:
        logger.warning(
            "Excluded tag %r was not found; files tagged with it are not "
            "hidden and will be visible. Either the tag does not exist "
            "(check EXCLUDED_TAGS for a typo) or it is invisible, which "
            "hides it from non-admin accounts",
            tag_name,
        )
        return

    if tag.get("id") is None:
        # Malformed PROPFIND response: <oc:systemtag> entry without
        # <oc:id/>. Skip rather than dispatch <oc:systemtag>None</oc:systemtag>.
        logger.warning(
            "Excluded tag %r has no id in the server's response; files "
            "tagged with it are not hidden and will be visible",
            tag_name,
        )
        return

    try:
        files = await webdav.get_files_by_tag(tag["id"])
    except Exception as e:
        logger.warning(
            "Tag exclusion file enumeration failed for tag %r (%s); "
            "skipping — files tagged with this tag will be visible",
            tag_name,
            e,
        )
        return

    paths: set[str] = set()
    for f in files:
        path = _normalise_path(f["path"])
        paths.add(path)
        if f.get("is_directory"):
            logger.debug(
                "Excluding directory %r (tag %r) — descendants will be hidden",
                path,
                tag_name,
            )
    results.append(paths)


async def get_excluded_file_paths(webdav: WebDAVClient) -> set[str]:
    """Resolve excluded tags to the set of paths they cover.

    Tagged directories are added as their own normalised path; descendants
    are blocked via prefix match in :func:`is_path_excluded`.

    Per-tag resolution is fanned out via ``anyio.create_task_group`` so
    that the 2N network calls (1 PROPFIND + 1 REPORT per tag) run
    concurrently rather than serially. No lock is needed: each task
    appends its own ``set`` to a shared list, and append is atomic
    between awaits under anyio's cooperative single-threaded model.

    **Failure mode is fail-open per tag**: if the systemtags endpoint is
    unreachable or returns an error for a given tag, that tag is skipped
    with a warning rather than propagating the error. Reasoning: the
    threat model is preventing *accidental* exfiltration via the LLM tool
    surface; a Nextcloud-side outage of the systemtags API should not
    take down all WebDAV tools. Operators relying on this for stronger
    guarantees should monitor the warning logs.
    """
    tag_names = get_excluded_tag_names()
    if not tag_names:
        return set()

    results: list[set[str]] = []
    async with anyio.create_task_group() as tg:
        for tag_name in tag_names:
            tg.start_soon(_resolve_one_tag, tag_name, webdav, results)

    excluded: set[str] = set().union(*results)
    if excluded:
        # `len(excluded)` counts directly-tagged entries — descendants of
        # tagged directories are hidden too but resolved at check time.
        logger.info(
            "Tag-based exclusion resolved to %d directly-tagged path(s) "
            "for tags: %s (descendants of tagged directories also hidden)",
            len(excluded),
            ", ".join(tag_names),
        )

    return excluded


async def resolve_tool_file_info(
    webdav: WebDAVClient, path: str, folder_message: str
) -> dict[str, Any]:
    """DAV properties of the file at *path*, for a tool called by path.

    Shared by the tools that take a path and need the file's id and etag.

    Raises:
        ToolError: If the path is excluded by tag, does not exist, the
            server's answer carries no file id, or it is a folder (with the
            caller's *folder_message*).
    """
    policy = await get_file_access_policy(webdav)
    policy.check(path)

    try:
        info = await webdav.get_file_info(path)
    except HTTPStatusError as e:
        if e.response.status_code == 404:
            raise ToolError(f"File not found: {path!r}") from None
        raise
    if not info or info.get("id") is None:
        raise ToolError(f"Could not resolve a file id for {path!r}")
    if info.get("is_directory"):
        raise ToolError(folder_message)
    return info


def is_path_excluded(path: str, excluded_paths: set[str]) -> bool:
    """Return True if *path* (or any of its parents) is excluded.

    A path is excluded when it matches an entry exactly, or when an
    excluded entry is one of its directory ancestors (prefix match on
    ``<dir>/``).
    """
    if not excluded_paths:
        return False
    normalised = _normalise_path(path)
    if normalised in excluded_paths:
        return True
    for exc in excluded_paths:
        if normalised.startswith(exc + "/"):
            return True
    return False


def get_allowed_tag_names() -> list[str]:
    """Return the configured allowed tag names (empty list if disabled)."""
    # getattr: callers and tests may hand in a partial settings stand-in that
    # predates this setting; absent means off, like the empty default.
    return split_csv(getattr(get_settings(), "allowed_tags", ""))


def log_allowlist_mode() -> None:
    """Log once at startup that the file tools run in allowlist mode."""
    allowed = get_allowed_tag_names()
    if allowed:
        logger.info(
            "ALLOWED_TAGS set: file tools are in allowlist mode, limited to "
            "files tagged (directly or through a folder) with: %s",
            ", ".join(allowed),
        )


def protected_tag_names() -> set[str]:
    """Tag names the tag tools must not attach, detach or create.

    Empty unless ``ALLOWED_TAGS`` is set: an allowlist the LLM could extend by
    tagging a file itself would be no allowlist at all, and removing an
    excluded tag would widen access the same way. Compared case-insensitively,
    which refuses more than Nextcloud's case-sensitive names strictly need.
    """
    allowed = get_allowed_tag_names()
    if not allowed:
        return set()
    return {t.casefold() for t in [*allowed, *get_excluded_tag_names()]}


class _AllowlistLookupFailed(Exception):
    """An allowed tag could not be resolved; the caller denies everything."""


async def _resolve_one_allowed_tag(
    tag_name: str,
    webdav: WebDAVClient,
    results: list[set[str]],
) -> None:
    """Resolve one allowed tag, raising on any failure (fail closed).

    Unlike :func:`_resolve_one_tag`, an error is not swallowed: it aborts the
    surrounding task group, and :func:`get_allowed_file_paths` turns that into
    "deny all". Only a tag that does not exist is tolerated: it adds no paths.
    """
    try:
        tag = await webdav.get_tag_by_name(tag_name)
        if tag is None:
            logger.warning(
                "Allowed tag %r does not exist; it grants access to nothing",
                tag_name,
            )
            return
        if tag.get("id") is None:
            raise _AllowlistLookupFailed(f"tag {tag_name!r} has no id")
        files = await webdav.get_files_by_tag(tag["id"])
    except _AllowlistLookupFailed:
        raise
    except Exception as e:
        raise _AllowlistLookupFailed(f"lookup of tag {tag_name!r} failed") from e
    results.append({_normalise_path(f["path"]) for f in files})


async def get_allowed_file_paths(webdav: WebDAVClient) -> set[str] | None:
    """Resolve ``ALLOWED_TAGS`` to the paths they cover, failing closed.

    Returns ``None`` when the lookup failed in any way (a request error, a
    non-2xx answer, unparseable XML, a tag without an id): the caller must then
    deny every path. Returns an empty set when the setting is empty; check
    :func:`get_allowed_tag_names` first to tell that apart from "no tag
    resolved to anything".
    """
    tag_names = get_allowed_tag_names()
    if not tag_names:
        return set()
    results: list[set[str]] = []
    try:
        async with anyio.create_task_group() as tg:
            for tag_name in tag_names:
                tg.start_soon(_resolve_one_allowed_tag, tag_name, webdav, results)
    except Exception as e:  # an ExceptionGroup from the task group
        logger.warning(
            "ALLOWED_TAGS lookup failed for tags %s; denying all file access "
            "for this call",
            ", ".join(tag_names),
            exc_info=e,
        )
        return None
    return set().union(*results)


def _is_strict_ancestor(path: str, of: str) -> bool:
    """Whether normalised *path* is a folder above normalised *of*."""
    return path == "" or of.startswith(path + "/")


@dataclass(frozen=True)
class FileAccessPolicy:
    """What the file tools may show, combining ``EXCLUDED_TAGS`` and ``ALLOWED_TAGS``.

    One object per tool call, so the exclusion and allowlist checks cannot
    drift between tools. With ``ALLOWED_TAGS`` empty (``allowed is None``),
    every answer is exactly the ``EXCLUDED_TAGS`` answer of
    :func:`is_path_excluded`.

    Attributes:
        excluded: Normalised paths tagged with an excluded tag.
        allowed: Normalised paths tagged with an allowed tag, or ``None`` when
            the allowlist is off.
        deny_all: The allowlist lookup failed: nothing is allowed.
        excluded_names: The ``EXCLUDED_TAGS`` names, for tags that do not live
            on a file (Collectives page tags, see :meth:`page_denial`).
        allowed_names: The ``ALLOWED_TAGS`` names, likewise.
    """

    excluded: set[str] = field(default_factory=set)
    allowed: set[str] | None = None
    deny_all: bool = False
    excluded_names: frozenset[str] = frozenset()
    allowed_names: frozenset[str] = frozenset()

    @property
    def allowlist_active(self) -> bool:
        return self.allowed is not None or self.deny_all

    @property
    def active(self) -> bool:
        """Whether any check can deny anything (else filtering is a no-op)."""
        return bool(self.excluded) or self.allowlist_active

    def is_excluded(self, path: str) -> bool:
        return is_path_excluded(path, self.excluded)

    def _in_allowlist(self, path: str) -> bool:
        if self.deny_all:
            return False
        if self.allowed is None:
            return True
        return is_path_excluded(path, self.allowed)

    def permits(self, path: str) -> bool:
        """Whether *path* may be read, returned by search, or changed."""
        return not self.is_excluded(path) and self._in_allowlist(path)

    def permits_any(self, paths: list[str]) -> bool:
        """Whether a file reachable at *paths* (same file id) may be used.

        No path may be excluded (one excluded spelling is enough to refuse, as
        before), and with the allowlist on, at least one must be allowed.
        """
        if any(self.is_excluded(p) for p in paths):
            return False
        if not self.allowlist_active:
            return True
        return any(self._in_allowlist(p) for p in paths)

    def is_navigable(self, path: str) -> bool:
        """Whether *path* may be listed: permitted, or a folder above one.

        A navigation ancestor (the root counts) may appear in, and be the
        subject of, a directory listing so a client can walk down to the
        allowed folders. It is never permitted by :meth:`permits`.
        """
        if self.permits(path):
            return True
        if self.deny_all or self.allowed is None or self.is_excluded(path):
            return False
        normalised = _normalise_path(path)
        return normalised == "" or any(
            _is_strict_ancestor(normalised, a) for a in self.allowed
        )

    def denial(self, path: str, *, navigable: bool = False) -> ToolError | None:
        """The error to raise for *path*, or ``None`` if it is accessible.

        An excluded path keeps its long-standing message. A path outside the
        allowlist gets the same "not found" as a missing file, so a denial
        never confirms that the path exists or names a tag.
        """
        if self.is_excluded(path):
            return ToolError(f"Access denied: {path!r} is tagged with an excluded tag")
        ok = self.is_navigable(path) if navigable else self._in_allowlist(path)
        if not ok:
            return ToolError(f"File not found: {path!r}")
        return None

    def page_denial(self, path: str, tag_names: Iterable[str]) -> ToolError | None:
        """:meth:`denial` for a Collectives page file that also carries *tag_names*.

        A page's effective tags come from two sources: the system tags on its
        file and the folders above it (the path checks), and the names of the
        Collectives tags on the page (*tag_names*). A name from either source
        counts the same way: an excluded one denies the page, an allowed one
        lets it through the allowlist, and exclusion wins. Names are compared
        exactly, as system tag names are resolved. A failed allowlist lookup
        still denies every page.
        """
        names = set(tag_names)
        if self.is_excluded(path) or names & self.excluded_names:
            return ToolError(f"Access denied: {path!r} is tagged with an excluded tag")
        if self._in_allowlist(path) or (
            not self.deny_all and names & self.allowed_names
        ):
            return None
        return ToolError(f"File not found: {path!r}")

    def permits_page(self, path: str, tag_names: Iterable[str]) -> bool:
        """Whether a Collectives page passes :meth:`page_denial`."""
        return self.page_denial(path, tag_names) is None

    def check(self, path: str, *, navigable: bool = False) -> None:
        """Raise :meth:`denial`'s error for *path*, if any."""
        error = self.denial(path, navigable=navigable)
        if error is not None:
            raise error

    def check_contents(self, path: str) -> None:
        """Refuse a folder with an excluded entry anywhere below it.

        Copy, move and delete act on the whole subtree, and a copy gets new
        file ids without the system tags, so the excluded content would come
        back at a path no tag covers. The root is above every path.
        """
        normalised = _normalise_path(path)
        if any(_is_strict_ancestor(normalised, exc) for exc in self.excluded):
            raise ToolError(
                f"Access denied: {path!r} contains a path tagged with an excluded tag"
            )


async def file_access_policy(
    webdav: WebDAVClient, excluded: set[str]
) -> FileAccessPolicy:
    """Build the call's :class:`FileAccessPolicy` from its *excluded* paths.

    The caller resolves *excluded* itself, with its own
    ``get_excluded_file_paths``, so the exclusion lookup stays where it was.
    Makes no request when ``ALLOWED_TAGS`` is empty.
    """
    excluded_names = frozenset(get_excluded_tag_names())
    allowed_names = frozenset(get_allowed_tag_names())
    if not allowed_names:
        return FileAccessPolicy(excluded=excluded, excluded_names=excluded_names)
    allowed = await get_allowed_file_paths(webdav)
    return FileAccessPolicy(
        excluded=excluded,
        allowed=allowed,
        deny_all=allowed is None,
        excluded_names=excluded_names,
        allowed_names=allowed_names,
    )


async def get_file_access_policy(webdav: WebDAVClient) -> FileAccessPolicy:
    """Resolve both tag lists into a :class:`FileAccessPolicy`."""
    return await file_access_policy(webdav, await get_excluded_file_paths(webdav))


def tag_policy_configured() -> bool:
    """Whether ``EXCLUDED_TAGS`` or ``ALLOWED_TAGS`` is set (no request made)."""
    return bool(get_excluded_tag_names() or get_allowed_tag_names())


async def configured_file_access_policy(
    webdav: WebDAVClient,
) -> FileAccessPolicy | None:
    """The :class:`FileAccessPolicy`, or ``None`` when neither list is set.

    ``None`` means no check applies, and no request was made. The callers that
    must fail closed (Collectives pages) tell "not configured" apart from "set
    but resolved to nothing" with it. Lookup errors propagate to the caller.
    """
    if not tag_policy_configured():
        return None
    return await get_file_access_policy(webdav)


def _normalise_path(path: str) -> str:
    """Canonicalise *path* for comparison against the excluded set.

    Every spelling that the URL layer / Nextcloud resolves to the same file
    must normalise to the same string, or a non-canonical spelling slips past
    :func:`is_path_excluded` (GHSA-xg6j-v24f-jv8q): backslashes are folded to
    ``/`` (as ``_reject_path_traversal`` does), and empty segments (leading,
    trailing or doubled slashes) and ``.`` segments are dropped. ``..`` is kept
    verbatim: the WebDAV client rejects it before any request is sent, and
    resolving it here would only hide that rejection.

    Unicode normal form is *not* folded: Nextcloud can hold two distinct
    files whose names differ only by NFC/NFD.
    """
    segments = path.replace("\\", "/").split("/")
    return "/".join(seg for seg in segments if seg not in ("", "."))
