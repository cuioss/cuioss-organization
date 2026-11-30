"""Every reusable workflow must fit inside the permissions its caller example grants.

A called workflow can only RESTRICT the caller's GITHUB_TOKEN, never escalate it.
The moment a job requests a permission the caller does not grant, GitHub rejects
the run with a startup failure before any job executes -- in the consumer's repo,
after a release, with nothing in this repo having failed.

That shipped in v0.21.0: reusable-maven-build.yml's conclusion job gained
`actions: read` for the #243 guard, and all 19 Maven consumers went
startup_failure on their propagation PRs. The same is true of a `workflow_call`
secret declared `required` that the caller does not pass, and of a required input
the caller omits: GitHub refuses the run before scheduling anything.

This is a STATIC check, and deliberately so. The failure is decided from the two
files alone — GitHub intersects what the callee asks for with what the caller
grants — so reading both of them catches every instance of the class, in this
repo's own PR, which is the outcome #251 asks for. A runtime probe would have to
build something real in every reusable workflow, and would report the same two
declarations one release later.

The check reads the callee's permissions at BOTH levels. A called workflow
declares them per job *and* at the top of the file, and GitHub applies the
caller's grant to both; reading only the job blocks is how a top-level escalation
would slip through.
"""

import re
import sys
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

WORKFLOWS = PROJECT_ROOT / ".github" / "workflows"
EXAMPLES = PROJECT_ROOT / "docs" / "workflow-examples"
README = PROJECT_ROOT / "README.adoc"


def _load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _call_part(doc):
    """The `workflow_call` block of a reusable workflow, whatever PyYAML made of `on`."""
    on = doc.get("on", doc.get(True)) or {}
    return on.get("workflow_call") or {} if isinstance(on, dict) else {}


class Caller(NamedTuple):
    """One documented caller job: the example file and what it grants the callee."""

    example: Path
    reusable: Path
    permissions: dict
    secrets: dict
    inputs: dict


def _caller_pairs():
    """Build a Caller for every documented caller job.

    A caller may set `permissions:` on the calling JOB, which overrides the
    workflow-level block entirely -- that is the form the dependabot/scorecards
    examples use. Reading only the top-level block reports grants that are
    actually made.
    """
    pairs = []
    for example in sorted(EXAMPLES.glob("*.yml")):
        doc = _load(example)
        top = doc.get("permissions") or {}
        for job in (doc.get("jobs") or {}).values():
            uses = job.get("uses", "") if isinstance(job, dict) else ""
            if "cuioss/cuioss-organization/.github/workflows/" not in uses:
                continue
            name = uses.split("/")[-1].split("@")[0]
            target = WORKFLOWS / name
            if target.exists():
                granted = job.get("permissions")
                pairs.append(
                    Caller(
                        example=example,
                        reusable=target,
                        permissions=granted if isinstance(granted, dict) else top,
                        secrets=job.get("secrets") or {},
                        inputs=job.get("with") or {},
                    )
                )
    return pairs


def _remember(requested, permissions):
    """Union one permissions block into `requested`, keeping the stronger level."""
    for scope, level in permissions.items():
        if requested.get(scope) != "write":
            requested[scope] = level


def _requested(reusable_doc):
    """Union of permissions every level of the reusable workflow asks for.

    Both the workflow-level `permissions:` block and each job's block are subject
    to the caller's grant, so a caller must cover the union.
    """
    requested = {}
    top = reusable_doc.get("permissions")
    if isinstance(top, dict):
        _remember(requested, top)
    for job in (reusable_doc.get("jobs") or {}).values():
        perms = job.get("permissions") if isinstance(job, dict) else None
        if isinstance(perms, dict):
            _remember(requested, perms)
    return requested


def _required_secrets(reusable_doc):
    """Names of the `workflow_call` secrets the callee marks `required: true`."""
    secrets = _call_part(reusable_doc).get("secrets") or {}
    return sorted(name for name, spec in secrets.items() if isinstance(spec, dict) and spec.get("required"))


def _required_inputs(reusable_doc):
    """Names of the `workflow_call` inputs the callee marks `required: true`."""
    inputs = _call_part(reusable_doc).get("inputs") or {}
    return sorted(name for name, spec in inputs.items() if isinstance(spec, dict) and spec.get("required"))


PAIRS = _caller_pairs()
IDS = [f"{c.reusable.name}<-{c.example.name}" for c in PAIRS]


