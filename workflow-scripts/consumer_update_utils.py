"""Shared utilities for consumer repository update scripts.

Provides common helpers for:
- Running gh/git CLI commands
- GitHub Actions step summary
- Auto-merge configuration
- Stale PR management (close superseded PRs)
- Standardized result formatting
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from maven_pom import version_key

# Result status constants
STATUS_PR_AUTO_MERGE_ENABLED = "pr_auto_merge_enabled"
STATUS_PR_AUTO_MERGE_FAILED = "pr_auto_merge_failed"
STATUS_PR_CREATED = "pr_created"
STATUS_NO_CHANGES = "no_changes"
STATUS_ERROR = "error"


def run_gh(args: list[str], check: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run gh CLI command."""
    return subprocess.run(["gh"] + args, capture_output=True, text=True, check=check, cwd=cwd)


def run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run git command in specified directory."""
    return subprocess.run(["git"] + args, capture_output=True, text=True, check=check, cwd=cwd)


def write_summary(text: str) -> None:
    """Append markdown text to GitHub Actions step summary.

    No-op when GITHUB_STEP_SUMMARY is not set (e.g. running locally).
    """
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write(text + "\n")


def read_auto_merge_config(repo_dir: Path) -> dict:
    """Read auto-merge configuration from the consumer repo's project.yml.

    Returns a dict with:
        enabled: bool (default True)
    """
    config = {"enabled": True}
    project_yml = repo_dir / ".github" / "project.yml"

    if not project_yml.exists():
        return config

    try:
        import yaml
    except ImportError:
        print("::warning::PyYAML not available, using auto-merge defaults")
        return config

    try:
        with open(project_yml, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not isinstance(data, dict):
            return config

        automation = data.get("github-automation", {})
        if not isinstance(automation, dict):
            return config

        if "auto-merge-build-versions" in automation:
            config["enabled"] = bool(automation["auto-merge-build-versions"])

    except Exception as e:
        print(f"::warning::Failed to read auto-merge config: {e}")

    return config


def base_branch_has_merge_queue(full_repo: str, branch: str = "main") -> bool | None:
    """Probe whether ``branch`` has an active merge queue.

    Reads the branch's *effective* ruleset via the GitHub REST API
    (``GET /repos/{repo}/rules/branches/{branch}``), which lists every rule in
    force on the branch, and reports whether any is a ``merge_queue`` rule. This
    is the ground truth GitHub itself enforces, so it can never drift out of sync
    the way a hand-maintained per-repo config flag would.

    Returns:
        ``True``  — the branch has an active merge queue.
        ``False`` — no merge queue (the endpoint returned a rule list without
                    one, including the empty list for a repo with no rulesets).
        ``None``  — undeterminable (API error / auth / unparseable output). The
                    caller falls back to the stderr-adaptive path.
    """
    result = run_gh(
        ["api", f"repos/{full_repo}/rules/branches/{branch}", "--jq", 'any(.[]; .type == "merge_queue")'],
        check=False,
    )
    if result.returncode != 0:
        return None
    out = (result.stdout or "").strip()
    if out == "true":
        return True
    if out == "false":
        return False
    return None


def auto_merge_pr(full_repo: str, pr_url: str, base_branch: str = "main") -> bool:
    """Enable GitHub auto-merge on the PR (async, returns immediately).

    Queue-safe: never passes ``--delete-branch``. The org sets
    ``delete_branch_on_merge=true`` (repo-settings), so the head branch is
    removed automatically, and a repo with a merge queue enabled *rejects*
    ``--delete-branch``.

    The merge method depends on whether ``base_branch`` has a merge queue, which
    is **probed deterministically** up front (:func:`base_branch_has_merge_queue`
    reads the branch's effective ruleset — the same authority the queue
    enforces, so it cannot disagree with reality):

    * **Merge queue** — the queue's ruleset owns the merge method (and branch
      deletion), so ``gh`` rejects an explicit method flag. Enqueue with
      ``--auto`` and no method; the queue re-tests against the latest base and
      merges with its configured method.
    * **No merge queue** — ``gh`` requires an explicit method, so pass
      ``--squash``. When there is nothing left for auto-merge to wait on,
      ``--auto`` is rejected and we fall back to an immediate squash merge. That
      covers both "clean status" (every required check green, e.g. workflow-only
      changes where build checks are skipped) and "unstable status" (required
      checks green, a non-required check still pending or failing).
    * **Probe undeterminable** (``None``) — try the no-queue form and adapt on
      the stderr: a "merge queue" rejection means the repo did have a queue
      after all, so retry ``--auto`` without a method flag. This preserves the
      previous self-correcting behavior when the probe cannot be evaluated.

    Args:
        full_repo: Full repo name (e.g. "cuioss/cui-java-tools")
        pr_url: URL of the PR to merge
        base_branch: Base branch the PR targets (default "main")

    Returns:
        True if auto-merge was enabled / the PR was enqueued or merged, else
        False.
    """
    print(f"Auto-merge: enabling for {pr_url}")
    has_queue = base_branch_has_merge_queue(full_repo, base_branch)

    # Merge-queue repo: enqueue without a method flag (the queue dictates it).
    if has_queue is True:
        print("Merge queue detected — enqueuing without an explicit merge method...")
        queued = run_gh(["pr", "merge", "--auto", pr_url], check=False)
        if queued.returncode == 0:
            print(f"Auto-merge (merge queue) enabled: {pr_url}")
            return True
        print(f"::warning::Failed to enqueue on merge-queue repo: {queued.stderr}")
        return False

    # No queue (or probe undeterminable): gh requires an explicit method.
    result = run_gh(["pr", "merge", "--auto", "--squash", pr_url], check=False)
    if result.returncode == 0:
        print(f"Auto-merge enabled: {pr_url}")
        return True

    stderr = result.stderr or ""
    low = stderr.lower()

    # Safety net for has_queue is None (probe failed) but the repo DID have a
    # queue: gh rejects the explicit --squash — retry --auto without a method.
    if "merge queue" in low:
        print("Merge queue enabled — enqueuing without an explicit merge method...")
        queued = run_gh(["pr", "merge", "--auto", pr_url], check=False)
        if queued.returncode == 0:
            print(f"Auto-merge (merge queue) enabled: {pr_url}")
            return True
        print(f"::warning::Failed to enqueue on merge-queue repo: {queued.stderr}")
        return False

    # No queue + nothing left for auto-merge to wait on. GitHub refuses to enable
    # auto-merge in two such states, and both mean "just merge it":
    #   clean    — every required check already satisfied (e.g. workflow-only
    #              changes where build checks are skipped)
    #   unstable — required checks satisfied, but a NON-required check is still
    #              pending or failing (e.g. an advisory CLA check). The PR is
    #              mergeable; auto-merge has no gate left to wait for.
    # Without the unstable branch the PR falls through to the warning below and is
    # stranded: nothing retries, so it sits open indefinitely with green required
    # checks. That happened to playwright-test-artifacts#115 on the v0.12.0
    # release, where an advisory license/cla check held the PR at UNSTABLE.
    if "clean status" in low or "unstable status" in low:
        state = "unstable" if "unstable status" in low else "clean"
        print(f"PR already in {state} status, merging directly...")
        merge_result = run_gh(["pr", "merge", "--squash", pr_url], check=False)
        if merge_result.returncode == 0:
            print(f"PR merged directly: {pr_url}")
            return True
        print(f"::warning::Direct merge also failed: {merge_result.stderr}")

    print(f"::warning::Failed to enable auto-merge: {stderr}")
    return False


def make_result(
    status: str, pr_url: str | None = None, error: str | None = None, notes: list[str] | None = None
) -> dict:
    """Create a standardized result dict.

    ``notes`` carries things a person should look at that are not a failure (a caller
    workflow that was left untouched). The key is present only when there are notes,
    so a result without any keeps the shape every consumer of it already reads.
    """
    result: dict = {"status": status, "pr_url": pr_url, "error": error}
    if notes:
        result["notes"] = list(notes)
    return result


def find_open_prs_by_branch_prefix(full_repo: str, branch_prefix: str) -> list[dict] | None:
    """Find open PRs whose head branch starts with the given prefix.

    A PR from a fork is left out. Anyone can open one, from a branch of any name.

    Args:
        full_repo: Full repo name (e.g. "cuioss/cui-java-tools")
        branch_prefix: Branch name prefix to match (e.g. "chore/update-org-workflows-")

    Returns:
        List of dicts with number, url, headRefName, isCrossRepository fields, or None if GitHub gave no answer.
    """
    result = run_gh(
        [
            "pr",
            "list",
            "--repo",
            full_repo,
            "--state",
            "open",
            "--json",
            "number,url,headRefName,isCrossRepository",
            "--limit",
            "1000",
        ],
        check=False,
    )
    if result.returncode != 0:
        print(f"::warning::Failed to list PRs for {full_repo}: {result.stderr}")
        return None

    try:
        prs = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None

    return [
        pr for pr in prs if pr.get("isCrossRepository") is False and pr.get("headRefName", "").startswith(branch_prefix)
    ]


def close_stale_prs(
    full_repo: str,
    branch_prefix: str,
    reason: str,
    exclude_branch: str | None = None,
    version: str | None = None,
) -> list[str]:
    """Close open PRs matching a branch prefix with a comment.

    Args:
        full_repo: Full repo name (e.g. "cuioss/cui-java-tools")
        branch_prefix: Branch name prefix to match
        reason: Comment to add before closing (e.g. "Superseded by #42")
        exclude_branch: Branch name to exclude from closing (the new PR's branch)
        version: Version the consumer is updated to. A PR for a higher one stays open

    Returns:
        List of closed PR URLs.
    """
    stale_prs = find_open_prs_by_branch_prefix(full_repo, branch_prefix) or []
    closed = []

    for pr in stale_prs:
        if exclude_branch and pr.get("headRefName") == exclude_branch:
            continue
        if version and version_key(pr["headRefName"].removeprefix(branch_prefix)) > version_key(version):
            continue

        pr_url = pr["url"]
        pr_num = pr["number"]
        print(f"Closing stale PR #{pr_num}: {pr_url}")

        # Add comment explaining why
        run_gh(
            [
                "pr",
                "comment",
                str(pr_num),
                "--repo",
                full_repo,
                "--body",
                reason,
            ],
            check=False,
        )

        # Close the PR
        result = run_gh(
            ["pr", "close", str(pr_num), "--repo", full_repo, "--delete-branch"],
            check=False,
        )
        if result.returncode == 0:
            closed.append(pr_url)
            print(f"Closed stale PR #{pr_num}")
        else:
            print(f"::warning::Failed to close PR #{pr_num}: {result.stderr}")

    return closed


def clone_consumer_repo(full_repo: str, target_dir: Path) -> subprocess.CompletedProcess[str]:
    """Clone a consumer repo (shallow) and configure git credentials.

    Args:
        full_repo: Full repo name (e.g. "cuioss/cui-java-tools")
        target_dir: Directory to clone into

    Returns:
        The CompletedProcess from gh repo clone.
    """
    result = run_gh(
        ["repo", "clone", full_repo, str(target_dir), "--", "--depth", "1"],
        check=False,
    )
    if result.returncode == 0:
        # Configure git credential helper for push operations
        run_git(
            ["config", "credential.helper", "!gh auth git-credential"],
            cwd=target_dir,
            check=False,
        )
    return result


def configure_git_author(repo_dir: Path) -> None:
    """Configure git author for commits in the given repo directory."""
    run_git(["config", "user.email", "action@github.com"], cwd=repo_dir)
    run_git(["config", "user.name", "cuioss-release-bot"], cwd=repo_dir)


SKIP_BOT_REVIEW_LABEL = "skip-bot-review"


def apply_skip_bot_review_label(full_repo: str, pr_url: str) -> bool:
    """Label a propagation PR so the review bots skip it.

    A parent-version bump is mechanical and identical across every consumer, so a
    full bot review on each one is pure spend. The label is the org-wide opt-out
    honoured by CodeRabbit, PR-Agent/Gemini and Sourcery, and is provisioned by
    repo-settings/config.json.

    Applied as a separate step rather than via ``gh pr create --label``: gh resolves
    labels *before* creating the PR, so an unlabelled repo would fail PR creation
    outright and break propagation for that consumer. Here a missing label costs a
    warning and nothing else.

    Returns:
        True if the label was attached.
    """
    result = run_gh(
        ["pr", "edit", pr_url, "--repo", full_repo, "--add-label", SKIP_BOT_REVIEW_LABEL],
        check=False,
    )
    if result.returncode == 0:
        print(f"Labelled '{SKIP_BOT_REVIEW_LABEL}'")
        return True
    print(
        f"::warning::Could not apply '{SKIP_BOT_REVIEW_LABEL}' to {pr_url}: "
        f"{result.stderr.strip()} (PR stands; bots may review it)"
    )
    return False


def create_pr_and_auto_merge(
    full_repo: str,
    repo_dir: Path,
    branch: str,
    title: str,
    body: str,
    auto_merge_config: dict,
) -> dict:
    """Push branch, create PR, and optionally enable auto-merge.

    Args:
        full_repo: Full repo name
        repo_dir: Local clone directory
        branch: Branch name to push
        title: PR title
        body: PR body
        auto_merge_config: Dict with 'enabled' key

    Returns:
        Result dict from make_result().
    """
    # Push branch
    print(f"Pushing branch {branch}...")
    result = run_git(["push", "-u", "origin", branch], cwd=repo_dir, check=False)
    if result.returncode != 0:
        print(f"::warning::Failed to push: {result.stderr}")
        return make_result(STATUS_ERROR, error=f"Push failed: {result.stderr.strip()}")
    print("Push successful")

    # Create PR
    print("Creating pull request...")
    result = run_gh(
        [
            "pr",
            "create",
            "--repo",
            full_repo,
            "--head",
            branch,
            "--title",
            title,
            "--body",
            body,
        ],
        check=False,
        cwd=repo_dir,
    )

    if result.returncode != 0:
        print(f"::warning::PR creation failed: {result.stderr}")
        return make_result(STATUS_ERROR, error=f"PR creation failed: {result.stderr.strip()}")

    pr_url = result.stdout.strip()
    print(f"PR created: {pr_url}")

    apply_skip_bot_review_label(full_repo, pr_url)

    # Attempt auto-merge if enabled
    if auto_merge_config["enabled"]:
        print(f"Auto-merge enabled for {full_repo}")
        enabled = auto_merge_pr(full_repo, pr_url)
        # A failed enable (e.g. an unhandled merge-queue rejection) must be a
        # distinct status, not STATUS_PR_CREATED — the latter is the legitimate
        # "auto-merge disabled by config" state and would silently mask a PR
        # that was created but never enqueued.
        status = STATUS_PR_AUTO_MERGE_ENABLED if enabled else STATUS_PR_AUTO_MERGE_FAILED
    else:
        print(f"Auto-merge disabled for {full_repo}, leaving PR open")
        status = STATUS_PR_CREATED

    return make_result(status, pr_url=pr_url)


def output_result(result: dict) -> None:
    """Print result as parseable JSON line for workflow consumption."""
    print(f"RESULT:{json.dumps(result)}")


def exit_with_result(result: dict) -> None:
    """Print result and exit with appropriate code."""
    output_result(result)
    success = result["status"] in (
        STATUS_PR_CREATED,
        STATUS_PR_AUTO_MERGE_ENABLED,
        STATUS_NO_CHANGES,
    )
    sys.exit(0 if success else 1)
