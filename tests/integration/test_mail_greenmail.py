"""End-to-end Mail integration tests against a live GreenMail + Nextcloud stack.

These exercise the mail MCP tools through the single-user `mcp` service
(http://localhost:8000) against a real Nextcloud `app` with the Mail app
installed and a GreenMail-backed account provisioned for the `admin` test user.

Why this suite exists (#965 follow-up): the Mail 5.x *direct REST* routes
(`/index.php/apps/mail/api/{accounts,mailboxes,messages,outbox}`) are CSRF-gated
(regular non-OCS controllers, no `@NoCSRFRequired`), while `NextcloudClient`
strips `Set-Cookie` (`AsyncDisableCookieTransport`) and authenticates per-request
with an App Password — so it cannot maintain the session a CSRF `requesttoken`
needs. This suite proves, end-to-end, whether the mail feature actually works
from the MCP server before we decide to keep or remove it.

Requires the `mail` + `single-user` compose profiles:

    docker compose --profile mail --profile single-user up --build -d
    scripts/provision-greenmail-account.sh admin admin@example.org
    uv run pytest -m integration tests/integration/test_mail_greenmail.py -v
"""

import base64
import email
import email.policy
import imaplib
import io
import json
import smtplib
import subprocess
import urllib.request
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest
from PIL import Image

pytestmark = [pytest.mark.integration]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROVISION_SCRIPT = _REPO_ROOT / "scripts" / "provision-greenmail-account.sh"

ADMIN_EMAIL = "admin@example.org"


def _tool_payload(result) -> dict:
    """Extract the JSON body returned by an MCP tool call.

    Tools return a Pydantic ``BaseResponse`` serialized as the first text
    content block; ``isError`` results raise so the test fails loudly with the
    server-side error (which, for a CSRF rejection, is the evidence we want).
    """
    if getattr(result, "is_error", False):
        text = result.content[0].text if result.content else "<no content>"
        raise AssertionError(f"MCP tool returned an error: {text}")
    return json.loads(result.content[0].text)


GREENMAIL_READINESS_URL = "http://localhost:8085/api/service/readiness"


