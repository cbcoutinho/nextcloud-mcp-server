import { test, expect } from 'sunpeak/test';
import { offline } from './helpers';

// The example plugin (built into the compose mcp service through PLUGINS) and a
// view-callable tool: example_ping is published without _meta.ui.resourceUri and
// with nextcloud-mcp/views naming the page that calls it (ADR-043 §4). The simulated
// host has no model, so only the page's call is covered here.
const VIEW = 'ui://example/home.html';

let unexpected: string[] = [];
test.beforeEach(async ({ inspector }) => {
  unexpected = await offline(inspector.page);
});
test.afterEach(() => {
  expect(unexpected, 'requests left localhost').toEqual([]);
});

test('example_ping names the page and does not open it', async ({ mcp }) => {
  const tools = await mcp.listTools();
  const ping = tools.find((t) => t.name === 'example_ping');
  expect(ping, 'example_ping missing: is the example plugin built in and enabled?').toBeTruthy();
  const meta = (ping!._meta ?? {}) as Record<string, any>;
  expect(meta.ui?.resourceUri).toBeUndefined();
  expect(meta['nextcloud-mcp/views']).toEqual([VIEW]);
  expect(meta['nextcloud-mcp/scopes']).toEqual(['example.read']);
  const home = tools.find((t) => t.name === 'example_home');
  expect((home?._meta as any)?.ui?.resourceUri).toBe(VIEW);
});

test('the page opened by example_home calls example_ping and shows its reply', async ({ inspector }) => {
  const result = await inspector.renderTool('example_home', {});
  expect(result).not.toBeError();
  const app = result.app();
  await expect(app.locator('#message')).toHaveText('The example plugin is installed and enabled.');
  await app.locator('#ping').click();
  await expect(app.locator('#reply')).toHaveText('Reply: pong');
});
