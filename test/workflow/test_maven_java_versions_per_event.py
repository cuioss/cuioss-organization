"""A pull_request run may build a shorter Java matrix than main and the merge queue.

`maven-build.java-versions-pull-request` is resolved by read-project-config and selected once in
the `config` job. Both consumers read that one output — the `build` matrix and the `sonar-build`
decision that asks whether `maven-build.java-version` is in the matrix at all — so a shortened
pull-request matrix cannot leave the analysis waiting for a leg that is never built.

The selection itself is a shell body, so the tests below run it as the Actions runtime would,
not merely assert the YAML shape.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "reusable-maven-build.yml"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _doc():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _step(name):
    return next(s for s in _doc()["jobs"]["config"]["steps"] if s.get("name") == name)


def _run_select(tmp_path, **env):
    """Run the step body under `bash -e` (the Actions default) and return its outputs."""
    output = tmp_path / "github_output"
    output.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", _step("Select the Java matrix for this event")["run"]],
        capture_output=True,
        text=True,
        env={**os.environ, "GITHUB_OUTPUT": str(output), **env},
    )
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
    return result.returncode, outputs, result.stdout + result.stderr


FULL = '["21","25"]'
SHORTER = '["21"]'


@pytest.mark.parametrize("event", ["push", "merge_group", "workflow_dispatch"])
def test_every_other_event_keeps_the_full_list(tmp_path, event):
    """Only pull_request may be shortened: main and the queue must gate the whole list."""
    rc, outputs, log = _run_select(tmp_path, EVENT_NAME=event, PULL_REQUEST_VERSIONS=SHORTER, ALL_VERSIONS=FULL)
    assert rc == 0, log
    assert outputs["java-versions-matrix"] == FULL


def test_a_pull_request_uses_the_shorter_list(tmp_path):
    rc, outputs, log = _run_select(
        tmp_path, EVENT_NAME="pull_request", PULL_REQUEST_VERSIONS=SHORTER, ALL_VERSIONS=FULL
    )
    assert rc == 0, log
    assert outputs["java-versions-matrix"] == SHORTER


def test_an_unset_key_leaves_a_pull_request_unchanged(tmp_path):
    """read-project-config fills the PR list from java-versions, so this is the default path."""
    rc, outputs, log = _run_select(tmp_path, EVENT_NAME="pull_request", PULL_REQUEST_VERSIONS=FULL, ALL_VERSIONS=FULL)
    assert rc == 0, log
    assert outputs["java-versions-matrix"] == FULL
    assert "other events build" not in log


def test_the_config_job_publishes_the_selected_matrix():
    """The step is wired into the job output the consumers read, under a name of its own."""
    outputs = _doc()["jobs"]["config"]["outputs"]
    assert outputs["java-versions-matrix"] == "${{ steps.matrix.outputs.java-versions-matrix }}"


def test_both_consumers_read_the_selected_matrix():
    """The matrix and the sonar-build gate must not resolve the list independently."""
    text = WORKFLOW.read_text(encoding="utf-8")
    build_matrix = _doc()["jobs"]["build"]["strategy"]["matrix"]["version"]
    sonar_if = _doc()["jobs"]["sonar-build"]["if"]

    assert build_matrix == "${{ fromJson(needs.config.outputs.java-versions-matrix) }}"
    assert "contains(fromJson(needs.config.outputs.java-versions-matrix)" in sonar_if
    # Negative control: the unselected list is no longer a matrix or gate input anywhere.
    assert "fromJson(needs.config.outputs.java-versions)" not in text
