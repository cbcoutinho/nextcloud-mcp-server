// Shared MCP App bridge, View side (ADR-043 §8): JSON-RPC 2.0 over postMessage to the host,
// the ui/initialize handshake, and dispatch of the host's notifications to the view.
// Hand-rolled on purpose, so views need no bundling step. A view references it as
// a script tag with src "../_shared/bridge.js"; the server inlines it at serve time
// (apps.inline_shared), and the relative src still works with the file opened on its own.
// Its one global is mcpBridge; a view must not declare that name itself.
const mcpBridge = (() => {
  "use strict";
  let nextId = 1;
  const pending = new Map();
  let handlers = {};
  const post = (msg) => window.parent.postMessage(msg, "*");

  function request(method, params) {
    const id = nextId++;
    post({ jsonrpc: "2.0", id, method, params });
    return new Promise((resolve, reject) => pending.set(id, { resolve, reject }));
  }
  const notify = (method, params) => post({ jsonrpc: "2.0", method, params });

  // A tool result with isError throws; err.result keeps it (e.g. structuredContent.conflict).
  async function callTool(name, args) {
    const r = await request("tools/call", { name, arguments: args });
    if (r && r.isError) {
      const msg = (r.content || []).filter((c) => c.type === "text").map((c) => c.text).join(" ");
      const err = new Error(msg || name + " failed");
      err.result = r;
      throw err;
    }
    return r;
  }

  window.addEventListener("message", (e) => {
    if (e.source !== window.parent) return;
    const m = e.data;
    if (!m || m.jsonrpc !== "2.0") return;
    if (m.id != null && !m.method) {                      // response to one of ours
      const p = pending.get(m.id);
      if (!p) return;
      pending.delete(m.id);
      m.error ? p.reject(new Error(m.error.message || "Host error")) : p.resolve(m.result);
      return;
    }
    if (m.method === "ui/resource-teardown" || m.method === "ping") {
      post({ jsonrpc: "2.0", id: m.id, result: {} });
      return;
    }
    handlers[m.method]?.(m.params || {});
  });

  // handlers: { "<notification method>": (params) => … }. ready(init) runs before the view
  // reports initialized, so it can apply the host context first. Resolves to the init result.
  async function connect(appInfo, appCapabilities, on, ready) {
    handlers = on;
    const init = (await request("ui/initialize", {
      protocolVersion: "2026-01-26", appInfo, appCapabilities,
    })) || {};
    ready?.(init);
    notify("ui/notifications/initialized", {});
    return init;
  }

  return { request, notify, callTool, connect };
})();
