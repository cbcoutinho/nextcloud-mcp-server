# Subject access requests

Find the documents that mention a person, review them, and export one archive in
which everyone else is redacted. Design: [ADR-040](ADR-040-sar-redacted-export.md).

> **This feature moves out of the public image in a later release.** The SAR
> plugin, with its "Redact" action on PDFs, is included for now, and the release
> that removes it will say so under *Breaking changes*.

## Turn it on

Set `SAR_ENABLED=true`. It needs semantic search and `EMBEDDING_GATEWAY_URL`
(names are detected through the gateway's `/v1/ner`), and the server refuses to
start without them. See [configuration.md](configuration.md).

Users need the `sar.read` and `sar.write` scopes. The OIDC client of a host such
as Astrolabe must allow both, or Nextcloud leaves them out of its tokens and the
page does not appear.

In Astrolabe, the page is in the navigation as **Subject access requests**. It
needs an Astrolabe release later than 0.61.0. In any other MCP client, use the
`sar_request_*` tools, or the page where the client shows MCP Apps.

## Work through a request

1. **Create it.** Give it a name and list every name, email address and other
   identifier of the person. Those are kept; all others are redacted. Choose
   where the archives are saved, or keep `/Subject access requests/<name>/`.
2. **Collect documents** from a search, a folder or the file picker. Every search
   is logged, including those that found nothing.
3. **Send for review.** Remove what does not belong, and say why a document is
   included.
4. **Redact and export.** The request is locked while this runs. You can leave the
   page or cancel. Each export is a new version and earlier ones stay.
5. **Check the archive yourself** (see the limits below). If something is wrong,
   reopen the request and export again.
6. **Mark as disclosed** once you sent it. This is final, and is refused while a
   document failed in the last export.

You can share a request with users and groups, to view or to edit. The output
folder is shared with them too. Someone who exports a shared request needs access
to its documents: those they cannot read are reported as failed.

## What is in the archive

- `documents/`: the redacted documents. A PDF keeps its layout, with the hidden
  text removed and not only covered. Other documents are exported as text.
- `index.pdf`: what is included and why.
- `searches.pdf`: the searches that were run.

## Limits: check every archive before you send it

- **Dates of birth and student or staff numbers are not detected.** Names, email
  addresses, phone numbers and postal addresses are, but detection can miss some.
- **The context stays readable.** "The head of year, ███, said…" can still
  identify someone.
- **A black box is as wide as the text it replaces**, which hints at its length.
- **Photos, signatures and handwriting** are not recognised.
- A request holds up to 10,000 documents.

## Upgrading from `sar_case_*`

The `sar_case_*` tools and `/api/v1/sar/*` were replaced by `sar_request_*`.
Cases made before that are not shown or moved. Their archives stay in Nextcloud
until you delete them.

`GET /api/v1/status` now always reports `sar_available: false`, which hides the
SAR page built into Astrolabe 0.61.0 and earlier.
