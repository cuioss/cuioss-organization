"""The Maven site deployment of a release must not delete the published benchmarks.

The site is deployed into the same cuioss.github.io folder a consumer publishes its
benchmark pages to, and the deploy action deletes whatever the site does not contain. The
benchmark history exists nowhere else, so every release used to reset the trend.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

RELEASE = PROJECT_ROOT / ".github" / "workflows" / "reusable-maven-release.yml"
DEPLOY_ACTION = "JamesIves/github-pages-deploy-action@"


def _site_deploy_steps():
    workflow = yaml.safe_load(RELEASE.read_text(encoding="utf-8"))
    return [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
        if str(step.get("uses", "")).startswith(DEPLOY_ACTION)
    ]


def test_site_deploy_keeps_the_benchmarks_directory():
    steps = _site_deploy_steps()

    assert steps, "the release workflow no longer deploys the site with the expected action"
    for step in steps:
        assert "/benchmarks/***" in step["with"].get("clean-exclude", "").splitlines()
