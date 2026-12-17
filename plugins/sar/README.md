# nextcloud-mcp-sar

Subject access requests for [nextcloud-mcp-server](../../README.md) (ADR-040):
collect a person's documents, review them, export a redacted archive and record
its disclosure. Tools `sar_request_*` and their page `ui://sar/requests.html`,
scopes `sar.read` and `sar.write`.

A request is kept in the server's database and belongs to the user who made it.
They can share it with users and groups, as viewers or editors; its archives are
in `/Subject access requests/<name>/` in their files, shared with the same
people.

Off until `SAR_ENABLED=true`, which also needs semantic search and
`EMBEDDING_GATEWAY_URL` (names are detected through its `/v1/ner`).

The published image includes it (built with `PLUGINS="sar"`). Into an image you
build: `docker build --build-arg PLUGINS="sar" .`. Locally:
`uv sync --group plugin-sar`.

How to use it, and what redaction misses:
[docs/subject-access-requests.md](../../docs/subject-access-requests.md).
