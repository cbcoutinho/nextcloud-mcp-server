import { readFileSync } from 'node:fs';
import { test, expect } from 'sunpeak/test';
import { fileId, indexed, offline } from './helpers';

const PDF = 'Reasons to use Nextcloud.pdf'; // ~1 MB, ships with every Nextcloud install
const BIG_PDF = 'Nextcloud Manual.pdf'; // ~27 MB, above the viewer's 25 MB MAX_BYTES
const TEXT = 'Readme.md';
const IMAGE = 'Nextcloud.png';

test.describe.configure({ timeout: 240_000 });

// Every test runs behind the offline guard and fails on any request it didn't expect.
let unexpected: string[] = [];
test.beforeEach(async ({ inspector }) => {
  unexpected = await offline(inspector.page);
});
test.afterEach(() => {
  expect(unexpected, 'requests left localhost').toEqual([]);
});

test('an indexed PDF renders pages', async ({ mcp, inspector }) => {
  const id = await indexed(mcp, PDF);
  const result = await inspector.renderTool('open_document', { file_id: id });
  expect(result).not.toBeError();
  const app = result.app();
  await expect(app.locator('#title')).toHaveText(PDF);
  await expect(app.locator('canvas').first()).toBeVisible({ timeout: 30_000 });
});

// ADR-043 §5: search results and citation links carry only a chunk's offsets.
// The server resolves them to the chunk; offsets matching no chunk give null.
test('open_document focuses a chunk given by its offsets', async ({ mcp, inspector }) => {
  const id = await indexed(mcp, PDF);
  type Chunk = { index: number; start: number; end: number; bboxes: unknown[] };
  const open = async (args: object) => {
    const r = await mcp.callTool('open_document', { file_id: id, ...args });
    expect(r.isError).toBeFalsy();
    return r.structuredContent as { focus_chunk: number | null; chunks: Chunk[] };
  };
  const outlined = (await open({})).chunks.filter((c) => c.bboxes.length);
  expect(outlined.length, 'the indexed PDF has chunks with outlines').toBeGreaterThan(0);
  const target = outlined.at(-1)!;
  const { start, end } = target;
  expect((await open({ chunk_start: start, chunk_end: end })).focus_chunk).toBe(target.index);
  expect((await open({ chunk_start: start, chunk_end: end + 1 })).focus_chunk).toBeNull();
  const app = (await inspector.renderTool('open_document', { file_id: id, chunk_start: start, chunk_end: end })).app();
  await expect(app.locator(`rect.chunk.focus[data-chunk="${target.index}"]`).first()).toBeAttached({ timeout: 30_000 });
});

// ADR-043 §5: the passage list is paged. The bundled PDF fits one page, so the
// page tool must return the same chunks with no next cursor.
test('read_document_chunks pages the same chunks open_document lists', async ({ mcp }) => {
  const id = await indexed(mcp, PDF);
  const open = await mcp.callTool('open_document', { file_id: id });
  const sc = open.structuredContent as { chunks: { index: number }[]; chunk_page: unknown };
  expect(sc.chunk_page).toEqual({ start: 0, next: null });
  const page = await mcp.callTool('read_document_chunks', { file_id: id, cursor: 0 });
  expect(page.isError).toBeFalsy();
  const pc = page.structuredContent as { chunks: { index: number }[]; next_cursor: number | null };
  expect(pc.chunks.map((c) => c.index)).toEqual(sc.chunks.map((c) => c.index));
  expect(pc.next_cursor).toBeNull();
});

// ADR-043 §2: indexing is opt-in by tag, so an untagged copy has no chunks.
// The viewer still renders its pages; it just has no passage UI.
test('an unindexed PDF renders pages without passages', async ({ mcp, inspector }) => {
  const copy = 'Unindexed viewer copy.pdf';
  const c = await mcp.callTool('nc_webdav_copy_resource', { source_path: PDF, destination_path: copy, overwrite: true });
  expect(c.isError).toBeFalsy();
  try {
    const id = await fileId(mcp, copy);
    const result = await inspector.renderTool('open_document', { file_id: id });
    expect(result).not.toBeError();
    const app = result.app();
    await expect(app.locator('canvas').first()).toBeVisible({ timeout: 30_000 });
    await expect(app.locator('[data-tab="passages"]')).toBeHidden();
  } finally {
    await mcp.callTool('nc_webdav_delete_resource', { path: copy });
  }
});

