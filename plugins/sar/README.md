# nextcloud-mcp-sar

Subject access requests for [nextcloud-mcp-server](../../README.md) (ADR-040):
cases, searching the index for a person's documents, and exporting a redacted
archive. Tools `sar_case_*`, scopes `sar.read` and `sar.write`, REST routes
under `/api/v1/sar/`.

Off until `SAR_ENABLED=true`, which also needs semantic search and
`EMBEDDING_GATEWAY_URL` (names are detected through its `/v1/ner`).

The published image includes it (built with `PLUGINS="sar"`). Into an image you
build: `docker build --build-arg PLUGINS="sar" .`. Locally:
`uv sync --group plugin-sar`.
