import { test, expect } from 'sunpeak/test';

test('server lists the document viewer launch tool', async ({ mcp }) => {
  const tools = await mcp.listTools();
  const open = tools.find((t) => t.name === 'open_document');
  expect(open, 'open_document missing: is vector sync enabled?').toBeTruthy();
  expect((open!._meta as any)?.ui?.resourceUri).toBe('ui://nextcloud-mcp/document-viewer.html');
});
