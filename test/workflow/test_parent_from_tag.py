"""The parent POMs from their Git tag, and the cache of what only the snapshot deploy resolves.

On the day of a cuioss-parent-pom release the new parent is in no cache and not yet in the
Google mirror, so a refusal (HTTP 429) from Maven Central failed the build. Every job that
resolves dependencies therefore takes a missing parent from its Git tag first. The step is
executed here against a local Git repository; it must never fail a build.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

WORKFLOWS = PROJECT_ROOT / ".github" / "workflows"
STEP_NAME = "Take the cuioss parent POMs from their Git tag"
PRIME_STEP = "Prime the Maven wrapper (retry a refused download)"
SOURCE = "https://github.com/cuioss/cuioss-parent-pom"
BETWEEN = "https://github.com/plan-marshall/pm-mcp-parent"
XMLNS = 'xmlns="http://maven.apache.org/POM/4.0.0"'

ROOT_POM = f"<project {XMLNS}><groupId>de.cuioss</groupId><artifactId>cui-parent-pom</artifactId><version>9.1.0</version></project>"
CHILD_POM = (
    f"<project {XMLNS}><parent><groupId>de.cuioss</groupId><artifactId>cui-parent-pom</artifactId>"
    "<version>9.1.0</version></parent><artifactId>cui-java-parent</artifactId></project>"
)

BETWEEN_POM = (
    f"<project {XMLNS}><parent><groupId>de.cuioss</groupId><artifactId>cui-java-parent</artifactId>"
    "<version>9.1.0</version></parent><groupId>de.planmarshall</groupId><artifactId>pm-mcp-parent</artifactId>"
    "<version>0.1.4</version></project>"
)
PM_CHILD = {"group": "de.planmarshall", "artifact": "pm-mcp-parent"}


def _jobs():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job, definition in (yaml.safe_load(path.read_text()).get("jobs") or {}).items():
            steps = definition.get("steps") or []
            if any(step.get("name") == STEP_NAME for step in steps):
                yield path.name, job, steps


JOBS = list(_jobs())


def _run_of(steps, name):
    return next(step for step in steps if step.get("name") == name)["run"]


def _git(repo, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)


@pytest.fixture
def source(tmp_path):
    """A stand-in for cuioss-parent-pom with the tag 9.1.0, and a tag 9.2.0 on the same content."""
    repo = tmp_path / "source"
    (repo / "cui-java-parent").mkdir(parents=True)
    (repo / "pom.xml").write_text(ROOT_POM)
    (repo / "cui-java-parent" / "pom.xml").write_text(CHILD_POM)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "release")
    _git(repo, "tag", "9.1.0")
    _git(repo, "tag", "9.2.0")
    return repo


@pytest.fixture
def between(tmp_path):
    """A stand-in for pm-mcp-parent: tag 0.1.4 inherits from cui-java-parent 9.1.0, 0.1.5 is on the same content."""
    repo = tmp_path / "between"
    repo.mkdir()
    (repo / "pom.xml").write_text(BETWEEN_POM)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "release")
    _git(repo, "tag", "0.1.4")
    _git(repo, "tag", "0.1.5")
    return repo


@pytest.fixture
def run(tmp_path, source, between):
    """Execute the step for a project with the given parent; returns (result, local repository)."""

    def _execute(artifact="cui-java-parent", version="9.1.0", group="de.cuioss", origin=source, pom=None, via=between):
        project, home = tmp_path / "project", tmp_path / "home"
        project.mkdir(exist_ok=True)
        home.mkdir(exist_ok=True)
        (project / "pom.xml").write_text(
            pom
            or f"<project {XMLNS}><parent><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
            f"<version>{version}</version></parent><artifactId>app</artifactId></project>"
        )
        script = _run_of(JOBS[0][2], STEP_NAME)
        assert script.count(SOURCE) == script.count(BETWEEN) == 1
        result = subprocess.run(
            ["bash", "-e", "-c", script.replace(SOURCE, str(origin)).replace(BETWEEN, str(via))],
            cwd=project,
            env={**os.environ, "HOME": str(home)},
            capture_output=True,
            text=True,
        )
        return result, home / ".m2" / "repository"

    return _execute


def test_step_is_in_every_resolving_job_and_identical():
    assert {(workflow, job) for workflow, job, _ in JOBS} == {
        ("reusable-maven-build.yml", "build"),
        ("reusable-maven-build.yml", "quarkus-alignment"),
        ("reusable-maven-build.yml", "sonar-build"),
        ("reusable-maven-integration-tests.yml", "test"),
    }
    assert len({_run_of(steps, STEP_NAME) for _, _, steps in JOBS}) == 1


@pytest.mark.parametrize(("workflow", "job", "steps"), JOBS, ids=[f"{w}:{j}" for w, j, _ in JOBS])
def test_step_runs_after_the_cache_restore_and_before_maven(workflow, job, steps):
    names = [step.get("name") for step in steps]
    assert names.index("Cache Maven packages") < names.index(PRIME_STEP)
    assert names[names.index(PRIME_STEP) + 1] == STEP_NAME, f"{workflow}:{job}"


def test_takes_all_poms_of_the_release_unchanged(run, source):
    result, repository = run()

    assert result.returncode == 0, result.stderr
    assert "took 2 POMs of cuioss-parent-pom 9.1.0" in result.stdout
    base = repository / "de" / "cuioss"
    child = base / "cui-java-parent" / "9.1.0" / "cui-java-parent-9.1.0.pom"
    root = base / "cui-parent-pom" / "9.1.0" / "cui-parent-pom-9.1.0.pom"
    assert child.read_bytes() == (source / "cui-java-parent" / "pom.xml").read_bytes()
    assert root.read_bytes() == (source / "pom.xml").read_bytes()


def test_a_cached_parent_is_left_alone(run, tmp_path):
    _, repository = run()
    result, _ = run(origin=tmp_path / "unreachable")

    assert result.returncode == 0
    assert "is cached" in result.stdout and "::warning::" not in result.stdout


@pytest.mark.parametrize(
    "parent",
    [
        {"version": "9.1-SNAPSHOT"},
        {"version": "--upload-pack=touch pwned"},
        {"version": "../../heads/main"},
        {"version": "${revision}"},
        {"artifact": "spring-boot-starter-parent", "group": "org.springframework.boot"},
        {"artifact": "some-other-parent"},
        {"pom": f"<project {XMLNS}><artifactId>app</artifactId></project>"},
    ],
    ids=["snapshot", "option", "path", "property", "foreign", "other-cuioss", "no-parent"],
)
def test_does_nothing_for_any_other_parent(run, tmp_path, parent):
    result, repository = run(origin=tmp_path / "unreachable", **parent)

    assert result.returncode == 0, result.stderr
    assert "::warning::" not in result.stdout, "git must not even be asked"
    assert not repository.exists()


@pytest.mark.parametrize("version", ["9.9.9", "9.2.0"], ids=["no-such-tag", "tag-of-another-version"])
def test_a_missing_or_wrong_tag_warns_and_never_fails(run, version):
    result, repository = run(version=version)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("::warning::") and len(result.stdout.strip().splitlines()) == 1
    assert not repository.exists()


def test_a_project_below_pm_mcp_parent_gets_the_cuioss_poms(run, tmp_path):
    result, repository = run(version="0.1.4", **PM_CHILD)

    assert result.returncode == 0, result.stderr
    assert "took 2 POMs of cuioss-parent-pom 9.1.0" in result.stdout
    assert (repository / "de" / "cuioss" / "cui-java-parent" / "9.1.0" / "cui-java-parent-9.1.0.pom").is_file()
    assert not (repository / "de" / "planmarshall").exists(), "its registry serves pm-mcp-parent itself"


def test_a_cached_pm_mcp_parent_is_read_instead_of_its_tag(run, tmp_path):
    cached = tmp_path / "home" / ".m2" / "repository" / "de" / "planmarshall" / "pm-mcp-parent" / "0.1.4"
    cached.mkdir(parents=True)
    (cached / "pm-mcp-parent-0.1.4.pom").write_text(BETWEEN_POM)
    result, _ = run(version="0.1.4", via=tmp_path / "unreachable", **PM_CHILD)

    assert result.returncode == 0, result.stderr
    assert "took 2 POMs of cuioss-parent-pom 9.1.0" in result.stdout


@pytest.mark.parametrize("version", ["0.9.9", "0.1.5"], ids=["no-such-tag", "tag-of-another-version"])
def test_a_missing_or_wrong_tag_of_pm_mcp_parent_warns_and_never_fails(run, version):
    result, repository = run(version=version, **PM_CHILD)

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("::warning::") and len(result.stdout.strip().splitlines()) == 1
    assert not repository.exists()


@pytest.mark.parametrize("version", ["0.1-SNAPSHOT", "--upload-pack=touch pwned", "../../heads/main"])
def test_the_version_of_pm_mcp_parent_is_checked_before_git_is_asked(run, tmp_path, version):
    result, repository = run(version=version, via=tmp_path / "unreachable", **PM_CHILD)

    assert result.returncode == 0, result.stderr
    assert "::warning::" not in result.stdout, "git must not even be asked"
    assert not repository.exists()


def test_an_unreadable_pom_never_fails(run):
    result, _ = run(pom="<project")

    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout


# ---- What only the snapshot deploy resolves -------------------------------------------------


@pytest.fixture
def deploy_steps():
    return yaml.safe_load((WORKFLOWS / "reusable-maven-build.yml").read_text())["jobs"]["deploy-snapshot"]["steps"]


def _named(steps, name):
    return next(step for step in steps if step.get("name") == name)


def test_deploy_cache_does_not_collide_with_the_build_cache(deploy_steps):
    build = _named(deploy_steps, "Cache Maven packages")["with"]
    restore = _named(deploy_steps, "Restore the artifacts only the deploy resolves")["with"]
    store = _named(deploy_steps, "Store the artifacts only the deploy resolves")
    assert restore["path"] == store["with"]["path"] == "~/.m2-deploy", "never ~/.m2, which holds settings.xml"
    assert restore["key"] == store["with"]["key"]
    assert restore["key"].startswith(restore["restore-keys"])
    # restore-keys match by prefix: neither cache may be found under the other one's
    assert not restore["key"].startswith(build["restore-keys"])
    assert not build["key"].startswith(restore["restore-keys"])


def test_deploy_cache_steps_enclose_the_maven_calls(deploy_steps):
    names = [step.get("name") or "" for step in deploy_steps]
    maven = [i for i, step in enumerate(deploy_steps) if "./mvnw" in (step.get("run") or "")]
    assert names.index("Cache Maven packages") < names.index("Add them to the Maven repository") < min(maven)
    assert max(maven) < names.index("Collect the artifacts only the deploy resolves")
    for name in ("Collect the artifacts only the deploy resolves", "Store the artifacts only the deploy resolves"):
        assert re.search(
            r"!cancelled\(\) && steps\.deploy-cache\.outputs\.cache-hit != 'true'", _named(deploy_steps, name)["if"]
        )


def test_collects_only_what_the_deploy_downloaded(deploy_steps, tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "RUNNER_TEMP": str(tmp_path)}
    repository, delta = tmp_path / ".m2" / "repository", tmp_path / ".m2-deploy"

    def write(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)

    def shell(name):
        subprocess.run(
            ["bash", "-e", "-c", _named(deploy_steps, name)["run"]], env=env, check=True, capture_output=True
        )

    write(repository / "g" / "built" / "1" / "built-1.jar")
    write(delta / "g" / "publisher" / "1" / "publisher-1.jar")
    shell("Add them to the Maven repository")
    assert (repository / "g" / "publisher" / "1" / "publisher-1.jar").is_file(), "the restored artifact is usable"

    os.utime(tmp_path / "deploy-resolve-start", (1, 1))
    for restored in repository.rglob("*.jar"):
        os.utime(restored, (0, 0))
    for new in (
        "g/signer/2/signer-2.jar",
        "g/signer/3/signer-3.jar.lastUpdated",
        "g/signer/resolver-status.properties",
        "g/signer/maven-metadata-central.xml",
        "own/app/1.0-SNAPSHOT/app-1.0-SNAPSHOT.jar",
    ):
        write(repository / new)
    write(tmp_path / ".m2" / "settings.xml")
    shell("Collect the artifacts only the deploy resolves")

    assert {p.relative_to(delta).as_posix() for p in delta.rglob("*") if p.is_file()} == {
        "g/publisher/1/publisher-1.jar",
        "g/signer/2/signer-2.jar",
    }
