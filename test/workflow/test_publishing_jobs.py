"""No job that runs third-party code holds a key, and no job that holds a key runs any.

A Maven or npm build runs the code of its plugins and packages, and code that runs in a job
can read every secret of that job, from the environment or out of the runner's memory. The
keys in question open far more than the repository they are used in: one signing key and one
Sonatype token serve all repositories, and the release App may write to every one of them. So
a job builds without keys, and another one signs, publishes and pushes without building.

GitHub hands a job the secrets its definition mentions. A comparison is a mention, and an
index like `secrets[name]` mentions all of them. So the rule can be checked in the files.
"""

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT, STATUS_FUNCTION

WORKFLOWS = PROJECT_ROOT / ".github" / "workflows"
BUILD = "reusable-maven-build.yml"
RELEASE = "reusable-maven-release.yml"
INTEGRATION_TESTS = "reusable-maven-integration-tests.yml"
NPM_PUBLISH = "reusable-npm-publish.yml"

CENTRAL_SECRETS = {"OSS_SONATYPE_USERNAME", "OSS_SONATYPE_PASSWORD", "GPG_PRIVATE_KEY", "GPG_PASSPHRASE"}
RELEASE_APP = {"RELEASE_APP_ID", "RELEASE_APP_PRIVATE_KEY"}
# Neither publishes anything. The Sonar analysis is a part of the Maven build and needs its token.
NO_KEYS = {"GITHUB_TOKEN", "SONAR_TOKEN"}

EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
MENTION = re.compile(r"\bsecrets\b(?:\s*\.\s*(\w+)|\s*\[\s*'(\w+)'\s*\])?", re.IGNORECASE)
# `npm version` and `npm publish` run nothing but the scripts of the package itself, unless told to
# ignore them. `npm view` asks the registry, and `npm install -g npm@<version>` installs npm.
THIRD_PARTY = re.compile(
    r"\b(?:mvnw?|gradlew?|npx|pnpm|yarn|pw|uvx?|pipx?|pip3)\b"
    r"|\bnpm\s+(?!view\b|install -g npm@[\d.]+$|(?:version|publish)\b.*--ignore-scripts)",
    re.MULTILINE,
)


def _load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _mentions(node, is_expression=False):
    """The secrets a part of a workflow mentions, "*" standing for all of them."""
    if isinstance(node, dict):
        found = {"*"} if node.get("secrets") == "inherit" else set()
        return found.union(*(_mentions(value, key == "if") for key, value in node.items()))
    if isinstance(node, list):
        return set().union(*(_mentions(value) for value in node))
    expressions = [str(node)] if is_expression else EXPRESSION.findall(str(node))
    return {(m[1] or m[2] or "*").upper() for text in expressions for m in MENTION.finditer(text)}


def _script(step):
    """The commands of a step, without comments."""
    return re.sub(r"(?m)^\s*#.*$", "", str(step.get("run", "")))


def _run_step(step, values, cwd, **env):
    """Run a step as GitHub does when it names no shell: by `bash -e`, with its expressions filled in."""

    def fill(text):
        return EXPRESSION.sub(lambda match: values[match[1].strip()], str(text))

    return subprocess.run(
        ["bash", "-e", "-c", fill(step["run"])],
        capture_output=True,
        text=True,
        cwd=cwd,
        env={**os.environ, **{key: fill(value) for key, value in (step.get("env") or {}).items()}, **env},
    )


def _runs_third_party_code(job):
    return any(THIRD_PARTY.search(_script(step)) for step in job.get("steps") or [])


def _restores_a_cache(job):
    """Whether the job reads a cache. A build may have written it, so it is as good as a build."""
    for step in job.get("steps") or []:
        uses, options = str(step.get("uses", "")), step.get("with") or {}
        if uses.startswith("actions/cache") or options.get("cache"):
            return True
        if uses.startswith("actions/setup-node@") and options.get("package-manager-cache") is not False:
            return True
    return False


def _needs(job):
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else needs


JOBS = [
    (path.name, name, job)
    for path in sorted(WORKFLOWS.glob("*.yml"))
    for name, job in (_load(path.name).get("jobs") or {}).items()
]
KEY_JOBS = [(workflow, name, job) for workflow, name, job in JOBS if _mentions(job) - NO_KEYS]
KEY_JOB_IDS = [f"{workflow}:{name}" for workflow, name, _ in KEY_JOBS]
THIRD_PARTY_JOBS = {(workflow, name) for workflow, name, job in JOBS if _runs_third_party_code(job)}