// ADR-043 §5: text files get a text mode, read in pages by read_document_text.
test('a text file renders as text, with no redact controls', async ({ mcp, inspector }) => {
  const id = await fileId(mcp, TEXT);
  const open = await mcp.callTool('open_document', { file_id: id });
  const sc = open.structuredContent as { mode: string; etag: string };
  expect(sc.mode).toBe('text');
  type Page = { offset: number; length: number; size: number; text: string };
  const first = (await mcp.callTool('read_document_text', { file_id: id, offset: 0, window: 10, etag: sc.etag }))
    .structuredContent as Page;
  expect(first.length).toBe(10);
  const rest = (await mcp.callTool('read_document_text', { file_id: id, offset: 10, etag: sc.etag }))
    .structuredContent as Page;
  expect(first.length + rest.length).toBe(first.size);
  const stale = await mcp.callTool('read_document_text', { file_id: id, etag: '"stale-etag"' });
  expect(stale.structuredContent).toEqual({ conflict: true, etag: sc.etag });

  const app = (await inspector.renderTool('open_document', { file_id: id })).app();
  await expect(app.locator('pre.text')).toHaveText(first.text + rest.text, { timeout: 30_000 });
  await expect(app.locator('#tools [data-tool="redact"]')).toBeHidden();
});

// A file with no page preview (.docx here, .msg in the field) shows its indexed text in
// the main pane, as the retired chunk viewer did, rather than only in the drawer.
test('a file without a page preview shows its indexed passages', async ({ mcp, inspector }) => {
  const name = 'Viewer passages fixture.docx';
  const content = readFileSync(new URL('./fixtures/passages.docx', import.meta.url)).toString('base64');
  const w = await mcp.callTool('nc_webdav_write_file', {
    path: name,
    content,
    content_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64',
  });
  expect(w.isError, w.content?.[0]?.text).toBeFalsy();
  try {
    const id = await indexed(mcp, name);
    const open = await mcp.callTool('open_document', { file_id: id });
    expect((open.structuredContent as { mode: string | null }).mode).toBeNull();
    const app = (await inspector.renderTool('open_document', { file_id: id })).app();
    await expect(app.locator('.passages section').first()).toBeVisible({ timeout: 30_000 });
    await expect(app.locator('.passages')).toContainText('The quarterly harvest report lists apples and pears.');
    await expect(app.locator('.passages')).toContainText('Showing the indexed text.');
    await expect(app.locator('#tools [data-tool="redact"]')).toBeHidden();
    // A click selects the passage, as in the drawer's list.
    await app.locator('.passages section').first().click();
    await expect(app.locator('.passages section.sel')).toHaveCount(1);
  } finally {
    await mcp.callTool('nc_webdav_delete_resource', { path: name });
  }
});

// ADR-043 §3, §6: the launch result says what the user may do and links to the
// original; a host advertising openLinks gets the link button.
test('the launch result carries can.save and a deep link the view offers', async ({ mcp, inspector }) => {
  const id = await fileId(mcp, TEXT);
  const r = await mcp.callTool('open_document', { file_id: id });
  expect(r.isError).toBeFalsy();
  const sc = r.structuredContent as { can?: unknown; deep_link?: string } | undefined;
  expect(sc?.can).toEqual({ save: true }); // single-user: Nextcloud enforces ACLs
  expect(sc?.deep_link).toMatch(new RegExp(`/index\\.php/f/${id}$`));
  const app = (await inspector.renderTool('open_document', { file_id: id })).app();
  await expect(app.locator('#openLink')).toBeVisible({ timeout: 30_000 });
});

// The index's chunk offsets point into the file's text, so the view marks a
// passage by them: the marked text is the chunk's own text.
test('text mode marks the focused passage by its offsets', async ({ mcp, inspector }) => {
  const id = await indexed(mcp, TEXT);
  const open = await mcp.callTool('open_document', { file_id: id });
  const chunks = (open.structuredContent as { chunks: { index: number; text: string }[] }).chunks;
  const target = chunks.at(-1)!;
  const app = (await inspector.renderTool('open_document', { file_id: id, chunk_index: target.index })).app();
  const mark = app.locator(`pre.text mark[data-chunk="${target.index}"]`);
  await expect(mark).toBeAttached({ timeout: 30_000 });
  const marked = (await mark.textContent()) ?? '';
  expect(marked.replace(/\s+/g, ' ').trim()).toContain(target.text.replace(/\s+/g, ' ').trim().slice(0, 40));
});

