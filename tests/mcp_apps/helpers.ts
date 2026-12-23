import { expect, type Page } from '@playwright/test';

type Mcp = {
  callTool(name: string, input?: Record<string, unknown>): Promise<{
    content?: Array<{ type: string; text?: string }>;
    structuredContent?: any;
    isError?: boolean;
  }>;
};

/** File id of a file in the admin's root, looked up through MCP (ids differ per install). */
export async function fileId(mcp: Mcp, name: string): Promise<number> {
  const r = await mcp.callTool('nc_webdav_list_directory', { path: '' });
  const f = r.structuredContent?.files?.find((x: any) => x.name === name);
  expect(f, `${name} not in the admin's files (fresh Nextcloud install expected)`).toBeTruthy();
  expect(typeof f.file_id, `${name} listed without a numeric file_id`).toBe('number');
  return f.file_id;
}

/** Tag a file for indexing and wait until open_document reports indexed chunks. */
export async function indexed(mcp: Mcp, name: string, timeout = 180_000): Promise<number> {
  const id = await fileId(mcp, name);
  const tagged = await mcp.callTool('nc_webdav_tag_file', { path: name, tag: 'vector-index' });
  expect(tagged.isError, `tagging ${name} failed: ${tagged.content?.[0]?.text ?? ''}`).toBeFalsy();
  await expect
    .poll(
      async () => {
        const r = await mcp.callTool('open_document', { file_id: id });
        const text = r.content?.[0]?.text ?? '';
        // Fail fast on an error rather than polling it as "not indexed yet".
        expect(r.isError, `open_document failed: ${text}`).toBeFalsy();
        // Positive evidence only: a changed wording must not read as "indexed".
        return /\b[1-9]\d* indexed chunks?\b/.test(text) ? 1 : 0;
      },
      { timeout, intervals: [5_000], message: `${name} never got indexed` },
    )
    .toBe(1);
  return id;
}

/** Fail on any request leaving localhost; the simulated Claude host's fonts are expected and aborted. */
export async function offline(page: Page): Promise<string[]> {
  const unexpected: string[] = [];
  await page.context().route(/^https?:\/\/(?!localhost[:/]|127\.0\.0\.1[:/])/, (route) => {
    const url = route.request().url();
    if (!url.startsWith('https://assets-proxy.anthropic.com/')) unexpected.push(url);
    return route.abort();
  });
  return unexpected;
}