# Every job with a key that waits for a build, as (workflow, publishing job, building job).
PAIRS = [
    (workflow, name, needed)
    for workflow, name, job in KEY_JOBS
    for needed in _needs(job)
    if (workflow, needed) in THIRD_PARTY_JOBS
]
# Maven signs what goes to GitHub Packages, if maven-build.sign-artifacts is set. Its callers live in
# another organisation, which has none of these keys.
MAVEN_SIGNS = ("reusable-maven-github-packages-deploy.yml", "deploy")


# ---- The rule --------------------------------------------------------------------------------


def test_the_jobs_in_question_are_found():
    """Non-vacuity: wherever a job with a key takes something over, its origin is known to be a build."""
    taking_over = {(workflow, name) for workflow, name, job in KEY_JOBS if "actions/download-artifact@" in str(job)}
    assert taking_over and taking_over <= {(workflow, publishes) for workflow, publishes, _ in PAIRS}


@pytest.mark.parametrize(("workflow", "name", "job"), KEY_JOBS, ids=KEY_JOB_IDS)
def test_no_job_with_a_key_runs_third_party_code(workflow, name, job):
    if (workflow, name) == MAVEN_SIGNS:
        assert _mentions(job) == {"GPG_PRIVATE_KEY", "GPG_PASSPHRASE"}
        return
    assert not _runs_third_party_code(job), f"{workflow}:{name} runs a build and mentions {sorted(_mentions(job))}"
    assert not _restores_a_cache(job), f"{workflow}:{name} restores a cache and mentions {sorted(_mentions(job))}"


@pytest.mark.parametrize("workflow", sorted({workflow for workflow, _, _ in JOBS}))
def test_no_secret_is_given_to_all_jobs(workflow):
    """What the `env` of a workflow mentions is handed to each of its jobs."""
    assert not _mentions({key: value for key, value in _load(workflow).items() if key != "jobs"})


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        ({"steps": [{"env": {"A": "${{ secrets.X }}"}}]}, {"X"}),
        ({"steps": [{"env": {"A": "${{ secrets.X != '' }}"}}]}, {"X"}),
        ({"steps": [{"if": "secrets.x != ''"}]}, {"X"}),
        ({"env": {"A": "${{ secrets['X'] }} ${{ Secrets.Y }}"}}, {"X", "Y"}),
        ({"steps": [{"with": {"a": "${{ secrets[matrix.name] }}"}}]}, {"*"}),
        ({"steps": [{"run": "echo '${{ toJSON(secrets) }}'"}]}, {"*"}),
        ({"uses": "./a.yml", "secrets": "inherit"}, {"*"}),
        ({"steps": [{"run": "echo no secrets here", "env": {"A": "${{ github.token }}"}}]}, set()),
    ],
)
def test_every_form_of_a_mention_is_seen(job, expected):
    assert _mentions(job) == expected


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("./mvnw -B verify", True),
        ("npm ci --ignore-scripts", True),
        ("npm test", True),
        ("npx playwright install", True),
        ("npm publish", True),
        ("npm install -g npm@latest", True),
        ("npm install -g npm@11.19.1", False),
        ("npm publish --access public --ignore-scripts", False),
        ('if [ "$(npm view .@1.0 gitHead)" = "$(git rev-parse HEAD)" ]; then true; fi', False),
        ("npm version 1.0 --ignore-scripts\nnpm test", True),
        ("# ./mvnw is not called here\npython3 publish.py", False),
    ],
)
def test_third_party_code_is_recognised(script, expected):
    assert _runs_third_party_code({"steps": [{"run": script}]}) is expected


# ---- Between the two jobs --------------------------------------------------------------------


@pytest.mark.parametrize(("workflow", "publishes", "builds"), PAIRS)
def test_a_building_job_can_only_read(workflow, publishes, builds):
    job = _load(workflow)["jobs"][builds]
    checkouts = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert job["permissions"] == {"contents": "read"}
    assert checkouts and all(step["with"]["persist-credentials"] is False for step in checkouts)
    assert not _mentions(job)


