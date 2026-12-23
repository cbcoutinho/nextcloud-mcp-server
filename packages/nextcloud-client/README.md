# nextcloud-client

Async Python clients for the Nextcloud APIs, built on `httpx2` and `anyio`. Supported:

- **Files (WebDAV):** read, write, search, tags, versions, trash, comments
- **Calendar and tasks (CalDAV)**
- **Contacts (CardDAV)**
- Notes, Deck, Tables, Talk, Mail, News, Collectives, Cookbook, Sharing, Users, Groups and Shopping List

They are the clients behind
[nextcloud-mcp-server](https://github.com/cbcoutinho/nextcloud-mcp-server).
The clients are released with it and share its version number. Installing them
does **not** pull in the MCP server's dependencies.

```bash
pip install nextcloud-client
```

## Usage

```python
import anyio
from httpx2 import BasicAuth

from nextcloud_client import NextcloudClient


async def main():
    nc = NextcloudClient(
        "https://cloud.example.com",
        "alice",
        BasicAuth("alice", "app-password"),
        password="app-password",  # CalDAV builds its own auth from the raw secret
    )
    async for note in nc.notes.get_all_notes():
        print(note["title"])
    print(await nc.webdav.list_directory("/"))


anyio.run(main)
```

For OAuth, use `NextcloudClient.from_token(base_url, token, username)`.

### TLS and connection reuse

```python
import ssl

NextcloudClient(..., verify=ssl.create_default_context(cafile="ca.pem"))
NextcloudClient(..., verify=False)  # self-signed dev instances only
NextcloudClient(..., keepalive=False)  # fresh connection per request
```

### User-Agent

Every request, CalDAV included, sends `User-Agent: nextcloud-client/<version>`
(`nextcloud_client.http.USER_AGENT`), so Nextcloud's access logs can tell this
client apart from other scripts. Pass your own application's name instead:

```python
NextcloudClient(..., user_agent="My Sync Tool/1.2")
```

### Long Deck comments

Nextcloud rejects comments over 1000 characters (`HTTP 400 "Message exceeds
allowed character limit of 1000"`). `create_split_comment` posts a longer
message as a thread of up to 10 parts, each prefixed `(i/N)`, with parts 2..N
replying to part 1:

```python
from nextcloud_client.deck import (
    CommentTooLongToSplitError,
    PartialSplitCommentError,
    split_comment,
)

posted = await nc.deck.create_split_comment(card_id, long_text)  # list[DeckComment]
parts = split_comment(long_text)  # the same parts, without posting
```

`CommentTooLongToSplitError` means more than 10 parts would be needed, and
nothing was posted. `PartialSplitCommentError` means a part failed after its
retries (see [Retries](#retries)): its `posted` attribute lists the comments
that were posted. Resume with `resume_from`, which posts only the remaining
parts as replies to part 1 instead of re-sending the whole message:

```python
try:
    posted = await nc.deck.create_split_comment(card_id, long_text)
except PartialSplitCommentError as e:
    posted = await nc.deck.create_split_comment(
        card_id, long_text, resume_from=e.posted
    )
```

`resume_from` must be non-empty and shorter than the part count, else
`ValueError` is raised before anything is posted.
`nextcloud_client.comments` has the underlying `split_message`,
`measured_length` and `COMMENT_MAX_LENGTH`.

### Retries

Every buffered request (`_make_request`, which all app clients use) retries
failures that mean "not now". Each policy has its own budget, so one never
spends another's attempts. The constants live in `nextcloud_client.base`.

| Failure | Attempts | Wait | When spent |
|---|---|---|---|
| 429 Too Many Requests | `MAX_RETRIES` (5) | flat `RATE_LIMIT_BACKOFF_SECONDS` (5 s) | `RuntimeError` |
| 423 Locked | 1 + `LOCK_MAX_RETRIES` (3) | jittered, doubling from `LOCK_BACKOFF_SECONDS` (0.5 s) | the original 423 (`DavLocked`) |
| 500, 502, 503, 504 | `SERVER_ERROR_MAX_ATTEMPTS` (4) | jittered, doubling from `SERVER_ERROR_BACKOFF_SECONDS` (1 s), at most `SERVER_ERROR_MAX_BACKOFF_SECONDS` (8 s) | `RetriesExhaustedHTTPError` |
| Transport errors (connect errors, timeouts, protocol errors) | same budget as 5xx | same as 5xx | `RetriesExhaustedTransportError` |

The 5xx/transport policy also has a wall-clock cap,
`SERVER_ERROR_RETRY_DEADLINE_SECONDS` (30 s from the first attempt): a wait
that would end after it is never started. `RetriesExhaustedHTTPError`
subclasses `httpx2.HTTPStatusError` and `RetriesExhaustedTransportError`
subclasses `httpx2.TransportError`, so existing handlers still catch them.
Both carry `operation` (method and path), `attempts` and `last_error` (also
chained as `__cause__`), and their message names all three. Any other 4xx is
raised at once.

**Non-idempotent methods.** GET, HEAD, OPTIONS, PROPFIND, REPORT, PUT and
DELETE are retried on every failure above. POST and every other method (PATCH,
MKCOL, MOVE, COPY, LOCK, PROPPATCH, ...) are only re-sent when the request
certainly was not processed: a 503 (maintenance mode, "unavailable"), or a
connect error, connect timeout or pool timeout. A 500, 502 or 504, a read or
write timeout, or a protocol error after sending may mean the write landed, so
it is raised unchanged. A caller can override the default with
`_make_request(..., idempotent=True)`.

**Deck comments.** `DeckClient.create_comment` goes one step further. After an
ambiguous failure it reads the newest comments on the card and, if one has the
same trimmed message and parent, was written by the current user and was
created since the first attempt (less a small clock-skew allowance), returns it
instead of posting again. If none matches it posts again, within the same
attempt and deadline budget. If that check fails, the original error is raised
and nothing more is posted. `create_split_comment` gets this for every part,
so a part that fails once is retried in place.

Streaming downloads (`_stream_request`) keep their own 429-only retry of the
connect phase.

### Metrics and tracing

The clients have no dependency on prometheus or OpenTelemetry. To observe them,
subclass `nextcloud_client.instrumentation.Instrumentation` and install it:

```python
from nextcloud_client import instrumentation


class Hooks(instrumentation.Instrumentation):
    def on_api_call(self, app, method, status_code, duration): ...


instrumentation.hooks = Hooks()
```

## License

AGPL-3.0-only.
