import { test, expect } from 'sunpeak/test';

test('server lists the document viewer launch tool', async ({ mcp }) => {
  const tools = await mcp.listTools();
  const open = tools.find((t) => t.name === 'open_document');
  expect(open, 'open_document missing: is vector sync enabled?').toBeTruthy();
  expect((open!._meta as any)?.ui?.resourceUri).toBe('ui://nextcloud-mcp/document-viewer.html');
});

// ADR-043 §4: a host checks view freshness from tools/list, so the version on the
// launch tool must equal the one on the view; effect tells a host what a tool writes.
test('the launch tool carries the view version and its effect', async ({ mcp }) => {
  const open = (await mcp.listTools()).find((t) => t.name === 'open_document');
  const meta = open?._meta as Record<string, unknown> | undefined;
  expect(meta?.['nextcloud-mcp/effect']).toBe('read');
  const version = meta?.['nextcloud-mcp/version'];
  expect(version).toMatch(/^[0-9a-f]{16}$/);
  // The fixture's readResource returns only the text; resources/list carries _meta.
  const view = (await mcp.listResources()).find((r) => r.uri === 'ui://nextcloud-mcp/document-viewer.html');
  expect((view?._meta as Record<string, unknown> | undefined)?.['nextcloud-mcp/version']).toBe(version);
});
