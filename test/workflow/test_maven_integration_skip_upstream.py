"""skip-upstream-checks appends the documented skip properties and nothing else.

The integration lane builds upstream modules with `-am`, so without the input it re-runs the unit
tests, frontend tests, lint and type check that the build lane already ran on the same commit. The
step body is run here with a `./mvnw` that records its argv, so the assertion is over the command
Maven actually receives — including the no-op case, where the argv must be byte for byte what it
was before the input existed.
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

WORKFLOW = PROJECT_ROOT / ".github" / "workflows" / "reusable-maven-integration-tests.yml"
STEP_NAME = "Validate and run Maven commands"
SKIP_ARGS = "-Dskip.surefire=true -Dskip.npm.test=true -Dskip.lint=true -Dskip.typecheck=true"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _doc():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _step():
    return next(s for s in _doc()["jobs"]["test"]["steps"] if s.get("name") == STEP_NAME)


def _run(tmp_path, skip, maven_args):
    """Run the step body with a recording ./mvnw and return the argv of every invocation."""
    log = tmp_path / "argv.log"
    log.write_text("")
    mvnw = tmp_path / "mvnw"
    mvnw.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$ARGV_LOG"\n')
    mvnw.chmod(0o755)

    output = tmp_path / "github_output"
    output.write_text("")
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "ARGV_LOG": str(log),
        "MAVEN_ARGS_INPUT": maven_args,
        "SKIP_UPSTREAM_CHECKS": skip,
    }
    env.pop("MAVEN_GITHUB_TOKEN", None)
    result = subprocess.run(["bash", "-e", "-c", _step()["run"]], cwd=tmp_path, capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    return log.read_text().splitlines()


def test_the_input_is_off_by_default():
    on = _doc().get("on", _doc().get(True)) or {}
    inputs = on["workflow_call"]["inputs"]
    assert inputs["skip-upstream-checks"]["type"] == "boolean"
    assert inputs["skip-upstream-checks"]["default"] is False


def test_off_leaves_the_command_unchanged(tmp_path):
    """No input, no extra arguments: the argv is what every existing caller already gets."""
    args = _run(tmp_path, "false", "verify -Pintegration-tests -pl integration-tests -am")
    assert args == ["-B --no-transfer-progress verify -Pintegration-tests -pl integration-tests -am"]


def test_on_appends_the_documented_properties(tmp_path):
    args = _run(tmp_path, "true", "verify -Pintegration-tests -pl integration-tests -am")
    assert args == [f"-B --no-transfer-progress verify -Pintegration-tests -pl integration-tests -am {SKIP_ARGS}"]


def test_on_applies_to_every_line(tmp_path):
    """A multi-line input is several invocations; each one gets the properties."""
    args = _run(tmp_path, "true", "install -DskipTests -pl dependencies-bom\nverify -pl integration-tests -am")
    assert len(args) == 2
    assert args[0].endswith(SKIP_ARGS)
    assert args[1].endswith(SKIP_ARGS)


def test_an_empty_line_still_runs_nothing(tmp_path):
    args = _run(tmp_path, "true", "\nverify -pl integration-tests -am\n")
    assert len(args) == 1