def _greenmail_is_up(url: str = GREENMAIL_READINESS_URL) -> bool:
    """Whether GreenMail's readiness URL answers (the script's own check)."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return 200 <= response.status < 300
    except (OSError, ValueError):
        return False


def _check_provisioning(
    proc: subprocess.CompletedProcess, greenmail_up: Callable[[], bool]
) -> None:
    """Fail on a provisioning error while GreenMail is up; skip only when it is down.

    A skip here used to hide every GreenMail test in single-user CI (Deck card
    #2716), where the workflow has already provisioned the account and this is
    the script's second run. So once GreenMail answers, a failed run is a real
    failure, reported with the script's output.
    """
    if proc.returncode == 0:
        return
    output = f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
    if greenmail_up():
        pytest.fail(
            "GreenMail is up but provision-greenmail-account.sh failed "
            f"(rc={proc.returncode}):\n{output}"
        )
    pytest.skip(f"GreenMail is not reachable (mail profile not running?):\n{output}")


@pytest.fixture(scope="module")
def provisioned_mail_account() -> str:
    """Ensure a GreenMail-backed mail account exists for `admin`.

    Skips the whole module only when GreenMail is unreachable (lanes and dev
    machines without the `mail` profile); fails when provisioning fails while
    GreenMail is up.
    """
    if not _PROVISION_SCRIPT.exists():
        pytest.skip("provision-greenmail-account.sh missing")
    proc = subprocess.run(
        ["bash", str(_PROVISION_SCRIPT), "admin", ADMIN_EMAIL],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
    )
    _check_provisioning(proc, _greenmail_is_up)
    return ADMIN_EMAIL


def _seed_inbox_message(subject: str, body: str) -> None:
    """Deliver a multipart message to the admin mailbox via GreenMail SMTP (3025).

    The message is deliberately ``multipart/alternative`` (plain + HTML). GreenMail
    2.1.x has a bug where an IMAP ``BODY`` fetch on a *non*-multipart (plain
    text/plain) message throws ``ClassCastException`` (String → MimeMultipart),
    which Nextcloud Mail surfaces as "Could not connect to IMAP server" on
    ``get_message``. A multipart body sidesteps that GreenMail defect; real IMAP
    servers handle either shape.
    """
    msg = EmailMessage()
    msg["From"] = "sender@example.org"
    msg["To"] = ADMIN_EMAIL
    msg["Subject"] = subject
    msg.set_content(body)
    msg.add_alternative(f"<p>{body}</p>", subtype="html")
    with smtplib.SMTP("localhost", 3025, timeout=15) as smtp:
        smtp.send_message(msg)


def _seed_message_with_attachment(
    subject: str,
    attachment: bytes,
    filename: str,
    *,
    maintype: str = "text",
    subtype: str = "plain",
) -> None:
    """Deliver a multipart/mixed message carrying a file attachment via SMTP.

    ``maintype``/``subtype`` default to ``text/plain``; pass e.g.
    ``application``/``pdf`` to attach a binary file.
    """
    msg = EmailMessage()
    msg["From"] = "sender@example.org"
    msg["To"] = ADMIN_EMAIL
    msg["Subject"] = subject
    msg.set_content("see attached")
    msg.add_alternative("<p>see attached</p>", subtype="html")
    msg.add_attachment(
        attachment, maintype=maintype, subtype=subtype, filename=filename
    )
    with smtplib.SMTP("localhost", 3025, timeout=15) as smtp:
        smtp.send_message(msg)


def _minimal_pdf_bytes() -> bytes:
    """A tiny but structurally valid single-page PDF (with a ``%PDF`` signature).

    Built inline (no fixture file) so the binary-attachment roundtrip test is
    self-contained. Exercises the non-text path that base64-encodes raw bytes.
    """
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n",
    ]
    pdf = b"%PDF-1.4\n"
    offsets = []
    for obj in objects:
        offsets.append(len(pdf))
        pdf += obj
    xref_pos = len(pdf)
    pdf += b"xref\n0 %d\n" % (len(objects) + 1)
    pdf += b"0000000000 65535 f \n"
    for off in offsets:
        pdf += b"%010d 00000 n \n" % off
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    pdf += b"startxref\n%d\n%%%%EOF\n" % xref_pos
    return pdf


def _sync_mail_account(account_id: int, *, force: bool = False) -> None:
    """Force Nextcloud Mail to sync the IMAP account so seeded mail is visible.

    ``force`` bypasses Mail's 2h throttle on mailbox-list discovery, needed to
    pick up a folder created directly over IMAP.
    """
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "app",
            "php",
            "/var/www/html/occ",
            "mail:account:sync",
            *(["--force"] if force else []),
            str(account_id),
        ],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        # Surface a sync failure so a later "message not found" assertion reads
        # as a sync problem, not a client bug.
        print(
            f"WARNING: mail:account:sync failed (rc={proc.returncode}): {proc.stderr}"
        )


async def _first_account_id(nc_mcp_client) -> int:
    data = _tool_payload(await nc_mcp_client.call_tool("nc_mail_list_accounts", {}))
    accounts = data["results"]
    assert accounts, "no mail accounts returned"
    return accounts[0]["id"]


async def _sync_and_fetch_message(nc_mcp_client, subject: str) -> dict:
    """Sync the account, locate the seeded message by subject, return its full body.

    Drives list_mailboxes → list_messages → get_message through the MCP tools.
    """
    account_id = await _first_account_id(nc_mcp_client)
    _sync_mail_account(account_id)

    mailboxes = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_mailboxes", {"account_id": account_id}
        )
    )["results"]
    inbox = next(m for m in mailboxes if m["name"].upper() == "INBOX")

    # Newest-first ordering means the just-seeded message is on the first page,
    # so limit=20 finds it even on a persistent INBOX with >20 older messages.
    messages = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_messages", {"mailbox_id": inbox["databaseId"], "limit": 20}
        )
    )["results"]
    match = next((m for m in messages if m["subject"] == subject), None)
    assert match is not None, f"seeded message {subject!r} not found in {messages}"

    return _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_get_message", {"message_id": match["databaseId"]}
        )
    )["message"]


async def test_list_accounts_returns_provisioned_account(
    nc_mcp_client, provisioned_mail_account
):
    """The decisive CSRF test: list the provisioned account via the MCP server.

    If the direct REST route is CSRF-gated for our cookieless App-Password
    client, this call fails — which is the evidence that the mail feature does
    not work from the MCP server.
    """
    data = _tool_payload(await nc_mcp_client.call_tool("nc_mail_list_accounts", {}))
    # Responses serialize by alias (e.g. mailboxes expose ``databaseId``), so the
    # account address comes back under the Mail API's ``emailAddress`` key.
    emails = [a["emailAddress"] for a in data["results"]]
    assert provisioned_mail_account in emails


async def test_list_mailboxes(nc_mcp_client, provisioned_mail_account):
    """List mailboxes for the provisioned account (expects at least INBOX)."""
    account_id = await _first_account_id(nc_mcp_client)
    data = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_mailboxes", {"account_id": account_id}
        )
    )
    names = {m["name"].upper() for m in data["results"]}
    assert "INBOX" in names


async def test_list_and_get_message_roundtrip(nc_mcp_client, provisioned_mail_account):
    """Seed a message via SMTP, sync, then list + fetch it through the MCP tools."""
    subject = "GreenMail integration probe"
    _seed_inbox_message(subject, "hello from greenmail")

    full = await _sync_and_fetch_message(nc_mcp_client, subject)
    assert full["subject"] == subject


async def test_get_attachment_roundtrip(nc_mcp_client, provisioned_mail_account):
    """Seed a message with a file attachment, then fetch it through the MCP tools."""
    subject = "Attachment integration probe"
    payload = b"hello attachment contents\n"
    _seed_message_with_attachment(subject, payload, "note.txt")

    full = await _sync_and_fetch_message(nc_mcp_client, subject)
    attachments = full["attachments"]
    assert attachments, f"no attachments on message {full}"
    att = attachments[0]
    assert att["fileName"] == "note.txt"

    fetched = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_get_attachment",
            {"message_id": full["id"], "attachment_id": att["id"]},
        )
    )
    assert fetched["name"] == "note.txt"
    # The direct attachment route returns raw bytes, which the client always
    # base64-encodes (GH #989), so decode the base64 to recover the payload.
    decoded = base64.b64decode(fetched["content"]).decode("utf-8")
    assert payload.decode("utf-8").strip() in decoded


async def test_get_pdf_attachment_roundtrip(nc_mcp_client, provisioned_mail_account):
    """Fetch a binary (PDF) attachment end-to-end via the direct route (GH #989).

    Complements the text-attachment test: PDF bytes are not valid UTF-8, so this
    proves the direct route + base64 encoding round-trips arbitrary binary data
    (not just text) and preserves it byte-for-byte, including the ``%PDF``
    signature. Runs against the single-user / BasicAuth MCP server — the same
    deployment mode as the original bug report.
    """
    subject = "PDF attachment integration probe"
    payload = _minimal_pdf_bytes()
    assert payload.startswith(b"%PDF")
    _seed_message_with_attachment(
        subject, payload, "sample.pdf", maintype="application", subtype="pdf"
    )

    full = await _sync_and_fetch_message(nc_mcp_client, subject)
    attachments = full["attachments"]
    assert attachments, f"no attachments on message {full}"
    att = attachments[0]
    assert att["fileName"] == "sample.pdf"

    fetched = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_get_attachment",
            {"message_id": full["id"], "attachment_id": att["id"]},
        )
    )
    assert fetched["name"] == "sample.pdf"
    assert (fetched["mime"] or "").lower() == "application/pdf"
    # Decode base64 and confirm the raw bytes survived intact (binary-safe).
    decoded = base64.b64decode(fetched["content"])
    assert decoded == payload
    assert decoded.startswith(b"%PDF")
    assert fetched["size"] == len(payload)


def _jpeg_bytes(size: tuple[int, int]) -> bytes:
    """A solid-colour JPEG of ``size``, for the image-attachment tests."""
    out = io.BytesIO()
    Image.new("RGB", size, (20, 100, 180)).save(out, format="JPEG")
    return out.getvalue()


async def test_view_image_attachment_arrives_as_a_scaled_image(
    nc_mcp_client, provisioned_mail_account
):
    """A photo attachment comes back as an MCP image block a vision model can see.

    Goes through the real Mail app: the bytes are downloaded from the direct
    attachment route, decoded and scaled on the MCP server, and the image block
    is decoded here to assert what a model would actually receive.
    """
    subject = "Image attachment integration probe"
    _seed_message_with_attachment(
        subject,
        _jpeg_bytes((3000, 2000)),
        "photo.jpg",
        maintype="image",
        subtype="jpeg",
    )

    full = await _sync_and_fetch_message(nc_mcp_client, subject)
    attachments = full["attachments"]
    assert attachments, f"no attachments on message {full}"
    att = attachments[0]
    assert att["fileName"] == "photo.jpg"

    result = await nc_mcp_client.call_tool(
        "nc_mail_view_attachment",
        {"message_id": full["id"], "attachment_id": att["id"]},
    )

    assert result.is_error is False, f"tool failed: {result.content}"
    block = result.content[0]
    assert block.type == "image", f"first block is {block.type}, not an image"
    assert block.mime_type == "image/jpeg"
    image = Image.open(io.BytesIO(base64.b64decode(block.data)))
    assert image.size == (1568, 1045)
    data = result.structured_content
    assert data["name"] == "photo.jpg"
    assert data["message_id"] == full["id"]
    assert data["attachment_id"] == att["id"]
    assert data["mime_type"] == "image/jpeg"
    assert (data["width"], data["height"]) == (1568, 1045)
    assert (data["source_width"], data["source_height"]) == (3000, 2000)
    assert data["size"] == len(base64.b64decode(block.data))


async def test_view_attachment_refuses_a_pdf(nc_mcp_client, provisioned_mail_account):
    """A non-image attachment is refused, and the error names the right tool."""
    subject = "PDF view-attachment integration probe"
    _seed_message_with_attachment(
        subject,
        _minimal_pdf_bytes(),
        "sample.pdf",
        maintype="application",
        subtype="pdf",
    )

    full = await _sync_and_fetch_message(nc_mcp_client, subject)
    attachments = full["attachments"]
    assert attachments, f"no attachments on message {full}"
    att = attachments[0]

    result = await nc_mcp_client.call_tool(
        "nc_mail_view_attachment",
        {"message_id": full["id"], "attachment_id": att["id"]},
    )

    assert result.is_error is True
    text = result.content[0].text
    assert "not an image" in text
    assert "sample.pdf" in text
    assert "nc_mail_get_attachment" in text


@pytest.mark.xfail(
    reason="Mail outbox send fails internally (HTTP 500, before any SMTP "
    "connection) for a CLI-provisioned GreenMail account — the sender identity "
    "isn't resolved (stored row has from:[]). This is a Mail-app/test-env "
    "limitation, not the MCP client: the client implements the two-step "
    "create+send per OutboxController::create, and the create step succeeds.",
    strict=False,
)
async def test_send_message_via_outbox(nc_mcp_client, provisioned_mail_account):
    """Send a message through the Mail outbox (create succeeds; SMTP send is env-limited)."""
    account_id = await _first_account_id(nc_mcp_client)
    subject = "Sent from MCP via outbox"
    # `to` as a JSON-array string, the form older callers use; the SDK decodes
    # it before validation. From is derived from account_id.
    data = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_send_message",
            {
                "account_id": account_id,
                "to": json.dumps(
                    [{"email": "recipient@example.org", "label": "Recipient"}]
                ),
                "subject": subject,
                "body": "body sent through the Nextcloud Mail outbox API",
            },
        )
    )
    assert data["success"] is True


async def test_save_draft_lands_in_drafts_and_delivers_nothing(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """Save a draft, find it in the account's Drafts mailbox, and prove nothing went out.

    Both halves matter. The draft has to reach IMAP: one only staged in
    Nextcloud's database is invisible to every mail client, which is why the
    tool moves it. And the recipient must receive nothing: ``mail.draft`` exists
    for deployments that withhold ``mail.send``, so a delivered draft would be a
    privilege escalation, not a cosmetic bug.

    GreenMail starts with no Drafts mailbox, so on a fresh stack this also
    covers the Mail app creating one on the first save. Both checks go to IMAP
    directly rather than through nc_mail_list_messages, whose listing of a
    mailbox Mail does not sync in the background can lag behind the server.
    """
    token = uuid.uuid4().hex[:8]
    subject = f"Draft probe {token}"
    recipient = f"draft-probe-{token}@example.org"
    cc_recipient = f"draft-cc-{token}@example.org"

    account_id = await _first_account_id(nc_mcp_client)
    saved = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_save_draft",
            {
                "account_id": account_id,
                # The array form, as the schema advertises it, with a cc: cc
                # and bcc could not be passed at all before they were typed as
                # arrays.
                "to": [{"label": "Draft Probe", "email": recipient}],
                "cc": [{"email": cc_recipient}],
                "subject": subject,
                "body": "prepared through the MCP server, never sent",
            },
        )
    )
    assert saved["account_id"] == account_id
    assert saved["move_result"] == "Message moved to IMAP"

    # The account's own drafts mailbox, as the Mail app records it.
    accounts = await nc_client.mail.list_accounts()
    account = next(a for a in accounts if a["id"] == account_id)
    drafts_id = account.get("draftsMailboxId")
    assert drafts_id is not None, f"no drafts mailbox after saving: {account}"
    mailboxes = await nc_client.mail.get_mailboxes(account_id)
    drafts_name = next(m["name"] for m in mailboxes if m["databaseId"] == drafts_id)

    imap = imaplib.IMAP4("localhost", 3143)
    try:
        imap.login(ADMIN_EMAIL, "greenmail-test-pw")
        typ, _ = imap.select(drafts_name, readonly=True)
        assert typ == "OK", f"IMAP SELECT {drafts_name} failed"
        _, found = imap.search(None, "SUBJECT", token)
        ids = found[0].split()
        assert len(ids) == 1, f"expected one draft {subject!r} in {drafts_name}"
        _, flags = imap.fetch(ids[0], "(FLAGS)")
        assert b"\\Draft" in flags[0], f"draft lacks the \\Draft flag: {flags}"
        # Every draft the tool saves is marked as AI-generated, which Mail
        # (5.12+) writes into the IMAP draft as a header.
        _, header = imap.fetch(ids[0], "(BODY.PEEK[HEADER.FIELDS (X-AI-GENERATED)])")
        assert b"X-AI-Generated: 1" in header[0][1], f"draft not marked: {header}"
        _, cc_header = imap.fetch(ids[0], "(BODY.PEEK[HEADER.FIELDS (CC)])")
        assert cc_recipient.encode() in cc_header[0][1], f"cc lost: {cc_header}"
    finally:
        imap.logout()

    # Nothing was delivered. GreenMail runs with auth disabled, so logging in
    # as the recipient works (and creates the mailbox if nothing ever arrived).
    imap = imaplib.IMAP4("localhost", 3143)
    try:
        imap.login(recipient, "greenmail-test-pw")
        imap.select("INBOX", readonly=True)
        _, found = imap.search(None, "SUBJECT", token)
        assert found[0].split() == [], f"draft {subject!r} was delivered"
    finally:
        imap.logout()


async def test_save_draft_attaches_a_nextcloud_file(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """A file named by path ends up as a MIME attachment of the IMAP draft.

    Drafts and the outbox take the same ``attachments`` payload, and the
    outbox send cannot pass against GreenMail (see test_send_message_via_outbox),
    so the draft is where the ``cloud`` attachment type is proven end to end.
    """
    token = uuid.uuid4().hex[:8]
    path = f"/mail-attachment-{token}.pdf"
    await nc_client.webdav.write_file(path, _minimal_pdf_bytes(), "application/pdf")
    try:
        account_id = await _first_account_id(nc_mcp_client)
        saved = _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_save_draft",
                {
                    "account_id": account_id,
                    "to": [{"email": f"attach-{token}@example.org"}],
                    "subject": f"Attachment probe {token}",
                    "body": "see attached",
                    "attachments": [path],
                },
            )
        )
        assert f"mail-attachment-{token}.pdf" in saved["message"]

        accounts = await nc_client.mail.list_accounts()
        account = next(a for a in accounts if a["id"] == account_id)
        mailboxes = await nc_client.mail.get_mailboxes(account_id)
        drafts_name = next(
            m["name"]
            for m in mailboxes
            if m["databaseId"] == account.get("draftsMailboxId")
        )
        imap = imaplib.IMAP4("localhost", 3143)
        try:
            imap.login(ADMIN_EMAIL, "greenmail-test-pw")
            imap.select(drafts_name, readonly=True)
            _, found = imap.search(None, "SUBJECT", token)
            ids = found[0].split()
            assert len(ids) == 1, f"expected one draft with {token} in {drafts_name}"
            _, structure = imap.fetch(ids[0], "(BODYSTRUCTURE)")
            assert f"mail-attachment-{token}.pdf".encode() in structure[0], (
                f"attachment missing from the draft: {structure}"
            )
        finally:
            imap.logout()
    finally:
        await nc_client.webdav.delete_resource(path)


async def test_save_draft_refuses_a_missing_attachment(
    nc_mcp_client, provisioned_mail_account
):
    """Mail would drop the unknown path and save anyway; the tool must not."""
    account_id = await _first_account_id(nc_mcp_client)
    arguments = {
        "account_id": account_id,
        "to": [{"email": "nobody@example.org"}],
        "subject": "should not be saved",
        "body": "x",
        "attachments": [f"/no-such-file-{uuid.uuid4().hex}.pdf"],
    }
    # The tool raises MCPError; NextcloudMCPServer.call_tool maps it to an
    # is_error result (see observability/metrics.py), not a JSON-RPC error.
    result = await nc_mcp_client.call_tool("nc_mail_save_draft", arguments)

    assert result.is_error is True
    text = result.content[0].text
    assert "Nothing was sent" in text
    assert "File not found" in text


async def test_list_messages_fetches_a_new_draft_before_listing(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """A draft saved after Drafts was cached shows up in the next listing.

    Mail's background job does not sync Drafts, so without the incremental
    sync nc_mail_list_messages runs before reading, the second listing would
    answer from the cache the first one left and miss the new draft.
    """
    account_id = await _first_account_id(nc_mcp_client)

    async def save_draft(subject: str) -> None:
        await nc_mcp_client.call_tool(
            "nc_mail_save_draft",
            {
                "account_id": account_id,
                "to": [{"email": "list-sync-probe@example.org"}],
                "subject": subject,
                "body": "listing freshness probe",
            },
        )

    async def list_drafts(drafts_id: int) -> dict:
        return _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_list_messages",
                # force_sync: a generous budget, so a slow CI runner cannot
                # turn this into a timed_out answer from the cache.
                {"mailbox_id": drafts_id, "limit": 50, "force_sync": True},
            )
        )

    # The first save creates Drafts on a fresh GreenMail; listing caches it.
    await save_draft(f"List sync warm-up {uuid.uuid4().hex[:8]}")
    accounts = await nc_client.mail.list_accounts()
    drafts_id = next(a for a in accounts if a["id"] == account_id)["draftsMailboxId"]
    assert drafts_id is not None
    await list_drafts(drafts_id)

    subject = f"List sync probe {uuid.uuid4().hex[:8]}"
    await save_draft(subject)
    data = await list_drafts(drafts_id)

    assert data["sync_status"] == "synced", data.get("notice")
    subjects = [m["subject"] for m in data["results"]]
    assert subject in subjects, f"new draft missing from {subjects}"


def _set_sync_lock(mailbox_id: int, value: str) -> None:
    """Set a mailbox's sync lock (a Unix time, as SQL) as another sync would."""
    subprocess.run(
        ["docker", "compose", "exec", "-T", "db"]
        + ["mariadb", "-u", "root", "-ppassword", "nextcloud", "-e"]
        + [
            f"UPDATE oc_mail_mailboxes SET sync_new_lock = {value} "
            f"WHERE id = {mailbox_id}"
        ],
        cwd=str(_REPO_ROOT),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )


async def test_list_messages_waits_for_another_sync_of_the_mailbox(
    nc_mcp_client, provisioned_mail_account
):
    """Mail answers 409 while a sync holds the mailbox. The tool waits for it,
    and names the reason when the mailbox stays locked."""
    account_id = await _first_account_id(nc_mcp_client)
    mailboxes = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_mailboxes", {"account_id": account_id}
        )
    )["results"]
    inbox = next(m for m in mailboxes if m["name"].upper() == "INBOX")
    inbox_id = inbox["databaseId"]

    try:
        _set_sync_lock(inbox_id, "UNIX_TIMESTAMP()")
        locked = await nc_mcp_client.call_tool(
            "nc_mail_list_messages", {"mailbox_id": inbox_id}
        )
        assert locked.is_error
        assert "Another sync of mailbox" in locked.content[0].text

        # Mail ignores a lock older than 300 seconds, so this one is released
        # about 8 seconds from now.
        _set_sync_lock(inbox_id, "UNIX_TIMESTAMP() - 292")
        data = _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_list_messages",
                {"mailbox_id": inbox_id, "force_sync": True},
            )
        )
        assert data["sync_status"] in ("synced", "initial_sync"), data.get("notice")
    finally:
        _set_sync_lock(inbox_id, "NULL")


