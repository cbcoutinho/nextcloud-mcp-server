"""Tests for the 'Fail if the review was skipped' step of the review workflow.

claude-code-action exits 0 without reviewing when the review workflow on the PR
branch differs from the default branch's copy. The step that follows it must
fail a branch whose copy is out of date (so the PR gets rebased instead of
looking reviewed), and must not block a PR that edits the review workflow
itself (Deck card #1960).

The step's script is inline in the workflow, so these tests read it from the
workflow file and run it, with the environment GitHub would give it, in a clone
of a temporary repository (the clone's ``origin`` stands in for GitHub).
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOW_PATH = (
    Path(__file__).parent.parent / ".github/workflows/claude-code-review.yml"
)
WORKFLOW = ".github/workflows/claude-code-review.yml"
STEP_NAME = "Fail if the review was skipped"
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _step() -> dict:
    jobs = yaml.safe_load(WORKFLOW_PATH.read_text())["jobs"]
    steps = [s for job in jobs.values() for s in job.get("steps", [])]
    matches = [s for s in steps if s.get("name") == STEP_NAME]
    assert len(matches) == 1, f"expected one step named {STEP_NAME!r}"
    return matches[0]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, path: str, content: str) -> str:
    file = repo / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", f"change {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    """The "GitHub" repo: ``master`` holds the review workflow, ``pr`` branches off it."""
    repo = tmp_path / "upstream"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _commit(repo, WORKFLOW, "uses: action@v1\n")
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, "src/app.py", "print('hi')\n")
    _git(repo, "checkout", "-q", "master")
    return repo


def _clone_at_pr_head(upstream: Path, tmp_path: Path) -> tuple[Path, str]:
    """Check out the PR head in a fresh clone, as the job does."""
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(upstream), str(work))
    head = _git(upstream, "rev-parse", "pr")
    _git(work, "checkout", "-q", head)
    return work, head


def _run_step(upstream: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return _run_in(*_clone_at_pr_head(upstream, tmp_path))


def _run_in(work: Path, head: str) -> subprocess.CompletedProcess[str]:
    """Run the step's script in ``work`` with the env GitHub would give it."""
    step = _step()
    # Keep the step's literal env values; replace the GitHub expressions.
    env = {k: v for k, v in step.get("env", {}).items() if "${{" not in str(v)}
    env |= {"DEFAULT_BRANCH": "master", "HEAD_SHA": head}
    return subprocess.run(
        # GitHub's default shell for `run` steps.
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        cwd=work,
        env={**GIT_ENV, **env},
        capture_output=True,
        text=True,
    )


def test_step_runs_only_when_the_action_did_not_review() -> None:
    step = _step()
    assert "steps.claude-review.outputs.execution_file == ''" in step["if"]
    assert step["env"]["FILE"] == WORKFLOW


def test_outdated_workflow_fails_with_rebase_hint(
    upstream: Path, tmp_path: Path
) -> None:
    """The default branch changed the workflow after the PR branched: fail."""
    _commit(upstream, WORKFLOW, "uses: action@v2\n")

    result = _run_step(upstream, tmp_path)

    assert result.returncode == 1, result.stderr
    assert "::error title=Not reviewed: rebase needed::" in result.stdout
    assert "Rebase onto master" in result.stdout


def test_default_branch_is_fetched_again(upstream: Path, tmp_path: Path) -> None:
    """A workflow change that lands on the default branch after checkout still counts."""
    work, head = _clone_at_pr_head(upstream, tmp_path)
    _commit(upstream, WORKFLOW, "uses: action@v2\n")

    result = _run_in(work, head)

    assert result.returncode == 1, result.stderr
    assert "rebase needed" in result.stdout


def test_pr_editing_the_workflow_passes(upstream: Path, tmp_path: Path) -> None:
    """A PR that edits the review workflow is not blocked."""
    _git(upstream, "checkout", "-q", "pr")
    _commit(upstream, WORKFLOW, "uses: action@v1\nwith: {}\n")
    _git(upstream, "checkout", "-q", "master")

    result = _run_step(upstream, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "::notice title=Not reviewed::" in result.stdout


def test_pr_editing_the_workflow_passes_when_default_branch_also_moved(
    upstream: Path, tmp_path: Path
) -> None:
    """The PR's own edit wins over a later change on the default branch."""
    _git(upstream, "checkout", "-q", "pr")
    _commit(upstream, WORKFLOW, "uses: action@v1\nwith: {}\n")
    _git(upstream, "checkout", "-q", "master")
    _commit(upstream, WORKFLOW, "uses: action@v2\n")

    result = _run_step(upstream, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "::notice" in result.stdout


def test_skip_with_matching_workflow_still_fails(
    upstream: Path, tmp_path: Path
) -> None:
    """A missing review with no workflow difference must not leave a green check."""
    result = _run_step(upstream, tmp_path)

    assert result.returncode == 1, result.stderr
    assert "::error title=Not reviewed::" in result.stdout
