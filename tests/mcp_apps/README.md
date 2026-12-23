# MCP App view tests (sunpeak)

Browser tests for the server's MCP App views, run in the simulated Claude and
ChatGPT hosts from [sunpeak](https://github.com/Alignbase/sunpeak) (MIT). They
record what the document viewer does today, as the baseline for the changes in
ADR-043 (§9B).

## Run locally

```bash
docker compose up --build -d mcp            # single-user stack, MCP on :8000
cd tests/mcp_apps
npm ci --ignore-scripts
npm run browsers
npm test                                     # both hosts
npm test -- --project=claude                 # one host
```

`MCP_URL` overrides the server (default `http://localhost:8000/mcp`).

The compose `mcp` service is built with the example plugin (`PLUGINS: example`)
and enables it, for `example-plugin.test.ts`: its page calls `example_ping`, a
tool that doesn't open the page (`opens_view=False`).

The tests use files that ship with every fresh Nextcloud install
(`Reasons to use Nextcloud.pdf`, `Nextcloud Manual.pdf`, `Readme.md`,
`Nextcloud.png`), looked up by path through MCP, so no test data is uploaded.
The indexed-PDF test tags its file `vector-index` and waits for indexing (up to
3 minutes). The tag is left in place: CI throws the stack away, and on a local
rerun the file is already indexed, so the wait returns at once. To exercise the
wait again locally, untag the file or recreate the stack.

## Rules

- **Offline.** `offline(page)` aborts every request that leaves localhost and
  fails the test on any it didn't expect. The simulated Claude host's fonts
  (`assets-proxy.anthropic.com`) are the one expected request; they are aborted
  too. sunpeak evals, live tests and the app framework are not used: no model
  API keys and no host accounts.
- **Exact pins.** sunpeak, Playwright and TypeScript are pinned to exact
  versions, with a committed lockfile. To update: change the version in
  `package.json`, run `npm install --ignore-scripts`, re-run the suite, and
  commit both files.
- **No lifecycle scripts, no `npx`.** Install with `--ignore-scripts`
  (esbuild's binary comes from its optional platform package, so its
  postinstall isn't needed) and run tools through the npm scripts, which use
  the locked versions in `node_modules`.
- **Known gaps pin today's exact behaviour.** A behaviour ADR-043 says should
  change is asserted as it is now (for example the size-cap message), with the
  ADR section in the test name. When the change lands the test breaks and is
  replaced by the target behaviour. This is stricter than `test.fail`, which
  also passes on an unrelated failure.
- Run `npm test`, not `npx sunpeak test`. The latter hard-codes
  `pnpm exec playwright test` and exits 1 silently without pnpm.

## What these tests don't cover

sunpeak's iframe CSP allows `'unsafe-inline' 'unsafe-eval' blob:` and the
declared `resourceDomains`, and its hosts advertise every capability. So it
doesn't reproduce claude.ai's stricter CSP (PR #1913) or a host offering only
Tier 1. That is the separate strict harness in ADR-043 §9B.