async def test_save_draft_follows_editor_mode_and_appends_signature(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """GH #1933: with no is_html, a richtext account gets an HTML draft that
    carries the account's signature, as the Mail composer would write it."""
    token = uuid.uuid4().hex[:8]
    account_id = await _first_account_id(nc_mcp_client)
    await nc_client.mail._api_write(
        "PATCH", f"/accounts/{account_id}", json_data={"editorMode": "richtext"}
    )
    await nc_client.mail._api_write(
        "PUT",
        f"/accounts/{account_id}/signature",
        json_data={"signature": f"<p>Sig-{token}</p>"},
    )
    try:
        accounts = _tool_payload(
            await nc_mcp_client.call_tool("nc_mail_list_accounts", {})
        )
        account = next(a for a in accounts["results"] if a["id"] == account_id)
        # Responses serialize by alias, as for ``emailAddress`` above.
        assert account["editorMode"] == "richtext"
        assert account["has_signature"] is True

        _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_save_draft",
                {
                    "account_id": account_id,
                    "to": [],
                    "subject": f"Signature probe {token}",
                    "body": "<p>Body text</p>",
                },
            )
        )
        mailboxes = await nc_client.mail.get_mailboxes(account_id)
        accounts_raw = await nc_client.mail.list_accounts()
        drafts_id = next(a for a in accounts_raw if a["id"] == account_id)[
            "draftsMailboxId"
        ]
        drafts_name = next(m["name"] for m in mailboxes if m["databaseId"] == drafts_id)

        imap = imaplib.IMAP4("localhost", 3143)
        try:
            imap.login(ADMIN_EMAIL, "greenmail-test-pw")
            imap.select(drafts_name, readonly=True)
            _, found = imap.search(None, "SUBJECT", token)
            ids = found[0].split()
            assert len(ids) == 1
            _, raw = imap.fetch(ids[0], "(RFC822)")
        finally:
            imap.logout()
        source = raw[0][1].decode(errors="replace")
        assert "text/html" in source, "draft is not HTML"
        assert f"Sig-{token}" in source, "signature missing from draft"
    finally:
        await nc_client.mail._api_write(
            "PATCH", f"/accounts/{account_id}", json_data={"editorMode": "plaintext"}
        )
        await nc_client.mail._api_write(
            "PUT", f"/accounts/{account_id}/signature", json_data={"signature": None}
        )