// ADR-043 §5: images render from the paged byte reads as a blob URL.
test('an image renders from the paged byte reads', async ({ mcp, inspector }) => {
  const id = await fileId(mcp, IMAGE);
  const app = (await inspector.renderTool('open_document', { file_id: id })).app();
  const img = app.locator('img.image');
  await expect(img).toBeVisible({ timeout: 30_000 });
  await expect(img).toHaveAttribute('src', /^blob:/);
  expect(await img.evaluate((el) => (el as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
});

test('apply_changes refuses a stale etag', async ({ mcp }) => {
  const id = await fileId(mcp, PDF);
  const r = await mcp.callTool('apply_changes', {
    file_id: id,
    etag: '"stale-etag"',
    changes: [{ kind: 'redact', page: 1, bbox: [0, 0, 10, 10] }],
  });
  expect(r.isError).toBe(true);
  expect(r.content?.[0]?.text ?? '').toMatch(/conflict: file changed/i);
  expect(r.structuredContent).toMatchObject({ conflict: true });
});

// ADR-043 §5: paged reads are etag-guarded, and a conflict is told apart by
// structuredContent.conflict so the view can reload instead of failing.
test('read_document_bytes pages the file and refuses a stale etag', async ({ mcp }) => {
  const id = await fileId(mcp, PDF);
  type Page = { offset: number; length: number; size: number; etag: string };
  const first = await mcp.callTool('read_document_bytes', { file_id: id, offset: 0, length: 1024 });
  expect(first.isError).toBeFalsy();
  const p = first.structuredContent as Page;
  expect(p.length).toBe(1024);
  expect(p.size).toBeGreaterThan(1024);
  const last = await mcp.callTool('read_document_bytes', { file_id: id, offset: p.size - 10, etag: p.etag });
  expect((last.structuredContent as Page).length).toBe(10);
  const stale = await mcp.callTool('read_document_bytes', { file_id: id, offset: 0, etag: '"stale-etag"' });
  expect(stale.isError).toBe(true);
  expect(stale.structuredContent).toEqual({ conflict: true, etag: p.etag });
});

// ADR-043 §5: a preview returns only the pages a change touched, and is
// etag-guarded like the paged reads.
const TERM = 'Nextcloud';
type Staged = { etag: string; staged_regions: { page: number; bbox: number[] }[] };
test('preview_changes returns only the changed pages and refuses a stale etag', async ({ mcp }) => {
  const id = await fileId(mcp, PDF);
  const open = await mcp.callTool('open_document', { file_id: id, redact_text: [TERM] });
  expect(open.isError).toBeFalsy();
  const sc = open.structuredContent as Staged;
  const last = sc.staged_regions.at(-1);
  expect(last, `"${TERM}" is staged somewhere in the PDF`).toBeDefined();
  const changes = [{ kind: 'redact', page: last!.page, bbox: last!.bbox }];
  const r = await mcp.callTool('preview_changes', { file_id: id, changes, etag: sc.etag });
  expect(r.isError).toBeFalsy();
  expect((r.structuredContent as { pages: number[] }).pages).toEqual([last!.page]);
  const stale = await mcp.callTool('preview_changes', { file_id: id, changes, etag: '"stale-etag"' });
  expect(stale.isError).toBe(true);
  expect(stale.structuredContent).toEqual({ conflict: true, etag: sc.etag });
});

test('the view previews staged redactions over the original pages', async ({ mcp, inspector }) => {
  const id = await fileId(mcp, PDF);
  const app = (await inspector.renderTool('open_document', { file_id: id, redact_text: [TERM] })).app();
  await expect(app.locator('canvas').first()).toBeVisible({ timeout: 30_000 });
  const pages = await app.locator('.page').count();
  await app.locator('#tray').getByRole('button', { name: 'Preview' }).click();
  await expect(app.locator('#status')).toHaveText('Preview', { timeout: 30_000 });
  await expect(app.locator('.page')).toHaveCount(pages); // every page is still shown
});

// ADR-043 §5: the view reads the file in pages, so viewing has no whole-file cap.
test('a PDF above 25 MB renders pages', async ({ mcp, inspector }) => {
  const id = await fileId(mcp, BIG_PDF);
  const result = await inspector.renderTool('open_document', { file_id: id });
  expect(result).not.toBeError();
  await expect(result.app().locator('canvas').first()).toBeVisible({ timeout: 120_000 });
});
