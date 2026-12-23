# nextcloud-mcp-example

A minimal [nextcloud-mcp-server](../../README.md) plugin (ADR-044), and the
starting point for writing one. It adds a page, `ui://example/home.html`, behind
the `example.read` scope, and only when `EXAMPLE_PLUGIN_ENABLED=true`: an
installed plugin that isn't turned on is not an error, it is just unavailable.

- `example_home` opens the page, from the host's navigation.
- `example_ping` answers "pong". The page calls it, and so can the model. It is
  declared with `opens_view=False`, so a model call does not open the page
  (see `docs/plugin-views.md`).

Install it into an image with `docker build --build-arg PLUGINS="example" .`
(see `docs/installation.md`), or locally with
`uv sync --group plugin-example`.