async def _drafts_mailbox(nc_client, account_id: int) -> tuple[int, str] | None:
    """``(databaseId, name)`` of the account's Drafts mailbox, if it has one."""
    accounts = await nc_client.mail.list_accounts()
    drafts_id = next(a for a in accounts if a["id"] == account_id).get(
        "draftsMailboxId"
    )
    if drafts_id is None:
        return None
    mailboxes = await nc_client.mail.get_mailboxes(account_id)
    return drafts_id, next(m["name"] for m in mailboxes if m["databaseId"] == drafts_id)


def _drafts_on_imap(drafts_name: str, token: str) -> list[EmailMessage]:
    """The messages in the Drafts mailbox whose subject contains ``token``.

    Read over IMAP, not through the Mail app, so a draft that only exists in
    Mail's database (or was only flagged deleted there) does not count.
    """
    imap = imaplib.IMAP4("localhost", 3143)
    try:
        imap.login(ADMIN_EMAIL, "greenmail-test-pw")
        typ, _ = imap.select(drafts_name, readonly=True)
        assert typ == "OK", f"IMAP SELECT {drafts_name} failed"
        _, found = imap.search(None, "SUBJECT", token)
        messages = []
        for num in found[0].split():
            _, data = imap.fetch(num, "(BODY.PEEK[])")
            messages.append(
                email.message_from_bytes(
                    data[0][1], _class=EmailMessage, policy=email.policy.default
                )
            )
        return messages
    finally:
        imap.logout()


