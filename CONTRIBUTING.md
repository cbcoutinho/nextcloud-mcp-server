# Contributing to Nextcloud MCP Server

Thank you for your interest in contributing! This project is licensed under
AGPL-3.0 and welcomes contributions from the community: bug reports,
documentation, fixes and new features.

## How contributions work

> **Security vulnerabilities are the exception.** Don't open a public issue
> or pull request for them, including a fix. Report them privately as
> described in [SECURITY.md](./SECURITY.md), through
> [GitHub private vulnerability reporting](https://github.com/cbcoutinho/nextcloud-mcp-server/security/advisories/new)
> or by email. The fix is then developed in the private advisory.

1. **Start with an issue for anything non-trivial.** A typo or an obvious
   one-line fix can go straight to a pull request. For a bug fix, a new tool
   or a behaviour change, open or find an issue first so we can agree on the
   approach before you put time into it.
2. **Link the pull request from the issue.** Put `Fixes #<issue>` in the PR
   description *and* leave a short comment on the issue pointing at your PR.
   The maintainer sometimes picks up an issue directly, and that comment is
   what stops two people from fixing the same thing.
3. **Keep pull requests reviewable.** Smaller PRs get reviewed faster. If a
   change has independent parts, such as a refactor, the fix that needs it,
   and the new feature on top, split them into separate PRs, or at least
   separate commits. We may ask you to split a very large PR. That is a
   review request, not a hard rule.
4. **Make the checks pass.** CI runs lint (`ruff`), type checks (`ty`), the
   unit, integration and contract test suites, and a SonarCloud quality gate.
   Before pushing, run at least:

   ```bash
   uv run ruff check && uv run ruff format --check
   uv run ty check -- nextcloud_mcp_server packages/nextcloud-client/src
   uv run pytest -m unit -q <tests related to your change>
   ```

   Read [docs/testing.md](docs/testing.md) to decide which test tier a new
   test belongs in. A new or changed MCP tool or HTTP endpoint needs tests
   that cover it. [CLAUDE.md](CLAUDE.md) lists the project's coding
   conventions (async patterns, response models, tool annotations). It is
   written for AI coding agents but works just as well for people.
5. **Review.** The maintainer ([@cbcoutinho](https://github.com/cbcoutinho))
   reviews every pull request. For branches in this repository an automated
   Claude review also runs. Pull requests from forks are reviewed by a person
   only. Expect questions and change requests. That is normal and not a
   rejection.
6. **Merge and release.** PRs are squash-merged, so each one lands on `master`
   as a single commit named after the PR title. Write the title as a
   [conventional commit](#commit-message-format), because it drives the version
   bump and the changelog. Releases are cut from `master` regularly.

## AI-assisted contributions

**AI-assisted contributions are welcome**, whether you used an assistant for
a few lines or had an agent write most of the change. The maintainer builds
much of this project with AI tools as well. What we ask is the same thing we
ask of any contribution: that a person stands behind it.

- **You are the author and you are responsible.** Read and understand every
  line you submit, and be ready to explain and change it during review.
  "The AI wrote it" does not answer a review question.
- **Test it for real.** Run the tests, and where you can, exercise the change
  against a real Nextcloud: say in the PR what you tried and on which
  versions. A tested, AI-assisted fix is far more useful than an untested
  hand-written one.
- **Say so in the PR description.** A line such as *"Written with Claude
  Code; I directed the change and tested it on Nextcloud 35"* is enough. A
  `Co-Authored-By:` or `Assisted-by:` commit trailer is also fine. This is not
  a mark against the PR. It tells the reviewer where to look harder.
- **No unreviewed bulk output.** Don't open PRs straight from an agent you
  haven't checked, mass "cleanup" PRs nobody asked for, or issue and review
  replies an AI wrote that you haven't read. We will close those.
- **Watch for copied code.** If the tool reproduced recognisable code from
  another project, find where it came from and say so in the PR, along with
  its license (see the CLA, §5(c) and §8). If you can't establish the source,
  don't submit that part.
- **Keep secrets and personal data out of prompts and PRs.** Don't paste
  tokens, passwords or other people's data into an AI tool, or into the PR.

### AI and the CLA

The [CLA](./CLA.md) asks that each contribution is "Your original creation".
For an AI-assisted contribution, that holds when you directed the work,
reviewed the result and chose to submit it, and you have the right to submit
it under your AI tool's terms. You sign the CLA for the contribution as a
whole, AI-assisted parts included. Section 5(b) of the CLA spells this out.

## Contributor License Agreement (CLA)

> **DRAFT — NOT YET IN EFFECT.** The CLA process described below is a planned
> change. Until the [CLA](./CLA.md) is finalized and the CLA Assistant workflow
> is enabled on this repository, no signature is required.

To keep the project's licensing flexible — including the ability to offer
commercial licensing alongside AGPL-3.0 in the future — we ask all contributors
to sign our [Contributor License Agreement](./CLA.md). The CLA gives the
project maintainer the rights needed to relicense or dual-license the project
while letting you retain copyright in your contributions.

**How signing works:**

1. Open a pull request as you normally would.
2. The CLA Assistant bot ([cla-assistant.io](https://cla-assistant.io)) will
   comment on your PR with a link inviting you to sign.
3. Click the link, review the agreement, and sign in with your GitHub account
   to record your signature.
4. Your signature is recorded once per GitHub account. Subsequent PRs are
   covered automatically.

If you contribute on behalf of an employer, please confirm with your employer
that you are permitted to contribute under the CLA. For larger organizations,
a separate Corporate CLA may be required — open an issue if this applies to
you.

## Version Management

This project uses [release-please](https://github.com/googleapis/release-please) for version management. Versions stay at 0.x.x until 1.0: a breaking change bumps the minor version.

> **Note:** The Helm chart has been moved to [cbcoutinho/helm-charts](https://github.com/cbcoutinho/helm-charts). The Astrolabe Nextcloud app has been moved to [cbcoutinho/astrolabe](https://github.com/cbcoutinho/astrolabe).

### Commit Message Format

Use [conventional commits](https://www.conventionalcommits.org/), for the PR title
above all: it becomes the changelog entry. If a PR mixes types, use the one with
the largest effect (`feat` over `fix` over `test`). A `BREAKING CHANGE:` footer
counts from any commit in the PR.

```bash
feat: add new feature
feat(mcp): add calendar sync API
fix: resolve authentication bug
docs: update README
```

### Release Workflow

1. Merge PRs with conventional titles. `feat`, `fix`, `perf`, `refactor` and
   breaking changes lead to a release; `docs`, `ci`, `chore` and `test` alone
   do not.
2. release-please keeps one release PR open with the next version and its
   changelog, and updates it as more changes merge.
3. When the maintainer merges the release PR, the version is tagged and
   published to PyPI, the container registry and GitHub Releases.

Don't edit version numbers or `CHANGELOG.md` by hand. To release a specific
version, merge a commit with a `Release-As: 1.0.0` footer.