def test_no_job_with_a_key_relies_on_what_a_build_computed():
    """A build that is compromised controls the outputs of its job."""
    used = {
        (workflow, name, output)
        for workflow, name, job in KEY_JOBS
        for needed, output in re.findall(r"needs\.([\w-]+)\.outputs\.([\w-]+)", str(job))
        if (workflow, needed) in THIRD_PARTY_JOBS
    }
    assert used == {(INTEGRATION_TESTS, "deploy-reports", "report-dirname")}, "checked below, before it is used"


@pytest.mark.parametrize(("workflow", "publishes", "builds"), PAIRS)
def test_what_is_taken_over_is_what_was_handed_over(workflow, publishes, builds):
    jobs = _load(workflow)["jobs"]

    def artifacts(name, action):
        return [step["with"] for step in jobs[name]["steps"] if str(step.get("uses", "")).startswith(action)]

    # An npm package is published as it is checked out, so there both are empty.
    downloads = artifacts(publishes, "actions/download-artifact@")
    uploads = [artifact["name"] for artifact in artifacts(builds, "actions/upload-artifact@")]
    assert uploads == [
        re.sub(r"needs\.\w+\.outputs", "steps.assemble-reports.outputs", download["name"]) for download in downloads
    ]
    for download in downloads:
        assert download["path"].startswith("${{ runner.temp }}/"), "never among the files of a checkout"


# ---- Maven Central ---------------------------------------------------------------------------


@pytest.mark.parametrize(("workflow", "command"), [(BUILD, "snapshot"), (RELEASE, "release")])
def test_the_publishing_secrets_reach_one_step(workflow, command):
    steps = [step for job in _load(workflow)["jobs"].values() for step in job.get("steps") or []]
    (step,) = [step for step in steps if _mentions(step) & CENTRAL_SECRETS]
    assert step["env"].items() >= {name: f"${{{{ secrets.{name} }}}}" for name in CENTRAL_SECRETS}.items()
    assert _script(step).split()[:3] == [
        "python3",
        ".cuioss-organization/workflow-scripts/publish-maven-central.py",
        command,
    ]


@pytest.mark.parametrize(("workflow", "job"), [(BUILD, "build-snapshot"), (RELEASE, "build-release")])
def test_maven_neither_signs_nor_uploads(workflow, job):
    steps = _load(workflow)["jobs"][job]["steps"]
    (deploy,) = [step for step in steps if re.search(r"\s(deploy|release:perform)\s", _script(step))]
    options = f"{_script(deploy)} {(deploy.get('env') or {}).get('MAVEN_ARGS', '')}".split()
    assert {"-Dgpg.skip=true", "-DskipUpload=true"} <= set(options)
    for step in steps:
        if str(step.get("uses", "")).startswith("actions/setup-java@"):
            assert not {"server-id", "gpg-private-key", "gpg-passphrase"} & set(step["with"])


def _release_steps():
    return _load(RELEASE)["jobs"]["release"]["steps"]


def test_nothing_irrevocable_happens_before_everything_is_checked():
    """A publication cannot be undone, and a published release has to be tagged."""
    expected = [
        "Take over the staged release",
        "Verify the release commits",
        "Check that the release can be pushed",
        "Sign and publish ",
        "Push the release commits and the tag ",
        "Deploy Maven Site",
        "Create GitHub Release",
    ]
    names = [str(step.get("name", "")) for step in _release_steps()]
    found = [prefix for name in names for prefix in expected if name.startswith(prefix)]
    assert found == expected


def test_the_build_commits_on_the_branch_the_script_expects():
    script = (PROJECT_ROOT / "workflow-scripts" / "release-commits.py").read_text(encoding="utf-8")
    (branch,) = re.findall(r'^BUILD_BRANCH = "(.+)"$', script, re.MULTILINE)
    commands = [_script(step) for step in _load(RELEASE)["jobs"]["build-release"]["steps"]]
    releasing = [command for command in commands if "release:prepare" in command]
    assert releasing, "non-vacuity"
    for command in releasing:
        assert re.findall(r"git checkout -b (\S+)", command.partition("release:prepare")[0]) == [branch]
    assert any(f'/commits.bundle" {branch} "^$GITHUB_SHA"' in command for command in commands)