def _attachment_names(message: EmailMessage) -> list[str | None]:
    return [part.get_filename() for part in message.iter_attachments()]


def _tool_error(result) -> str:
    assert result.is_error, f"expected the tool to fail: {result.content}"
    return result.content[0].text if result.content else ""


async def test_draft_with_files_attachment_can_be_revised(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """Save a draft with a Files attachment, then revise it with
    nc_mail_update_draft: the attachment and body are carried over from IMAP,
    the revision is itself AI-marked (so it can be revised again), and the
    old draft leaves the Drafts mailbox."""
    token = uuid.uuid4().hex[:8]
    file_name = f"draft-attachment-{token}.pdf"
    await nc_client.webdav.write_file(
        file_name, _minimal_pdf_bytes(), "application/pdf"
    )
    try:
        account_id = await _first_account_id(nc_mcp_client)
        saved = _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_save_draft",
                {
                    "account_id": account_id,
                    "to": [{"email": f"attach-probe-{token}@example.org"}],
                    "subject": f"Attach probe {token}",
                    "body": f"first version {token}",
                    "attachments": [f"/{file_name}"],
                    "include_signature": False,
                },
            )
        )
        assert saved["attachments"] == [file_name]
        old_id = saved["message_id"]
        assert old_id is not None, f"draft id not found: {saved['message']}"

        drafts = await _drafts_mailbox(nc_client, account_id)
        assert drafts is not None
        _, drafts_name = drafts
        [stored] = _drafts_on_imap(drafts_name, token)
        assert _attachment_names(stored) == [file_name]

        revised = _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_update_draft",
                {"message_id": old_id, "subject": f"Attach probe {token} v2"},
            )
        )
        assert revised["old_draft_deleted"] is True, revised["warnings"]
        assert revised["warnings"] == []
        assert revised["attachments"] == [file_name]
        assert revised["message_id"] not in (None, old_id), revised["message"]

        # Only the revision is left in Drafts, and it kept what was not passed.
        [new] = _drafts_on_imap(drafts_name, token)
        assert new["Subject"] == f"Attach probe {token} v2"
        assert new["X-AI-Generated"] == "1", "revision lost the AI marker"
        assert _attachment_names(new) == [file_name]
        body = new.get_body(preferencelist=("html", "plain"))
        assert body is not None and f"first version {token}" in body.get_content()
        assert f"attach-probe-{token}@example.org" in str(new["To"])
    finally:
        await nc_client.webdav.delete_resource(file_name)


