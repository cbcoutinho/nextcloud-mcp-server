import { readFileSync } from 'node:fs';
import { test, expect, type Page } from '@playwright/test';

// apps/_shared/markdown.js on its own, in a blank page: no MCP server, no host.
// The views' e2e tests cover it in place; these pin each block type and the safety rules.
const SRC = readFileSync(new URL('../../nextcloud_mcp_server/apps/_shared/markdown.js', import.meta.url), 'utf8');

async function render(page: Page, md: string, opts: { links?: boolean; mark?: { start: number; end: number } } = {}) {
  await page.setContent('<div id="h"></div>');
  await page.addScriptTag({ content: SRC });
  return page.evaluate(([md, opts]) => {
    const h = document.getElementById('h')!;
    const clicked: string[] = [];
    // @ts-expect-error mdRender is the script's global
    const box = mdRender.render(h, md, { mark: opts.mark, onLink: opts.links ? (u: string) => clicked.push(u) : null });
    h.querySelector('a')?.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    return { html: h.innerHTML, mark: box ? box.textContent : null, clicked };
  }, [md, opts] as const);
}

test('block types', async ({ page }) => {
  const { html } = await render(page, [
    '# One ##', '', '> quoted *em*', '', '1. a', '2. b', '', '7) seven', '', '***', '',
    '```', 'x < y', '```', '', 'para one', 'line two',
  ].join('\n'));
  expect(html).toBe(
    '<h1>One</h1><blockquote><p>quoted <em>em</em></p></blockquote><ol><li>a</li><li>b</li></ol>' +
    '<ol start="7"><li>seven</li></ol><hr><pre><code>x &lt; y</code></pre><p>para one<br>line two</p>',
  );
});

test('inline: nesting, code, strike, images', async ({ page }) => {
  const { html } = await render(page, '**bold *and em* too** `a*b*c` ~~gone~~ __strong__ ![logo](cid:1) ![](x)');
  expect(html).toBe(
    '<p><strong>bold <em>and em</em> too</strong> <code>a*b*c</code> <del>gone</del> <strong>strong</strong> ' +
    '<em class="img">logo</em> <em class="img">image</em></p>',
  );
});

test('a year opening a line is not a list, and snake_case stays text', async ({ page }) => {
  const { html } = await render(page, '2024. We shipped snake_case_name.');
  expect(html).toBe('<p>2024. We shipped snake_case_name.</p>');
});

test('markup in the text stays text', async ({ page }) => {
  const { html } = await render(page, '<img src=x onerror="document.title=1"> <script>x()</script>');
  expect(html).toBe('<p>&lt;img src=x onerror="document.title=1"&gt; &lt;script&gt;x()&lt;/script&gt;</p>');
  expect(await page.title()).toBe('');
});

test('links: safe schemes only, and only with onLink', async ({ page }) => {
  const plain = await render(page, '[site](https://example.com)');
  expect(plain.html).toBe('<p><span title="https://example.com">site</span></p>');
  const live = await render(page, '[site](https://example.com) <mailto:a@b.c>', { links: true });
  expect(live.html).toContain('<a href="https://example.com"');
  expect(live.html).toContain('<a href="mailto:a@b.c"');
  expect(live.clicked).toEqual(['https://example.com']);
  const js = await render(page, '[x](javascript:alert(1))', { links: true });
  expect(js.html).not.toContain('<a');
});

test('the mark widens to whole lines; offsets count code points', async ({ page }) => {
  const md = 'intro 🍎\nthe marked line\noutro';
  const start = Array.from(md).indexOf('m');
  const { mark } = await render(page, md, { mark: { start, end: start + 6 } });
  expect(mark).toBe('the marked line');
  const none = await render(page, md, { mark: { start: 5, end: 999 } });
  expect(none.mark).toBeNull();
});

test('deep quote nesting stops at 8 levels instead of overflowing the stack', async ({ page }) => {
  const { html } = await render(page, '>'.repeat(50_000) + ' x');
  expect((html.match(/<blockquote>/g) || []).length).toBe(8);
});

test('a very long line renders as plain text, quickly', async ({ page }) => {
  const line = '**a '.repeat(20_000);
  const t0 = Date.now();
  const { html } = await render(page, line);
  expect(Date.now() - t0).toBeLessThan(5_000);
  expect(html.startsWith('<p>**a **a')).toBe(true);
});
