import { defineConfig } from 'sunpeak/test/config';

// `sunpeak test` hard-codes `pnpm exec playwright test` and sets this; we call
// Playwright directly (npm script), so set it here.
process.env.SUNPEAK_DEV_OVERLAY ??= 'false';

export default defineConfig({
  server: { url: process.env.MCP_URL ?? 'http://localhost:8000/mcp' },
  hosts: ['chatgpt', 'claude'],
  timeout: 60_000,
});