async def test_save_draft_with_a_missing_files_path_saves_nothing(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """Mail drops an unreadable Files attachment without an error; the tool
    must notice, discard the staged draft, and leave IMAP untouched."""
    token = uuid.uuid4().hex[:8]
    missing = f"/no-such-file-{token}.pdf"
    account_id = await _first_account_id(nc_mcp_client)

    error = _tool_error(
        await nc_mcp_client.call_tool(
            "nc_mail_save_draft",
            {
                "account_id": account_id,
                "to": [],
                "subject": f"Missing attachment probe {token}",
                "body": "never saved",
                "attachments": [missing],
            },
        )
    )
    assert missing in error
    assert "Nothing was sent" in error

    drafts = await _drafts_mailbox(nc_client, account_id)
    if drafts is not None:  # no Drafts mailbox yet means nothing was saved
        assert _drafts_on_imap(drafts[1], token) == []


async def test_update_draft_refuses_a_draft_the_user_wrote(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """mail.draft may only replace drafts an assistant saved. A draft without
    the X-AI-Generated marker is the user's own and must stay untouched."""
    token = uuid.uuid4().hex[:8]
    account_id = await _first_account_id(nc_mcp_client)
    # Makes sure the account has a Drafts mailbox on a fresh stack.
    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_save_draft",
            {
                "account_id": account_id,
                "to": [],
                "subject": f"Drafts mailbox seed {token}",
                "body": "seed",
            },
        )
    )
    drafts = await _drafts_mailbox(nc_client, account_id)
    assert drafts is not None
    drafts_id, drafts_name = drafts

    # A draft as another mail client would store it: no AI marker. Multipart,
    # because GreenMail fails a BODY fetch on a single-part message (see
    # _seed_inbox_message).
    human = EmailMessage()
    human["From"] = ADMIN_EMAIL
    human["Subject"] = f"Human draft {token}"
    human.set_content("written by a person")
    human.add_alternative("<p>written by a person</p>", subtype="html")
    imap = imaplib.IMAP4("localhost", 3143)
    try:
        imap.login(ADMIN_EMAIL, "greenmail-test-pw")
        typ, _ = imap.append(drafts_name, r"(\Draft)", None, human.as_bytes())
        assert typ == "OK", "IMAP APPEND failed"
    finally:
        imap.logout()

    await nc_client.mail.sync_mailbox(drafts_id)
    listed = await nc_client.mail.list_messages(drafts_id, limit=100)
    human_id = next(
        (m["databaseId"] for m in listed if m.get("subject") == human["Subject"]),
        None,
    )
    assert human_id is not None, f"appended draft not listed: {listed}"

    error = _tool_error(
        await nc_mcp_client.call_tool(
            "nc_mail_update_draft",
            {"message_id": human_id, "subject": "taken over"},
        )
    )
    assert "not marked as AI-generated" in error
    assert "Nothing was changed" in error
    subjects = [m["Subject"] for m in _drafts_on_imap(drafts_name, token)]
    assert subjects.count(human["Subject"]) == 1, subjects


# --- Write operations -------------------------------------------------------
#
# These are the decisive CSRF evidence for the *mutating* routes: PUT/POST/DELETE
# on /index.php/apps/mail/api/... carry no @NoCSRFRequired either, so if the
# OCS-APIRequest header did not exempt them, every test below would fail.


async def _seeded_message_id(nc_mcp_client, subject: str) -> int:
    """Seed a message, sync, and return its database id."""
    _seed_inbox_message(subject, "write-tool probe")
    full = await _sync_and_fetch_message(nc_mcp_client, subject)
    return full["id"]


async def test_set_flags_marks_message_read_and_unread(
    nc_mcp_client, provisioned_mail_account
):
    """GH #1148: mark a message read, then unread, and observe the flag flip."""
    message_id = await _seeded_message_id(nc_mcp_client, "Flag probe: seen")

    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_set_flags", {"message_id": message_id, "seen": True}
        )
    )
    seen = _tool_payload(
        await nc_mcp_client.call_tool("nc_mail_get_message", {"message_id": message_id})
    )["message"]
    assert seen["flags"]["seen"] is True

    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_set_flags", {"message_id": message_id, "seen": False}
        )
    )
    unseen = _tool_payload(
        await nc_mcp_client.call_tool("nc_mail_get_message", {"message_id": message_id})
    )["message"]
    assert unseen["flags"]["seen"] is False


async def test_set_flags_stars_without_touching_seen(
    nc_mcp_client, provisioned_mail_account
):
    """Omitted flags must be left alone, not reset."""
    message_id = await _seeded_message_id(nc_mcp_client, "Flag probe: starred")

    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_set_flags", {"message_id": message_id, "seen": True}
        )
    )
    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_set_flags", {"message_id": message_id, "flagged": True}
        )
    )

    message = _tool_payload(
        await nc_mcp_client.call_tool("nc_mail_get_message", {"message_id": message_id})
    )["message"]
    assert message["flags"]["flagged"] is True
    assert message["flags"]["seen"] is True


async def test_tag_lifecycle_and_tags_filter(nc_mcp_client, provisioned_mail_account):
    """Create-or-get a tag, assign it, find the message via ``tags:<id>``, remove it."""
    message_id = await _seeded_message_id(nc_mcp_client, "Tag probe")

    created = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_create_tag", {"display_name": "MCP Integration"}
        )
    )
    tag_id = created["tag"]["id"]
    # Create-or-get: a second call must return the same tag, not a duplicate.
    again = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_create_tag", {"display_name": "MCP Integration"}
        )
    )
    assert again["tag"]["id"] == tag_id

    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_set_tag", {"message_id": message_id, "tag": "MCP Integration"}
        )
    )

    account_id = await _first_account_id(nc_mcp_client)
    mailboxes = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_mailboxes", {"account_id": account_id}
        )
    )["results"]
    inbox = next(m for m in mailboxes if m["name"].upper() == "INBOX")

    tagged = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_messages",
            {
                "mailbox_id": inbox["databaseId"],
                "search_filter": f"tags:{tag_id}",
                "limit": 20,
            },
        )
    )["results"]
    assert message_id in [m["databaseId"] for m in tagged]

    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_remove_tag", {"message_id": message_id, "tag": "MCP Integration"}
        )
    )
    still_tagged = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_messages",
            {
                "mailbox_id": inbox["databaseId"],
                "search_filter": f"tags:{tag_id}",
                "limit": 20,
            },
        )
    )["results"]
    assert message_id not in [m["databaseId"] for m in still_tagged]