def test_every_reusable_workflow_has_a_caller_example():
    """A reusable workflow with no documented caller cannot be contract-checked."""
    covered = {c.reusable.name for c in PAIRS}
    all_reusable = {p.name for p in WORKFLOWS.glob("reusable-*.yml")}
    assert all_reusable - covered == set(), f"no caller example for: {sorted(all_reusable - covered)}"


@pytest.mark.parametrize("caller", PAIRS, ids=IDS)
def test_caller_example_grants_every_permission_the_workflow_requests(caller):
    requested = _requested(_load(caller.reusable))
    missing = sorted(s for s in requested if s not in caller.permissions)
    assert not missing, (
        f"{caller.reusable.name} requests {missing} but {caller.example.name} does not grant it. "
        "GitHub rejects such a run with a startup failure before any job executes; "
        "add it to the caller example (and tell consumers), or drop the request."
    )


@pytest.mark.parametrize("caller", PAIRS, ids=IDS)
def test_caller_example_grants_a_sufficient_level(caller):
    """read is not enough where a job asks for write."""
    for scope, level in _requested(_load(caller.reusable)).items():
        if level == "write" and caller.permissions.get(scope) == "read":
            pytest.fail(f"{caller.reusable.name} needs {scope}: write but {caller.example.name} grants read")


@pytest.mark.parametrize("caller", PAIRS, ids=IDS)
def test_caller_example_passes_every_required_secret(caller):
    missing = [name for name in _required_secrets(_load(caller.reusable)) if name not in caller.secrets]
    assert not missing, (
        f"{caller.reusable.name} declares {missing} as required secrets but {caller.example.name} "
        "does not pass them; GitHub fails the run before any job executes"
    )


@pytest.mark.parametrize("caller", PAIRS, ids=IDS)
def test_caller_example_passes_every_required_input(caller):
    missing = [name for name in _required_inputs(_load(caller.reusable)) if name not in caller.inputs]
    assert not missing, (
        f"{caller.reusable.name} declares {missing} as required inputs but {caller.example.name} "
        "does not pass them; GitHub fails the run before any job executes"
    )


def test_the_permission_check_can_actually_fail():
    """Negative control: a guard that cannot fail is worthless."""
    granted = {"contents": "read"}
    requested = {"contents": "read", "actions": "read"}
    assert sorted(s for s in requested if s not in granted) == ["actions"]


def test_a_top_level_request_is_seen():
    """Negative control for the v0.21.0 blind spot: job blocks alone miss the workflow block."""
    doc = {
        "permissions": {"contents": "read", "actions": "write"},
        "jobs": {"a": {"permissions": {"contents": "read"}}},
    }
    assert _requested(doc) == {"contents": "read", "actions": "write"}


def test_the_stronger_level_wins():
    """A job asking write must not be reported as read because the top level says read."""
    doc = {"permissions": {"contents": "read"}, "jobs": {"a": {"permissions": {"contents": "write"}}}}
    assert _requested(doc)["contents"] == "write"


def test_the_required_declarations_are_read():
    """Negative control for the secret/input helpers."""
    doc = {"on": {"workflow_call": {"inputs": {"x": {"required": True}}, "secrets": {"S": {"required": True}}}}}
    assert _required_inputs(doc) == ["x"]
    assert _required_secrets(doc) == ["S"]
    assert _required_inputs({}) == [] and _required_secrets({}) == []


# --- README snippet ---------------------------------------------------------------
#
# README.adoc shows the Maven caller a reader copies. It must grant exactly what the
# example fixture grants, or the docs teach a caller that the test above rejects --
# which is how the snippet came to have no `permissions:` block at all (#251).

YAML_BLOCK = re.compile(r"\[source,yaml\]\n----\n(.*?)\n----", re.DOTALL)


def _readme_snippet(workflow_name):
    """The first YAML snippet in README.adoc that calls `workflow_name`, parsed."""
    for block in YAML_BLOCK.findall(README.read_text(encoding="utf-8")):
        if workflow_name in block:
            return yaml.safe_load(block)
    raise AssertionError(f"README.adoc has no YAML snippet calling {workflow_name}")


def test_the_readme_snippet_grants_what_the_maven_example_grants():
    readme = _readme_snippet("reusable-maven-build.yml")
    example = _load(EXAMPLES / "maven-build-caller.yml")
    assert readme["permissions"] == example["permissions"]


