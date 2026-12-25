"""Invariants of .github/workflows/dependabot-lock.yml and the pip/npm cooldown.

Dependabot bumps requirements.txt / pyproject.toml but cannot regenerate the
hashed requirements.lock, so the workflow does it on the PR and pushes the
result with a GitHub App token (a GITHUB_TOKEN push would not re-run CI).
It runs code next to a write-capable token, so these tests pin down the
safety properties: who can trigger it, which script runs, where the token is
visible, and what gets committed.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "dependabot-lock.yml"
DEPENDABOT = ROOT / ".github" / "dependabot.yml"


@pytest.fixture(autouse=True)
def setup():
    yield


def _wf() -> str:
    return WORKFLOW.read_text()


def _steps() -> list[str]:
    """Each `- name:` step block of the single job."""
    text = _wf()
    body = text[text.index("    steps:\n"):]
    return re.split(r"\n(?=      - )", body)[1:]


def _step(fragment: str) -> str:
    hits = [s for s in _steps() if fragment in s]
    assert len(hits) == 1, f"expected one step containing {fragment!r}, got {len(hits)}"
    return hits[0]


def _ecosystem_block(name: str) -> str:
    text = DEPENDABOT.read_text()
    m = re.search(rf"^  - package-ecosystem: {name}\n(.*?)(?=^  - package-ecosystem:|\Z)",
                  text, re.M | re.S)
    assert m, f"{name} block not found in dependabot.yml"
    return m.group(1)


# ---- trigger and gate -----------------------------------------------------------

def test_runs_only_for_lock_inputs_on_prs_to_main():
    on = re.search(r"^on:\n(.*?)(?=^\S)", _wf(), re.M | re.S).group(1)
    assert "pull_request:" in on and "branches: [main]" in on
    paths = re.findall(r"^\s+- (\S+)$", on, re.M)
    assert sorted(paths) == ["pyproject.toml", "requirements-build.txt", "requirements.txt"]
    for unsafe in ("pull_request_target", "workflow_run", "push:"):
        assert unsafe not in on


def test_job_gate_requires_a_dependabot_pr_from_this_repo():
    """Only Dependabot's own pushes run it: the App's lock commit (another
    actor) and human re-runs skip, so it cannot loop or run for a fork."""
    gate = re.search(r"^    if: (.+)$", _wf(), re.M)
    assert gate, "job-level if: missing"
    cond = gate.group(1)
    assert "github.actor == 'dependabot[bot]'" in cond
    assert "github.event.pull_request.user.login == 'dependabot[bot]'" in cond
    assert "github.event.pull_request.head.repo.full_name == github.repository" in cond
    assert "||" not in cond


def test_github_token_stays_read_only():
    text = _wf()
    assert re.search(r"^permissions:\n  contents: read\n", text, re.M)
    assert not re.search(r":\s*write\b", text.split("jobs:", 1)[1].replace(
        "permission-contents: write", ""))


def test_every_action_is_sha_pinned_with_a_version_comment():
    uses = re.findall(r"uses: (\S+)(.*)", _wf())
    assert uses
    for ref, comment in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
        assert re.search(r"# v\d", comment), f"{ref} lacks a version comment"


def test_concurrency_cancels_older_runs_of_the_same_branch():
    assert re.search(r"^concurrency:\n  group: relock-\$\{\{ github.head_ref \}\}\n"
                     r"  cancel-in-progress: true", _wf(), re.M)


# ---- checkouts, script and token placement ---------------------------------------

def test_checkouts_never_persist_credentials():
    """No token may sit in .git/config while uv reads third-party metadata."""
    checkouts = [s for s in _steps() if "actions/checkout@" in s]
    assert len(checkouts) == 2
    for s in checkouts:
        assert "persist-credentials: false" in s


def test_main_copy_of_the_script_runs_against_the_pr_checkout():
    """The lock script comes from main, never from the PR being processed."""
    pr = _step("path: pr\n")
    assert "ref: ${{ github.head_ref }}" in pr
    base = _step("path: base\n")
    assert "ref: main" in base and "scripts/lock_requirements.sh" in base
    run = _step("lock_requirements.sh \"$GITHUB_WORKSPACE/pr\"")
    assert 'bash base/scripts/lock_requirements.sh "$GITHUB_WORKSPACE/pr"' in run


def test_app_token_is_minted_with_contents_write_only():
    tok = _step("actions/create-github-app-token@")
    assert "client-id: ${{ secrets.RELOCK_CLIENT_ID }}" in tok
    assert "private-key: ${{ secrets.RELOCK_APP_PRIVATE_KEY }}" in tok
    assert "permission-contents: write" in tok
    assert re.findall(r"permission-[\w-]+:", tok) == ["permission-contents:"]
    assert "id: app-token" in tok


def test_token_is_minted_only_after_the_compile():
    """A2612-74: while uv handled third-party packages, a write token already
    existed in the job. The order of the steps is the protection."""
    text = _wf()
    compile_at = text.index("bash base/scripts/lock_requirements.sh")
    assert compile_at < text.index("actions/create-github-app-token@") < text.index("push origin")


def test_token_is_visible_only_to_the_push_step():
    users = [s for s in _steps() if "steps.app-token.outputs.token" in s]
    assert len(users) == 1
    assert "push origin" in users[0]
    compile_step = _step("lock_requirements.sh \"$GITHUB_WORKSPACE/pr\"")
    assert "token" not in compile_step.lower()


def test_push_commits_only_the_locks_and_skips_when_unchanged():
    push = _step("push origin")
    assert "diff --quiet -- requirements.lock requirements-build.lock" in push
    adds = re.findall(r"git -C pr add (.+)", push)
    assert adds == ["requirements.lock requirements-build.lock"]
    assert "add -A" not in push and "add ." not in push and "commit -a" not in push
    assert "chore(deps): regenerate the lock files" in push
    assert 'HEAD:"$HEAD_REF"' in push
    # The token travels in a one-off header, never in a remote URL or config.
    assert "http.extraheader" in push
    assert "x-access-token:${" not in push.replace("x-access-token:${TOKEN}", "")
    assert "remote set-url" not in push and "git config --global" not in push


def test_untrusted_pr_fields_reach_shell_only_through_env():
    """${{ github.head_ref }} is attacker-influenced in general; inside run:
    blocks it must come from env, not be expanded into the script text."""
    for s in _steps():
        run = s.split("run: |", 1)[1] if "run: |" in s else ""
        assert "${{ github.head_ref }}" not in run


def test_uv_is_pinned_and_uncached():
    uv = _step("astral-sh/setup-uv@")
    assert re.search(r'version: "\d+\.\d+\.\d+"', uv)
    assert "enable-cache: false" in uv


# ---- dependabot.yml cooldown --------------------------------------------------------

def test_pip_updates_wait_14_days():
    pip = _ecosystem_block("pip")
    assert re.search(r"^    cooldown:\n      default-days: 14$", pip, re.M)


def test_npm_updates_wait_14_days():
    npm = _ecosystem_block("npm")
    assert re.search(r"^    cooldown:\n      default-days: 14$", npm, re.M)


def test_actions_have_no_cooldown():
    assert not re.search(r"^    cooldown:", _ecosystem_block("github-actions"), re.M)
