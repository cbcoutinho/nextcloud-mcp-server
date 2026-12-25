# ADR-047: Person-confirmed approvals

## Status

Proposed — 2026-12-25. Tracked as Deck card #2611. Reference key, as in ADR-043:
`#N` is a Deck card, `PR #N` a GitHub pull request in this repo.

Builds on [ADR-046](ADR-046-basket-workflows.md) §1a (approvals) and
[ADR-043](ADR-043-mcp-apps-generalisation.md) §4 (the elicitation rule). The
Astrolabe side (recording the confirmation, the session checks, the dialog) is
described in Astrolabe's `adr/0002-astrolabe-as-plugin-host.md`.

## Context

An `approval=True` tool (ADR-046 §1a) runs with a single-use token bound to the
user, the tool and a digest of the changes the page was shown. The token proves
that the caller **was shown** those changes. It does not prove that a person
looked at them:

- the other check, `client_supports_apps`, is something the client declares
  about itself;
- `visibility=["app"]` only asks a client to hide the tool; the server does not
  refuse a call because of it.

So a model signed in as a user, in a client that declares MCP Apps support, can
call the prepare tool and then the apply tool with no person involved.

Astrolabe, the MCP App host, already asks the person in a Nextcloud dialog,
outside the sandboxed page, before it relays a write tool's call. But that
dialog was a UX step, not an authorization boundary: the server never learned
whether it was answered, and any request from the user's session could claim it
was. For most approvals that is enough. For a change a person must decide (the
decision inbox's submit, #2602, whose purpose is to keep a person in control) it
is not.

## Decision

A tool declared `app_tool(..., approval=True, person=True)` runs only with proof,
written by Astrolabe and read by this server, that a person confirmed this
change in Astrolabe's host dialog.

1. **Summary at mint.** The prepare tool mints the token with a short summary of
   the change: `mint(user, operation, subject, summary)`. It is one line of plain
   text, 1 to 200 characters after trimming, written by server code from what
   the tool computed, never copied from client arguments. It is stored with the
   token (`basket_approvals.summary`, migration 016).
2. **Person flag.** The tool is published with `_meta["nextcloud-mcp/person"]:
   true` in `tools/list`. `person=True` without `approval=True` raises at import.
3. **Summary in the dialog.** When the page calls the tool, Astrolabe looks the
   summary up with the user's bearer token (`POST /api/v1/approvals/summary`,
   by the lowercase hex SHA-256 of the token and the tool name; the lookup never
   spends the token) and shows it in its dialog as plain text, with the tool's
   title. Without a summary, Astrolabe offers no way to continue.
4. **Recording.** When the person confirms, Astrolabe lists the tools, sees the
   person flag, runs its session checks (below), and only then records a
   confirmation for (user, tool, hash of the token) and forwards the call. A
   record lasts 600 seconds and can be consumed once. Only the hash is stored.
5. **Consumption.** Before the tool runs, this server redeems the token and then
   consumes the confirmation from Astrolabe
   (`POST /apps/astrolabe/api/v1/approvals/confirmations/consume`, admin-only)
   with its own OAuth client-credentials token, for the user and tool of the
   redeemed token. Both are spent whichever check fails, so a refused call can't
   be retried with the same token.
6. **Fail closed.** The tool is refused unless the token is valid for this user
   and tool, carries a summary, and Astrolabe answered `200` with
   `confirmed: true`. Every other case refuses with a `ToolError` that changes
   nothing: no summary, no confirmation, a used or expired one, another user or
   tool, Astrolabe unreachable or answering an error, or a server with no
   `oidc_client_id` / `oidc_client_secret`.

Nothing an MCP client sends can create the record: Astrolabe writes it only in
its relay, only for an interactive browser session, and only this server reads
it. Because the record is bound to the token, and the token to the user, the
tool, the digest of the exact changes and the summary, the proof inherits that
binding.

Approvals without `person=True` (the rename plugin's apply and undo, basket
`in_place` transitions) behave exactly as before and never call Astrolabe.

### Which logins may record

Astrolabe must tell a person's browser session from a program holding the
user's credentials. A reading of the Nextcloud server source (stable33,
stable35) and `user_oidc` (main), not tested on a live server, found that no
single request property does it:

