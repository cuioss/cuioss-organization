"""The Maven site deployment of a release must not delete what else a consumer publishes.

The site is deployed into the same cuioss.github.io folder a consumer publishes its
benchmark pages and its test reports to, and the deploy action deletes whatever the site
does not contain. The benchmark history exists nowhere else, so every release used to
reset the trend.
"""

import importlib.util
import sys
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

RELEASE = PROJECT_ROOT / ".github" / "workflows" / "reusable-maven-release.yml"
ASSEMBLE_REPORTS = PROJECT_ROOT / ".github" / "actions" / "assemble-test-reports" / "assemble-reports.py"
DEPLOY_ACTION = "JamesIves/github-pages-deploy-action@"


def _clean_excludes():
    workflow = yaml.safe_load(RELEASE.read_text(encoding="utf-8"))
    steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps") or []
        if str(step.get("uses", "")).startswith(DEPLOY_ACTION)
    ]
    assert len(steps) == 1, "expected exactly one site deployment step with the expected action"
    return steps[0]["with"].get("clean-exclude", "").splitlines()


def _is_kept(directory):
    """Whether a top-level directory is protected, contents included.

    For one path segment without a slash, fnmatch and rsync agree on `*` and `[0-9]`.
    """
    return any(
        fnmatchcase(directory, pattern.removeprefix("/").removesuffix("/***"))
        for pattern in _clean_excludes()
        if pattern.startswith("/") and pattern.endswith("/***")
    )


def _report_dirname(report_name):
    spec = importlib.util.spec_from_file_location("assemble_reports", ASSEMBLE_REPORTS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._make_timestamped_name(report_name)


def test_site_deploy_keeps_the_benchmarks_directory():
    assert _is_kept("benchmarks")


@pytest.mark.parametrize("report_name", ["integration-tests", "e-2-e-playwright", "it"])
def test_site_deploy_keeps_the_directories_the_report_action_creates(report_name):
    assert _is_kept(_report_dirname(report_name))


@pytest.mark.parametrize("directory", ["css", "en", "apidocs", "guide-2026", "notes-2026-12-25", "old-benchmarks"])
def test_site_deploy_still_cleans_directories_of_an_earlier_site(directory):
    assert not _is_kept(directory)