def test_the_readme_snippet_check_can_actually_fail():
    """The extractor finds a real snippet, and a reduced grant would be caught."""
    readme = _readme_snippet("reusable-maven-build.yml")
    assert readme["permissions"].get("actions") == "read"
    without_actions = {scope: level for scope, level in readme["permissions"].items() if scope != "actions"}
    assert without_actions != _load(EXAMPLES / "maven-build-caller.yml")["permissions"]


# --- Push trigger of the build callers --------------------------------------------
#
# A branch is built by its pull_request run. A caller that lists feature, fix or
# chore branches in `on.push.branches` starts a run on the first push, before any PR
# exists, and that run builds the commit a second time once the PR run starts. The
# gate backs this up (project.yml ci.push-builds), but the trigger is the cheapest
# layer: no run starts at all.

BUILD_REUSABLES = ("reusable-maven-build.yml", "reusable-npm-build.yml", "reusable-pyprojectx-verify.yml")
WORKING_BRANCH_PREFIXES = ("feature/", "fix/", "chore/", "bugfix/", "hotfix/")


def _push_branches(doc):
    on = doc.get("on", doc.get(True)) or {}
    push = on.get("push") if isinstance(on, dict) else None
    return list((push or {}).get("branches") or [])


def _build_callers():
    callers = []
    for example in sorted(EXAMPLES.glob("*.yml")):
        doc = _load(example)
        uses = [j.get("uses", "") for j in (doc.get("jobs") or {}).values() if isinstance(j, dict)]
        if any(u.split("/")[-1].split("@")[0] in BUILD_REUSABLES for u in uses):
            callers.append((example, doc))
    return callers


def _working_branch_patterns(branches):
    return [b for b in branches if b.lstrip("!").startswith(WORKING_BRANCH_PREFIXES)]


def test_there_are_build_callers_to_check():
    """Guards against the glob matching nothing and the test below passing vacuously."""
    assert {c[0].name for c in _build_callers()} >= {
        "maven-build-caller.yml",
        "npm-build-caller.yml",
        "pyprojectx-verify-caller.yml",
    }


@pytest.mark.parametrize("example,doc", _build_callers(), ids=lambda v: v.name if hasattr(v, "name") else "doc")
def test_build_caller_does_not_push_trigger_working_branches(example, doc):
    branches = _push_branches(doc)
    assert "main" in branches, f"{example.name} must keep building pushes to main"
    assert _working_branch_patterns(branches) == [], (
        f"{example.name} lists {_working_branch_patterns(branches)} in on.push.branches: "
        "a branch is built by its pull_request run, and a push run on the first push races the PR"
    )


def test_the_working_branch_check_can_actually_fail():
    """Negative control: the patterns the check exists to catch are caught, others are not."""
    assert _working_branch_patterns(["main", "feature/*", "fix/*", "chore/*", "!chore/orchestrator-ledger"]) == [
        "feature/*",
        "fix/*",
        "chore/*",
        "!chore/orchestrator-ledger",
    ]
    assert _working_branch_patterns(["main", "release/*", "dependabot/**"]) == []


def _pull_request_branches(doc):
    on = doc.get("on", doc.get(True)) or {}
    pull_request = on.get("pull_request") if isinstance(on, dict) else None
    return (pull_request or {}).get("branches")


def _covers_release_pull_requests(push_branches, pull_request_branches):
    """A caller that builds pushes to `release/*` must also build PRs into it.

    Feature branches are not in the push list, so a PR from one into a maintenance
    branch such as release/v1_EE8 is built by its pull_request run or not at all.
    No `branches` filter on pull_request means every base, which covers it.
    """
    if "release/*" not in push_branches:
        return True
    return pull_request_branches is None or "release/*" in pull_request_branches


@pytest.mark.parametrize("example,doc", _build_callers(), ids=lambda v: v.name if hasattr(v, "name") else "doc")
def test_build_caller_builds_pull_requests_into_release_branches(example, doc):
    assert _covers_release_pull_requests(_push_branches(doc), _pull_request_branches(doc)), (
        f"{example.name} builds pushes to release/* but its pull_request trigger does not match release/*: "
        "a PR from a feature branch into a maintenance branch would get no build at all"
    )


def test_the_release_pull_request_check_can_actually_fail():
    """Negative control, and the two accepted shapes."""
    assert not _covers_release_pull_requests(["main", "release/*"], ["main"])
    assert _covers_release_pull_requests(["main", "release/*"], ["main", "release/*"])
    assert _covers_release_pull_requests(["main", "release/*"], None)
    assert _covers_release_pull_requests(["main", "dependabot/**"], ["main"])