- `Request::passesCSRFCheck()` accepts any request with a non-empty
  `OCS-APIRequest` header once the strict cookie check passes, on regular
  controllers too. A request with an app password and that header passes it.
- The session value `app_password` is set for app-password logins (Bearer,
  Basic, or an app password typed into the login form), but not for a
  `user_oidc` bearer token, nor for Basic auth with the real password.
- A `user_oidc` bearer login creates a session. A later request that sends only
  that session's cookie has no `Authorization` header and no `app_password`,
  can fetch a CSRF token, and looks like a browser session.

So Astrolabe sets a session marker (`astrolabe_interactive_login`) at login,
from a listener on Nextcloud's login events, when the login request had no
`Authorization` or `AUTHORIZATION-APP-API` header and the session has no
`app_password`, and removes it otherwise. At recording time it requires the
marker, no such header and no `app_password` on the current request, and a
valid CSRF token checked explicitly (the `OCS-APIRequest` header does not
replace it). A refused call gets `403` with code `interactive_session_required`.

These checks apply **only to person-confirmed tools**, after the tool listing.
Every other relayed call behaves as before. A person-confirmed tool that an old
or cached listing does not mark is forwarded without a record, and this server
refuses it, which is the safe result.

**Accepted exception.** For a `user_oidc` bearer token of the user who is
already signed in in that session, Nextcloud's `loginWithApache()` skips the
login, no event fires, and the marker stays. That session began as a browser
login, and the request carrying the header is refused by the header check
anyway.

People who were signed in before the release have no marker and may need to log
in once more before they can confirm a person-confirmed change.

Any test-only endpoint that runs the same session check for Astrolabe's
real-Nextcloud tests must answer `404` unless a system config flag that is off
by default is set, like the pact provider-state endpoint, and must never be
enabled in production.

## What it protects against

- A model or MCP client that drives the prepare and apply tools with MCP calls
  alone, whichever client it is and whatever capabilities it declares.
- A client holding the user's app password or bearer token that sends
  `confirmed=true` to Astrolabe's relay itself: its request carries an
  `Authorization` header or comes from a session without the marker, so nothing
  is recorded.
- A page that tries to describe the change in the dialog: the dialog's summary
  comes from this server, bound to the token, never from the page's message.

## What it does not protect against

- A program that controls the person's logged-in browser: a browser-automation
  agent, a malicious extension. It can click the dialog like the person.
  Controlling the browser is out of scope; no password step was added.
- An Astrolabe admin, or anything holding this server's OAuth client secret:
  they can write or consume confirmations directly.
- A person who confirms without reading.
- The full details of the change. They are still drawn by the plugin's own page
  (third-party HTML). Only the short summary is vouched for by the server.

## Alternatives

- **A signed attestation from Astrolabe**, passed by the page with the call. It
  needs key distribution and rotation between Astrolabe and this server, and
  the attestation would travel through the sandboxed page and the MCP client,
  which are exactly the parties not trusted. A server-to-server consume reuses
  the client-credentials channel that already exists (`AstrolabeClient`), and
  is single-use by construction.
- **URL-mode elicitation**: the server sends the person to a page of its own to
  confirm. No current host supports it, it moves the person out of the page
  that shows the change, and the server would need its own login and UI, which
  Astrolabe already is.
- **A password step** in the dialog (Nextcloud's password confirmation). It
  would stop a browser-automation agent only until it learns the password, and
  breaks single sign-on users who have no Nextcloud password.
- **Request checks alone** (no login marker): not enough, as the login-type
  finding above shows.

## Consequences

- A plugin uses `person=True` for any change a person must decide, and its
  prepare tool must pass a summary (`docs/plugin-views.md`). Such a tool works
  only through the Astrolabe host page.
- A deployment without OIDC client credentials cannot run person-confirmed
  tools: they are refused, not let through.
- The example plugin's `example_apply_greeting` shows the pattern, and
  `tests/server/test_person_confirmed_approval.py` shows an MCP client with a
  valid token is refused.
- Pact covers both new boundaries: this server consumes Astrolabe's consume
  endpoint (`tests/contract/test_astrolabe_approval_confirmations_consumer.py`),
  and Astrolabe consumes the summary lookup (verified by
  `tests/contract/test_mcp_provider_verification.py`).
