"""Tests for the Sonar organization the npm build passes to the scanner."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

# Add parent to path to access conftest
sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

WORKFLOW = PROJECT_ROOT / ".github/workflows/reusable-npm-build.yml"


def _organization(workdir: Path, project_key: str) -> str:
    """Run the step's own script in ``workdir`` and return the organization it writes."""
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["sonar-build"]["steps"]
    script = next(step["run"] for step in steps if step.get("id") == "sonar-org")
    output = workdir / "github-output"
    subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=workdir,
        env={"PATH": os.environ["PATH"], "PROJECT_KEY": project_key, "GITHUB_OUTPUT": str(output)},
        check=True,
    )
    return output.read_text()


@pytest.mark.parametrize(
    "properties",
    [
        "sonar.projectKey=cuioss_demo\nsonar.organization=cuioss-github\nsonar.sources=src\n",
        "sonar.organization = cuioss-github \n",
        "sonar.organization=cuioss-github",
    ],
)
def test_the_properties_file_wins_over_the_key_prefix(temp_dir, properties):
    (temp_dir / "sonar-project.properties").write_text(properties)

    assert _organization(temp_dir, "cuioss_demo") == "organization=cuioss-github\n"


@pytest.mark.parametrize("properties", [None, "sonar.sources=src\n", "#sonar.organization=other\n"])
def test_the_key_prefix_is_the_fallback(temp_dir, properties):
    if properties is not None:
        (temp_dir / "sonar-project.properties").write_text(properties)

    assert _organization(temp_dir, "plan-marshall_demo") == "organization=plan-marshall\n"
