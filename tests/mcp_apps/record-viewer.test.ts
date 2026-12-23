import { test, expect } from 'sunpeak/test';
import { offline } from './helpers';

// ADR-043 §10: the record viewer opens indexed items that aren't files. The text is
// fetched live, so a fresh note works without waiting for the index.
test.describe.configure({ timeout: 120_000 });

let unexpected: string[] = [];
test.beforeEach(async ({ inspector }) => {
  unexpected = await offline(inspector.page);
});
test.afterEach(() => {
  expect(unexpected, 'requests left localhost').toEqual([]);
});

test('a note opens with the passage marked by its offsets', async ({ mcp, inspector }) => {
  const word = 'marmalade';
  // The emoji sits before the word: its offsets count code points, not UTF-16 units.
  const created = await mcp.callTool('nc_notes_create_note', {
    title: 'Record view e2e',
    content: `Breakfast 🍳 list\n\ntoast and ${word}`,
    category: '',
  });
  expect(created.isError, created.content?.[0]?.text).toBeFalsy();
  const noteId = created.structuredContent.id as number;
  try {
    const plain = await mcp.callTool('open_record', { doc_type: 'note', doc_id: noteId });
    expect(plain.isError, plain.content?.[0]?.text).toBeFalsy();
    const text = plain.structuredContent.text as string;
    const start = Array.from(text.slice(0, text.indexOf(word))).length;
    const end = start + word.length;

    const stale = await mcp.callTool('open_record', {
      doc_type: 'note', doc_id: noteId, chunk_start: start, chunk_end: Array.from(text).length + 1,
    });
    expect(stale.structuredContent.focus).toBeNull();

    const result = await inspector.renderTool('open_record', {
      doc_type: 'note', doc_id: noteId, chunk_start: start, chunk_end: end,
    });
    expect(result).not.toBeError();
    const app = result.app();
    await expect(app.locator('#kind')).toHaveText('Note');
    // The mark widens to the whole line holding the passage.
    await expect(app.locator('#text div.mark')).toHaveText(`toast and ${word}`);
  } finally {
    await mcp.callTool('nc_notes_delete_note', { note_id: noteId });
  }
});

// Records are markdown (mail bodies arrive via html_to_markdown). The view renders it
// with DOM nodes only, so markup in the text stays text.
test('a record renders its markdown, and markup in it stays text', async ({ mcp, inspector }) => {
  const created = await mcp.callTool('nc_notes_create_note', {
    title: 'Record markdown e2e',
    content: [
      '## Agenda',
      '',
      '- **first** item',
      '- second with [a link](https://example.com)',
      '',
      '| a | b |',
      '|---|---|',
      '| 1 | 2 |',
      '',
      '<img src=x onerror="document.title=1"> and <b>bold?</b>',
    ].join('\n'),
    category: '',
  });
  expect(created.isError, created.content?.[0]?.text).toBeFalsy();
  const noteId = (created.structuredContent as { id: number }).id;
  try {
    const result = await inspector.renderTool('open_record', { doc_type: 'note', doc_id: noteId });
    expect(result).not.toBeError();
    const app = result.app();
    await expect(app.locator('#text h2')).toHaveText('Agenda');
    await expect(app.locator('#text li')).toHaveCount(2);
    await expect(app.locator('#text li strong')).toHaveText('first');
    await expect(app.locator('#text td')).toHaveText(['1', '2']);
    await expect(app.locator('#text img, #text b')).toHaveCount(0);
    await expect(app.locator('#text')).toContainText('<img src=x onerror="document.title=1"> and <b>bold?</b>');
  } finally {
    await mcp.callTool('nc_notes_delete_note', { note_id: noteId });
  }
});

test('an item that does not exist is an error', async ({ mcp }) => {
  const r = await mcp.callTool('open_record', { doc_type: 'note', doc_id: 999_999_999 });
  expect(r.isError).toBeTruthy();
});