def test_releases_of_a_repository_run_one_after_the_other():
    """Otherwise a newer one could overtake this one after release-commits.py has looked for it."""
    concurrency = _load(RELEASE)["jobs"]["release"]["concurrency"]
    assert "${{" not in concurrency["group"], "one group for all branches and versions"
    assert (concurrency["queue"], concurrency["cancel-in-progress"]) == ("max", False), "none may be cancelled"


def test_the_staged_release_is_there_as_long_as_the_job_can_be_repeated():
    """GitHub allows to re-run failed jobs for 30 days. Nothing else completes a release."""
    steps = _load(RELEASE)["jobs"]["build-release"]["steps"]
    (upload,) = [step for step in steps if str(step.get("uses", "")).startswith("actions/upload-artifact@")]
    assert upload["with"]["retention-days"] == 30


def test_the_release_job_has_the_whole_history():
    """To merge the release with what the branch got in the meantime."""
    checkouts = [step for step in _release_steps() if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert "repository" not in checkouts[0]["with"], "the repository that is released comes first"
    assert checkouts[0]["with"]["fetch-depth"] == 0


def test_the_dry_run_tries_what_is_pushed_later():
    dry_run, push = (step for step in _release_steps() if "release-commits.py push" in _script(step))
    assert _script(dry_run).split() == [*_script(push).split(), "--dry-run"]
    assert dry_run["env"] == push["env"]


def test_nothing_else_pushes():
    """release-commits.py pushes what it has verified, and never by force."""
    assert not re.search(r"git\s+push|push-action", str(_load(RELEASE)["jobs"]))


def test_the_site_never_overwrites_what_another_repository_has_published():
    """They all push to the same website, and the action pushes by force unless it is told not to."""
    (site,) = [step for step in _release_steps() if "github-pages-deploy-action@" in str(step.get("uses", ""))]
    assert site["with"]["force"] is False


def test_an_older_release_replaces_neither_the_site_nor_the_latest_release():
    """It is one that is finished late, or that comes from a maintenance branch."""
    (site,) = [step for step in _release_steps() if step.get("name") == "Deploy Maven Site"]
    assert "&& steps.commits.outputs.newest == 'true'" in site["if"]

    (release,) = [step for step in _release_steps() if step.get("name") == "Create GitHub Release"]
    assert release["with"]["make_latest"] == "${{ steps.commits.outputs.newest }}"
    assert "newest" not in release["if"], "the release itself is created"


def test_both_jobs_use_the_same_author():
    """release-commits.py refuses commits of another author than the one configured in its job."""
    jobs = _load(RELEASE)["jobs"]
    scripts = [
        step["run"]
        for job in ("build-release", "release")
        for step in jobs[job]["steps"]
        if step.get("name") == "Configure Git author"
    ]
    assert len(scripts) == 2 and scripts[0] == scripts[1]


# ---- Test reports ----------------------------------------------------------------------------


@pytest.fixture
def deploy_reports(tmp_path):
    """Runs a step of deploy-reports as GitHub would, in a workspace of its own."""
    steps = {
        step["name"]: step for step in _load(INTEGRATION_TESTS)["jobs"]["deploy-reports"]["steps"] if "name" in step
    }
    workspace = tmp_path / "workspace"
    (workspace / ".cuioss-organization").mkdir(parents=True)
    (workspace / ".cuioss-organization" / ".github").symlink_to(PROJECT_ROOT / ".github")

    def run(name, dirname, report_name="i t*"):
        values = {
            "runner.temp": str(tmp_path),
            "needs.test.outputs.report-dirname": dirname,
            "needs.config.outputs.pages-reference": "demo",
            # assemble-reports.py leaves out what must not be in the name of a directory
            "inputs.report-name": report_name,
            "inputs.max-report-runs": "2",
        }
        return _run_step(steps[name], values, workspace, GITHUB_STEP_SUMMARY=str(tmp_path / "summary.md"))

    run.workspace, run.reports, run.names = workspace, tmp_path / "reports", list(steps)
    return run


REPORT = "it-2026-12-26-1826-0730"


@pytest.mark.parametrize(
    ("files", "listed"),
    [
        (["failsafe-reports/it.xml", "logs/it.log"], ["failsafe-reports", "logs", "logs/it.log"]),
        (["failsafe-reports/it.xml"], ["failsafe-reports"]),
        (["index.html"], []),
        (["logs/deeper/it.log"], ["logs"]),
    ],
    ids=["reports-and-logs", "no-logs", "neither", "no-log-file"],
)
def test_the_summary_lists_what_the_report_has(tmp_path, files, listed):
    """Most callers collect no logs. That must not fail a job whose tests have passed."""
    for name in files:
        (tmp_path / REPORT / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / REPORT / name).write_text("x")
    steps = _load(INTEGRATION_TESTS)["jobs"]["test"]["steps"]
    step = next(step for step in steps if step.get("name") == "Generate step summary")
    values = {
        "steps.assemble-reports.outputs.report-dirname": REPORT,
        "steps.assemble-reports.outputs.report-dir": str(tmp_path / REPORT),
    }

    result = _run_step(step, values, tmp_path, GITHUB_STEP_SUMMARY=str(tmp_path / "summary.md"))

    assert result.returncode == 0, result.stderr
    summary = (tmp_path / "summary.md").read_text().splitlines()
    assert f"**Artifact:** `{REPORT}`" in summary
    assert summary[summary.index("**Contents:**") + 1 :] == [f"- `{name}`" for name in listed]


@pytest.mark.parametrize(
    ("dirname", "accepted"),
    [
        (REPORT, True),
        ("e-2-e-2026-12-26-1826-0730", False),
        (f"it-extra{REPORT[2:]}", False),
        (REPORT[2:], False),
        ("", False),
        ("it", False),
        (f"../{REPORT}", False),
        (f"{REPORT}/..", False),
        (f"{REPORT}\n[skip ci]", False),
        (f"$(id)-{REPORT}", False),
        (f"{REPORT}-1", False),
    ],
)
def test_a_report_is_named_as_the_report_action_names_it(deploy_reports, dirname, accepted):
    result = deploy_reports("Check the name of the report", dirname)
    assert (result.returncode == 0) is accepted, result.stdout


@pytest.mark.parametrize("name", ["e-2-e.playwright_1", " i t*\n", "Prüfung [1]", "a.c"])
def test_every_name_the_report_action_makes_is_accepted(deploy_reports, name):
    path = PROJECT_ROOT / ".github/actions/assemble-test-reports/assemble-reports.py"
    spec = importlib.util.spec_from_file_location("assemble_reports", path)
    action = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(action)
    dirname = action._make_timestamped_name(action._sanitize_name(name))

    assert deploy_reports("Check the name of the report", dirname, name).returncode == 0, dirname
    assert deploy_reports("Check the name of the report", dirname.replace(".", "x"), "a.c").returncode != 0


def test_the_name_of_the_report_is_checked_before_it_is_used(deploy_reports):
    assert deploy_reports.names[:2] == ["Harden the runner (Audit all outbound calls)", "Check the name of the report"]


@pytest.mark.parametrize(
    ("make", "accepted"),
    [
        (lambda report: (report / "a").mkdir(), True),
        (lambda report: (report / "link.html").symlink_to("/etc/hostname"), False),
        (lambda report: (report / "directory").symlink_to(".."), False),
        (lambda report: (report / ".git").mkdir(), False),
        (lambda report: (report / ".gitattributes").write_text("* filter=x"), False),
        (lambda report: (report / "a\n::add-mask::b").mkdir(), False),
        (lambda report: (report / "##[add-mask]b").write_text("x"), False),
        (lambda report: (report / os.fsdecode(b"\xff\n::add-mask::b")).write_text("x"), False),
    ],
    ids=[
        "plain",
        "file-link",
        "directory-link",
        "repository",
        "attributes",
        "command",
        "old-command",
        "command-after-invalid-utf-8",
    ],
)
def test_a_report_consists_of_plain_files(deploy_reports, make, accepted):
    report = deploy_reports.reports / REPORT
    report.mkdir(parents=True)
    (report / "index [1] #ä.html").write_text("report")
    try:
        make(report)
    except OSError as e:
        pytest.skip(f"this file system does not take the name: {e}")

    result = deploy_reports("Check that the report consists of plain files", REPORT)

    assert (result.returncode == 0) is accepted, result.stdout


@pytest.fixture
def pages(deploy_reports, tmp_path):
    """Makes the website with the given directories, and returns a git for its origin."""

    def git(*args):
        return subprocess.run(["git", *map(str, args)], check=True, capture_output=True, text=True).stdout

    def make(*directories):
        origin, clone = tmp_path / "pages.git", deploy_reports.workspace / "_pages-deploy"
        git("init", "--quiet", "--bare", "--initial-branch=main", origin)
        git("clone", "--quiet", origin, clone)
        for directory in directories:
            (clone / directory).mkdir(parents=True)
            (clone / directory / "index.html").write_text("old")
        git("-C", clone, "add", ".")
        git("-C", clone, "-c", "user.name=x", "-c", "user.email=x@example.org", "commit", "--quiet", "-m", "old")
        git("-C", clone, "push", "--quiet", "origin", "HEAD:main")
        return lambda *args: git("-C", origin, *args)

    return make


def test_a_report_is_published_and_the_oldest_one_removed(pages, deploy_reports, tmp_path):
    kept = (
        "demo/it-2026-02-01-0000-0000",
        "demo/it-2025-extra-2026-01-01-0000-0000",
        "demo/it-extra-2026-01-01-0000-0000",
        "demo/benchmarks",
        "other",
    )
    git = pages("demo/it-2026-01-01-0000-0000", *kept)
    (deploy_reports.reports / REPORT / "logs").mkdir(parents=True)
    (deploy_reports.reports / REPORT / "logs" / "it.log").write_text("new")

    for step in ("Deploy reports and cleanup old runs", "Commit and push reports"):
        result = deploy_reports(step, REPORT)
        assert result.returncode == 0, result.stderr

    assert git("ls-tree", "-r", "--name-only", "main").split() == [
        "demo/benchmarks/index.html",
        "demo/index.html",
        "demo/it-2025-extra-2026-01-01-0000-0000/index.html",
        "demo/it-2026-02-01-0000-0000/index.html",
        f"demo/{REPORT}/logs/it.log",
        "demo/it-extra-2026-01-01-0000-0000/index.html",
        "other/index.html",
    ]
    assert f"https://cuioss.github.io/demo/{REPORT}/" in (tmp_path / "summary.md").read_text()


def test_a_report_that_is_not_kept_is_not_announced(pages, deploy_reports, tmp_path):
    """A repeated deployment brings an old report. There may be enough newer ones by then."""
    git = pages("demo/it-2026-12-27-0000-0000", "demo/it-2026-12-28-0000-0000")
    (deploy_reports.reports / REPORT).mkdir(parents=True)
    (deploy_reports.reports / REPORT / "it.log").write_text("old")

    for step in ("Deploy reports and cleanup old runs", "Commit and push reports"):
        result = deploy_reports(step, REPORT)
        assert result.returncode == 0, result.stderr

    assert REPORT not in git("ls-tree", "-r", "--name-only", "main")
    assert f"::notice::{REPORT} is not published" in result.stdout
    assert not (tmp_path / "summary.md").exists()


def test_a_failed_deployment_of_the_report_is_reported():
    """`conclusion` is the check a branch rule requires, and the only one anybody looks at."""
    conclusion = _load(INTEGRATION_TESTS)["jobs"]["conclusion"]
    assert "deploy-reports" in conclusion["needs"]
    assert 'needs.deploy-reports.result }}" == "failure"' in conclusion["steps"][0]["run"]


# ---- npm -------------------------------------------------------------------------------------

# A registry that holds one version: its file has the commit the package was published from.
NPM = """#!/bin/sh
case "$1" in
  version) echo "{\\"version\\": \\"$2\\"}" > package.json ;;
  view) [ "$2 $3" = ".@1.1.0 gitHead" ] && cat "$REGISTRY" ;;
  publish) [ ! -e "$REGISTRY" ] && git rev-parse HEAD > "$REGISTRY" ;;
esac
"""


class NpmRelease:
    """The job `publish`, run as often as needed on the same commit, like a job that is repeated."""

    def __init__(self, directory):
        self.origin, self.registry = directory / "origin.git", directory / "registry"
        self.directory, self.attempts = directory, 0
        (directory / "bin").mkdir()
        (directory / "bin" / "npm").write_text(NPM)
        (directory / "bin" / "npm").chmod(0o755)
        self.git(directory, "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        self.released = self.merge({"package.json": '{"version": "1.0.0"}\n', "package-lock.json": "{}\n"})

    def git(self, repository, *args):
        command = ["git", "-C", str(repository), "-c", "user.name=dev", "-c", "user.email=dev@example.org", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    def merge(self, files):
        """Somebody merges a pull request."""
        clone = self.directory / "other"
        if not clone.exists():
            self.git(self.directory, "clone", "--quiet", str(self.origin), str(clone))
        for name, content in files.items():
            (clone / name).write_text(content)
        self.git(clone, "add", ".")
        self.git(clone, "commit", "--quiet", "-m", "work")
        self.git(clone, "push", "--quiet", "origin", "HEAD:main")
        return self.git(clone, "rev-parse", "HEAD")

    def attempt(self):
        """Run the job on a fresh checkout and return the result of its last step."""
        self.attempts += 1
        checkout = self.directory / f"checkout-{self.attempts}"
        self.git(self.directory, "clone", "--quiet", str(self.origin), str(checkout))
        self.git(checkout, "checkout", "--quiet", "-B", "main", self.released)
        env = {
            "PATH": f"{self.directory / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "REGISTRY": str(self.registry),
            "GITHUB_REF_NAME": "main",
        }
        steps = [step for step in _load(NPM_PUBLISH)["jobs"]["publish"]["steps"] if "run" in step]
        for step in steps:
            result = _run_step(step, {"steps.config.outputs.current-version": "1.1.0"}, checkout, **env)
            if result.returncode != 0:
                break
        return result

    def refs(self):
        return self.git(self.origin, "for-each-ref", "--format=%(refname) %(objectname)")


@pytest.fixture
def npm_release(tmp_path):
    return NpmRelease(tmp_path)


def test_an_npm_release_is_published_and_tagged(npm_release):
    result = npm_release.attempt()

    assert result.returncode == 0, result.stderr
    git, origin = npm_release.git, npm_release.origin
    assert npm_release.registry.read_text().strip() == npm_release.released
    assert git(origin, "rev-parse", "main") == git(origin, "rev-parse", "v1.1.0^{commit}")
    assert git(origin, "log", "--format=%s", "main") == "release: v1.1.0\nwork"
    assert git(origin, "show", "main:package.json") == '{"version": "1.1.0"}'


def test_a_repeated_npm_release_goes_on_where_it_failed(npm_release):
    """The package cannot be published twice, and what is published has to be tagged."""
    hook = npm_release.origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    before = npm_release.refs()

    assert npm_release.attempt().returncode != 0
    assert npm_release.registry.exists() and npm_release.refs() == before, "published, but not pushed"

    hook.unlink()
    result = npm_release.attempt()
    assert result.returncode == 0, result.stderr
    after = npm_release.refs()
    assert "refs/tags/v1.1.0" in after

    assert npm_release.attempt().returncode == 0
    assert npm_release.refs() == after


def test_an_npm_release_keeps_what_was_merged_in_the_meantime(npm_release):
    merged = npm_release.merge({"README.adoc": "newer\n"})

    result = npm_release.attempt()

    assert result.returncode == 0, result.stderr
    git, origin = npm_release.git, npm_release.origin
    assert git(origin, "rev-parse", "main^2") == merged
    assert git(origin, "rev-parse", "main^1") == git(origin, "rev-parse", "v1.1.0^{commit}")
    assert git(origin, "rev-parse", "v1.1.0^{commit}^") == npm_release.released


def test_an_older_npm_release_does_not_become_the_latest_one():
    """GitHub compares it with the others then. `true` would make it the latest one whenever the job is repeated."""
    steps = _load(NPM_PUBLISH)["jobs"]["publish"]["steps"]
    assert [step["with"]["make_latest"] for step in steps if step.get("name") == "Create GitHub Release"] == ["legacy"]


def test_the_npm_package_is_published_only_after_its_tests():
    jobs = _load(NPM_PUBLISH)["jobs"]
    assert "npm test" in [step.get("run") for step in jobs["test"]["steps"]]
    assert set(jobs["publish"]["needs"]) == {"guard", "test"}
    assert not STATUS_FUNCTION.search(jobs["publish"]["if"]), "a failed test has to skip the publication"
    assert jobs["publish"]["environment"] == "npm-publish", "npm's trusted publisher names it"