async def test_get_message_source_returns_headers(
    nc_mcp_client, provisioned_mail_account
):
    subject = "Source probe"
    message_id = await _seeded_message_id(nc_mcp_client, subject)

    data = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_get_message_source", {"message_id": message_id}
        )
    )
    assert data["source"] is not None
    assert f"Subject: {subject}" in data["source"]


async def _trash_mailbox(nc_client, account_id: int) -> tuple[int, str]:
    """The account's trash mailbox as ``(database id, IMAP name)``."""
    accounts = await nc_client.mail.list_accounts()
    account = next(a for a in accounts if a["id"] == account_id)
    trash_id = account.get("trashMailboxId")
    assert trash_id is not None, f"account has no trash mailbox: {account}"
    mailboxes = await nc_client.mail.get_mailboxes(account_id)
    return trash_id, next(m["name"] for m in mailboxes if m["databaseId"] == trash_id)


def _imap_subject_count(mailbox: str, token: str) -> int:
    """Count undeleted messages whose subject holds ``token``, straight over IMAP."""
    imap = imaplib.IMAP4("localhost", 3143)
    try:
        imap.login(ADMIN_EMAIL, "greenmail-test-pw")
        typ, _ = imap.select(mailbox, readonly=True)
        assert typ == "OK", f"IMAP SELECT {mailbox} failed"
        _, found = imap.search(None, "UNDELETED", "SUBJECT", token)
        return len(found[0].split())
    finally:
        imap.logout()


async def _trash_seeded_message(nc_mcp_client, nc_client, prefix: str):
    """Seed a message, delete it once, and return what the tests check against."""
    token = uuid.uuid4().hex[:8]
    subject = f"{prefix} {token}"
    message_id = await _seeded_message_id(nc_mcp_client, subject)
    account_id = await _first_account_id(nc_mcp_client)
    trash_id, trash_name = await _trash_mailbox(nc_client, account_id)

    deleted = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_delete_message", {"message_id": message_id}
        )
    )
    assert "Trash" in deleted["message"]
    _sync_mail_account(account_id)
    assert _imap_subject_count(trash_name, token) == 1
    assert _imap_subject_count("INBOX", token) == 0
    return message_id, account_id, trash_id, trash_name, token


async def test_delete_message_moves_it_to_trash_and_retry_never_expunges(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """Delete trashes the message; a retry with the same id never expunges it.

    Mail 5.x re-caches the trashed message under a new id, so the retry fails
    at the location lookup. Mail 6.x keeps the id, so the retry finds the
    message in Trash and is refused without ``permanent``. Either way IMAP
    still has it in Trash.
    """
    message_id, account_id, _, trash_name, token = await _trash_seeded_message(
        nc_mcp_client, nc_client, "Delete probe"
    )

    retry = await nc_mcp_client.call_tool(
        "nc_mail_delete_message", {"message_id": message_id}
    )
    assert retry.is_error, "a retry must be an error or a refusal"

    _sync_mail_account(account_id)
    assert _imap_subject_count(trash_name, token) == 1, "retry expunged the message"


async def test_delete_message_in_trash_with_permanent_expunges_it(
    nc_mcp_client, nc_client, provisioned_mail_account
):
    """``permanent=True`` on a message in Trash removes it from Trash over IMAP."""
    _, account_id, trash_id, trash_name, token = await _trash_seeded_message(
        nc_mcp_client, nc_client, "Permanent delete probe"
    )

    # Re-list Trash for the id: on Mail 5.x the trashed copy has a new one.
    in_trash = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_messages", {"mailbox_id": trash_id, "limit": 50}
        )
    )["results"]
    trashed_id = next(m["databaseId"] for m in in_trash if token in m["subject"])

    refused = await nc_mcp_client.call_tool(
        "nc_mail_delete_message", {"message_id": trashed_id}
    )
    assert refused.is_error, "a message in Trash needs permanent=true"
    assert _imap_subject_count(trash_name, token) == 1

    result = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_delete_message", {"message_id": trashed_id, "permanent": True}
        )
    )
    assert "permanently" in result["message"]

    _sync_mail_account(account_id)
    assert _imap_subject_count(trash_name, token) == 0, "message still in Trash"


async def test_move_message_between_mailboxes(nc_mcp_client, provisioned_mail_account):
    """Move a message out of INBOX and confirm it lands in the destination.

    Holds on Mail 5.x (the moved message gets a new id) and 6.x (it keeps its
    id), so it asserts neither that the id changes nor that a retry fails.
    """
    subject = f"Move probe {uuid.uuid4().hex[:8]}"
    message_id = await _seeded_message_id(nc_mcp_client, subject)

    account_id = await _first_account_id(nc_mcp_client)
    mailboxes = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_mailboxes", {"account_id": account_id}
        )
    )["results"]
    inbox = next(m for m in mailboxes if m["name"].upper() == "INBOX")
    # Prefer Archive: moving into Trash would overlap with delete's semantics.
    # provision-greenmail-account.sh creates it, so a missing destination is a
    # provisioning failure worth failing on, not a reason to skip silently.
    destination = next(
        (m for m in mailboxes if "archive" in m.get("specialUse", [])),
        None,
    ) or next((m for m in mailboxes if m["databaseId"] != inbox["databaseId"]), None)
    assert destination is not None, (
        "account has only INBOX — provision-greenmail-account.sh should have "
        "created Trash/Archive"
    )

    _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_move_message",
            {
                "message_id": message_id,
                "destination_mailbox_id": destination["databaseId"],
            },
        )
    )

    _sync_mail_account(account_id)
    # The original id must be gone from INBOX, whether Mail kept it (6.x) or
    # re-cached the message under a new one (5.x).
    remaining = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_messages", {"mailbox_id": inbox["databaseId"], "limit": 50}
        )
    )["results"]
    assert message_id not in [m["databaseId"] for m in remaining]

    moved = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_messages",
            {"mailbox_id": destination["databaseId"], "limit": 50},
        )
    )["results"]
    assert subject in [m["subject"] for m in moved]


