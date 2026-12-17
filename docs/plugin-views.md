# Building a page for a plugin

A plugin's UI is its own MCP App view, in the host's style, using the host's
dialogs where it offers them. That is the standard, and it works in every MCP
client that shows MCP Apps. The plugin platform is
[ADR-044](ADR-044-plugin-platform.md), and the rules for views are in
[ADR-043](ADR-043-mcp-apps-generalisation.md). `plugins/sar` is a full example:
`requests_view.py` and `requests_view.html`.

A host may draw a page itself for a plugin that needs more than a view can give.
Don't start there: the page then ships with the host and has to be kept in step.

## Register the view

```python
from nextcloud_mcp_server.plugin_api import app_tool, inline_shared, register_view

URI = register_view(
    "ui://example/home.html",
    lambda: inline_shared(VIEW_FILE.read_text()),
    title="Example",
)


@app_tool(
    URI,
    "example.read",
    effect="read",
    title="Example",
    launch={"placement": "navigation", "label": "Example", "icon": "puzzle-outline"},
)
async def example_home(ctx: Context) -> ExampleHomeResponse: ...
```

`launch` puts the page in the host's navigation. The tools the page calls are
`app_tool`s of the same view. `effect` is `read`, `copy` (writes a new file),
`record` (changes the plugin's own data) or `in_place` (changes existing files).

## Style and dialogs

```html
<link rel="stylesheet" href="../_shared/ui.css">
<script src="../_shared/bridge.js"></script>
<script src="../_shared/ui.js"></script>
```

`inline_shared` puts these files into the page. `ui.css` takes its colours, font
and corners from the host, which in Nextcloud is the user's theme, and has neutral
fallbacks. Use its classes and variables rather than your own colours.

`ui.js` adds `mcpUi`. Pass `mcpUi.applyInit` and `mcpUi.applyContext` to
`mcpBridge.connect`, as the SAR page does.

| Call | Does | When the host doesn't offer it |
|---|---|---|
| `mcpUi.say(text, error)` | Shows a message | Draws its own |
| `mcpUi.pickFiles(title, choose)` | File picker; `choose` is `files`, `folders` or `folder` | Show a path field |
| `mcpUi.openFile(id, name)` | Opens a file in the host | Show the name as text |
| `mcpUi.h(tag, attrs, …)` | Builds an element; text is never read as HTML | — |

Check `mcpUi.can("pickFiles")` or `mcpUi.can("openFile")` first, and give the page
a way to work without them.

A host that draws these dialogs says so in its `initialize` result, under
`hostCapabilities.experimental["nextcloud-mcp/ui"]`, and answers the requests
`nextcloud-mcp/ui/pickFiles`, `…/openFile` and `…/notify`.

## Changing existing files

An `in_place` tool with `approval=True` runs only with a single-use token for
exactly the changes the page showed. `mint_approval` creates one.
