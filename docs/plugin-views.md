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
`plugins/example` is the smallest complete plugin with a page.

## Tools the model calls too: `opens_view=False`

An `app_tool` is bound to its view: a host opens the view each time the model
calls it. For a tool the model calls for its answer alone, which the page also
calls, that view is noise. Declare it with `opens_view=False`:

```python
@app_tool(URI, "example.read", effect="read", opens_view=False, title="Example Ping")
async def example_ping() -> PingResponse: ...
```

The tool is then published without `_meta.ui.resourceUri` and with
`_meta["nextcloud-mcp/views"]`, which names the views that may call it. The
model's call opens nothing, and the page calls it as before. Scopes, `effect`
and the elicitation rule for `in_place` work as for a bound tool, and the tool's
scopes join the view's scopes union.

- `view` may be a tuple of your own view URIs, for a tool several pages call.
  Naming a core view or another plugin's fails at startup, as adding a tool to
  one does.
- It can't be a launch tool (`launch=`), an `approval=True` tool, or an
  app-only one (`visibility=["app"]`): those stay bound.
- Keep a call bound (the default) when the page can't work without it.

**Older hosts.** Astrolabe releases that predate `nextcloud-mcp/views` let a
page call only the tools bound to it. They refuse a call to a marked tool, and
the page sees a rejected `tools/call` (`Tool '<name>' is not available to this
app`, HTTP 403). The page's bound tools and its launch still work, and the
model can still call the marked tool from the chat. Handle the refusal as any
rejected call: show a message, or hide what needs the tool. The Astrolabe
release that reads the marker is named in Astrolabe's CHANGELOG (Deck card
#2422). The MCP Apps spec lets a view call any `"app"`-visible tool of its
server; that claude.ai and Le Chat do so is checked after deployment, since
their source isn't public.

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

### Changes a person must decide: `person=True`

The token proves that the page was shown the changes, not that anybody looked
at them: a model driving an MCP client can call the prepare tool and then the
apply tool on its own. For a change a person must decide, such as submitting
answers from the decision inbox, declare the apply tool with `person=True`
as well (ADR-047):

```python
@app_tool(
    URI,
    "example.write",
    effect="in_place",
    approval=True,
    person=True,
    visibility=["app"],
    title="Example Apply Greeting",
)
async def example_apply_greeting(ctx: Context, greeting: str, approval: str): ...
```

- The prepare tool must pass a `summary` to `mint_approval`: one line of plain
  text, 1 to 200 characters, that says what the change is ("Rename 2 files").
  Write it from what the tool computed, never from arguments the client sent.
  `mint_approval` raises `ValueError` for a summary outside those limits, and a
  `person=True` tool refuses a token minted without one.
- The tool is published with `_meta["nextcloud-mcp/person"]: true`. When the
  page calls it, Astrolabe's host page fetches the summary from the server and
  shows it in its own dialog, outside the page. Only when the person accepts
  does Astrolabe record a confirmation, which the server consumes before the
  tool runs.
- So such a tool works **only through the Astrolabe host page**. Any other
  client, whatever capabilities it declares and whatever token it holds, is
  refused, and so is every call when the server has no OIDC client
  credentials to reach Astrolabe with.
- Only the summary is vouched for by the server. The details of the change
  are still drawn by your page, so keep the summary specific.

The example plugin's greeting tools (`plugins/example`) show both steps.
Ordinary approvals, without `person=True`, are unchanged.