async def test_list_messages_in_uncached_nested_subfolder(
    nc_mcp_client, provisioned_mail_account
):
    """GH #1636: listing a subfolder Mail has never synced must not 400.

    Mail background-syncs only INBOX (and ``syncInBackground`` mailboxes), so a
    folder created directly over IMAP is discovered but left *uncached*, and
    Mail's list route rejects it with 400 ``MailboxNotCachedException`` until
    the folder's initial sync runs. The MCP client must run that sync itself.
    """
    parent = f"INBOX.Probe{uuid.uuid4().hex[:8]}"
    folder = f"{parent}.Sub"
    subject = f"Subfolder probe {folder}"
    msg = EmailMessage()
    msg["From"] = "sender@example.org"
    msg["To"] = ADMIN_EMAIL
    msg["Subject"] = subject
    msg.set_content("in a nested folder")
    msg.add_alternative("<p>in a nested folder</p>", subtype="html")

    # GreenMail runs with auth disabled: any password logs in as the address.
    imap = imaplib.IMAP4("localhost", 3143)
    try:
        imap.login(ADMIN_EMAIL, "greenmail-test-pw")
        typ, _ = imap.create(folder)
        assert typ == "OK", f"IMAP CREATE {folder} failed"
        typ, _ = imap.append(folder, None, None, msg.as_bytes())
        assert typ == "OK", f"IMAP APPEND to {folder} failed"
    finally:
        imap.logout()

    try:
        account_id = await _first_account_id(nc_mcp_client)
        # Discovers the new folder but does not cache its messages: the account
        # sync only caches INBOX + syncInBackground mailboxes (Mail 5.x). If a
        # future Mail caches every discovered folder here, this test still
        # passes but no longer exercises the sync-and-retry path.
        _sync_mail_account(account_id, force=True)

        mailboxes = _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_list_mailboxes", {"account_id": account_id}
            )
        )["results"]
        subfolder = next((m for m in mailboxes if m["name"] == folder), None)
        assert subfolder is not None, f"{folder} not discovered in {mailboxes}"

        messages = _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_list_messages",
                {"mailbox_id": subfolder["databaseId"], "limit": 10},
            )
        )["results"]
        assert subject in [m["subject"] for m in messages]
    finally:
        # Don't leave probe folders behind on a persistent GreenMail.
        imap = imaplib.IMAP4("localhost", 3143)
        try:
            imap.login(ADMIN_EMAIL, "greenmail-test-pw")
            imap.delete(folder)
            imap.delete(parent)
        finally:
            imap.logout()


async def test_list_messages_iso_date_bounds(nc_mcp_client, provisioned_mail_account):
    """GH #1876: ISO ``start:``/``end:`` values must not 500.

    Mail binds both as integers against ``sent_at``; the client converts ISO
    dates to Unix seconds before the request goes out.
    """
    message_id = await _seeded_message_id(nc_mcp_client, "Date bound probe")
    account_id = await _first_account_id(nc_mcp_client)
    mailboxes = _tool_payload(
        await nc_mcp_client.call_tool(
            "nc_mail_list_mailboxes", {"account_id": account_id}
        )
    )["results"]
    inbox = next(m for m in mailboxes if m["name"].upper() == "INBOX")
    today = datetime.now(UTC).date()

    async def listed_ids(search_filter: str) -> list[int]:
        results = _tool_payload(
            await nc_mcp_client.call_tool(
                "nc_mail_list_messages",
                {
                    "mailbox_id": inbox["databaseId"],
                    "search_filter": search_filter,
                    "limit": 100,
                },
            )
        )["results"]
        return [m["databaseId"] for m in results]

    window = f"start:{today - timedelta(days=1)} end:{today}"
    assert message_id in await listed_ids(window)
    assert message_id not in await listed_ids(f"end:{today - timedelta(days=2)}")


# Synthetic newsletter-style HTML (Deck card #1618): a layout table wrapping a
# heading, a list, a remote image, a data table with a '|' in a cell, and a
# Gmail-style quoted reply.
_FORMATTED_HTML = """<html><head><style>p{color:#333}</style></head><body>
<table width="100%"><tr><td align="center"><table width="600"><tr><td>
<h1>Quarterly Update</h1>
<p>Hello <b>team</b>, the <i>highlights</i>:</p>
<ul><li><a href="https://example.com/report">Full report</a></li><li>Second point</li></ul>
<img src="https://example.com/banner.png" alt="Banner art">
<table><tr><th>Region</th><th>Total</th></tr>
<tr><td>North | East</td><td>12</td></tr></table>
<div class="gmail_quote"><div>On Monday, Alice wrote:<br></div>
<blockquote class="gmail_quote"><div>First line<br>Second line</div></blockquote></div>
</td></tr></table></td></tr></table>
</body></html>"""


async def test_html_mail_indexes_as_renderable_markdown(
    nc_client, nc_mcp_client, provisioned_mail_account
):
    """The text indexed for an HTML mail keeps its structure as Markdown.

    Goes through the same OCS ``get_message`` call the vector processor uses,
    so the input is the Mail app's real sanitized HTML (image src rewriting,
    attribute stripping) rather than the hand-written fixtures in
    ``tests/unit/vector/test_mail_html.py``.
    """
    from nextcloud_mcp_server.vector.mail_content import build_mail_content

    subject = f"Formatted mail probe {uuid.uuid4().hex[:8]}"
    msg = EmailMessage()
    msg["From"] = "sender@example.org"
    msg["To"] = ADMIN_EMAIL
    msg["Subject"] = subject
    msg.set_content("plain alternative")
    msg.add_alternative(_FORMATTED_HTML, subtype="html")
    with smtplib.SMTP("localhost", 3025, timeout=15) as smtp:
        smtp.send_message(msg)

    listed = await _sync_and_fetch_message(nc_mcp_client, subject)
    message = await nc_client.mail.get_message(int(listed["id"]))
    assert message.get("hasHtmlBody"), message.keys()

    content = build_mail_content(message)
    header, _, body = content.partition("\n\n")
    assert header.splitlines()[0] == subject
    assert "From: sender@example.org" in header.splitlines()

    assert "# Quarterly Update" in body
    assert "**team**" in body
    assert "*highlights*" in body
    assert "- [Full report](https://example.com/report)" in body
    assert "[image: Banner art]" in body
    assert "![" not in body
    assert "| Region | Total |" in body
    assert "| North \\| East | 12 |" in body
    assert "> First line" in body
    assert "> Second line" in body
    assert "color:#333" not in body
