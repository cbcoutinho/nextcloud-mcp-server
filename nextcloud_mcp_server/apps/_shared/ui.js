// What plugin pages share: the host's look, and the host's own dialogs.
// Load after bridge.js. Its one global is mcpUi.
//
// A host that draws Nextcloud dialogs says so in its initialize result, under
// hostCapabilities.experimental["nextcloud-mcp/ui"]: { pickFiles, openFile,
// notify }. Ours, not in the MCP Apps spec, so every use has a fallback:
// check can(…) and draw your own when it is false.
const mcpUi = (() => {
  "use strict";
  const KEY = "nextcloud-mcp/ui";
  let offered = {};
  const can = (what) => Boolean(offered[what]);
  const ask = (what, params) => mcpBridge.request(`${KEY}/${what}`, params);

  function applyContext(ctx) {
    const root = document.documentElement;
    if (ctx.theme) root.classList.toggle("dark", ctx.theme === "dark");
    for (const [name, value] of Object.entries({ ...ctx.styles?.variables, ...ctx["nextcloud-mcp/styles"] })) {
      if (name.startsWith("--") && typeof value === "string") root.style.setProperty(name, value);
    }
  }
  function applyInit(init) {
    offered = init.hostCapabilities?.experimental?.[KEY] || {};
    applyContext(init.hostContext || {});
  }

  // h("p", { class: "x", onclick }, "text", child…): text is always text, never HTML.
  function h(tag, attrs = {}, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v == null || v === false) continue;
      if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "value" || k === "checked") el[k] = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    el.append(...kids.flat(3).filter((x) => x != null && x !== false));
    return el;
  }

  let timer = null;
  function say(text, error = false) {
    if (can("notify")) { ask("notify", { text, error }).catch((e) => console.warn(e)); return; }
    let s = document.getElementById("ui-status");
    if (!s) { s = h("div", { id: "ui-status", role: "status" }); document.body.append(s); }
    s.textContent = text;
    s.className = error ? "error" : "";
    s.hidden = false;
    clearTimeout(timer);
    timer = setTimeout(() => { s.hidden = true; }, error ? 9000 : 3500);
  }

  // The server prefixes a refusal with the tool's name, which means nothing here.
  const reason = (message) => String(message).replace(/^Error executing tool \w+: /, "");

  // [{ path, name, file_id, folder }], or [] when the user cancels.
  // choose: "files" | "folders" | "folder" (one that can be written to).
  const pickFiles = async (title, choose) => (await ask("pickFiles", { title, choose })).files;
  const openFile = (file_id, name) => ask("openFile", { file_id, name });

  // Tell the host how tall the page is, for a part embedded in a native page.
  // The body, not the document: that is never shorter than the frame.
  function reportHeight() {
    new ResizeObserver(() => mcpBridge.notify("ui/notifications/size-changed", { height: Math.ceil(document.body.getBoundingClientRect().height) })).observe(document.body);
  }

  return { can, applyInit, applyContext, h, say, reason, pickFiles, openFile, reportHeight };
})();
