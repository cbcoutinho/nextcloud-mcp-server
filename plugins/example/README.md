# nextcloud-mcp-example

A minimal [nextcloud-mcp-server](../../README.md) plugin (ADR-044). It adds one
tool, `example_ping`, behind the `example.read` scope, and only when
`EXAMPLE_PLUGIN_ENABLED=true`: an installed plugin that isn't turned on is not an
error, it is just unavailable.

Install it into an image with `docker build --build-arg PLUGINS="example" .`
(see `docs/installation.md`), or locally with
`uv sync --group plugin-example`.
