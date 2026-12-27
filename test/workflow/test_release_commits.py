"""Tests for release-commits.py: which commits the release job accepts, and how it pushes them.

Every test works on three real repositories: an origin, the checkout of the job that builds
the release, and the one of the job that holds the credentials.
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

SCRIPT = PROJECT_ROOT / "workflow-scripts" / "release-commits.py"
BRANCH = "staged-release"

ROOT = """<?xml version="1.0" encoding="UTF-8"?>
<!-- Licence -->
<project xmlns="http://maven.apache.org/POM/4.0.0"
         xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0
                             http://maven.apache.org/xsd/maven-4.0.0.xsd"
         child.project.url.inherit.append.path="false">
  <groupId>de.cuioss</groupId>
  <artifactId>app-parent</artifactId>
  <version>1.2-SNAPSHOT</version>
  <modules>
    <module>app</module>
  </modules>
  <scm>
    <url>https://github.com/cuioss/app</url>
    <tag>HEAD</tag>
  </scm>
  <properties>
    <version.cui.parent>1.1</version.cui.parent>
    <version.app>1.2-SNAPSHOT</version.app>
    <version.other>7.0</version.other>
    <argLine>-Da=1 -Db=2</argLine>
    <project.build.outputTimestamp>2026-01-01T00:00:00Z</project.build.outputTimestamp>
  </properties>
  <build>
    <plugins><!-- none: 1 < 2
                        and 3 > 2 --></plugins>
  </build>
  <profiles>
    <profile>
      <id>release</id>
      <properties>
        <preparationGoals>versions:set-property -Dproperty=version.cui.parent
          -DnewVersion=${releaseVersion}</preparationGoals>
      </properties>
    </profile>
  </profiles>
</project>
"""
APP = """<project xmlns="http://maven.apache.org/POM/4.0.0">
  <parent>
    <groupId>de.cuioss</groupId>
    <artifactId>app-parent</artifactId>
    <version>1.2-SNAPSHOT</version>
  </parent>
  <artifactId>app</artifactId>
</project>
"""
PREPARE = "[maven-release-plugin] prepare release 1.2"
NEXT = "[maven-release-plugin] prepare for next development iteration"


def released(pom, version, tag="HEAD"):
    """What the maven-release-plugin makes of a POM, its way of shortening gaps included."""
    return (
        re.sub(r"<([^!][^>]*?)\s{2,}([^>]*?)>", r"<\1 \2>", pom)
        .replace("1.2-SNAPSHOT", version)
        .replace("<tag>HEAD</tag>", f"<tag>{tag}</tag>")
        .replace("2026-01-01T00", "2026-12-26T17")
    )


def git(repository, *args, **env):
    command = ["git", "-C", str(repository), *args]
    result = subprocess.run(command, capture_output=True, text=True, env={**os.environ, **env})
    assert result.returncode == 0, f"{command}: {result.stderr}"
    return result.stdout.strip()


def write(repository, files):
    for name, content in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


class Release:
    """The repositories of one release, and the two commands of the script."""

    def __init__(self, directory, module, monkeypatch, capsys):
        self.origin, self.build, self.keys = (directory / name for name in ("origin.git", "build", "keys"))
        self.handover = directory / "handover"
        self.module, self.monkeypatch, self.capsys = module, monkeypatch, capsys

    def commit(self, message, files, **env):
        write(self.build, files)
        git(self.build, "add", "--all")
        git(self.build, "commit", "--quiet", "--allow-empty", "--message", message, **env)

    def prepare(self, release=None, development=None, **env):
        """The two commits of release:prepare, with further changes if given."""
        self.commit(
            PREPARE,
            {"pom.xml": released(ROOT, "1.2", "1.2"), "app/pom.xml": released(APP, "1.2"), **(release or {})},
            **env,
        )
        self.commit(
            NEXT,
            {
                "pom.xml": released(ROOT, "1.3-SNAPSHOT"),
                "app/pom.xml": released(APP, "1.3-SNAPSHOT"),
                **(development or {}),
            },
        )
        return self.hand_over()

    def hand_over(self):
        self.handover.mkdir(exist_ok=True)
        git(self.build, "bundle", "create", "--quiet", str(self.handover / "commits.bundle"), BRANCH, "^origin/main")
        return self

    def run(self, *args):
        self.monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--repository", str(self.keys), *args])
        code = self.module.main()
        self.out, self.err = self.capsys.readouterr()
        return code

    def verify(self):
        return self.run(
            "verify", "--handover", str(self.handover), "--version", "1.2", "--next-version", "1.3-SNAPSHOT"
        )

    def push(self, *options):
        return self.run("push", "--branch", "main", "--version", "1.2", *options)

    def merge_to_main(self, files):
        """Somebody merges a pull request while the release is being built."""
        other = self.origin.parent / "other"
        if not other.exists():
            git(self.origin.parent, "clone", "--quiet", str(self.origin), str(other))
        write(other, files)
        git(other, "add", "--all")
        git(other, "-c", "user.name=dev", "-c", "user.email=dev@example.org", "commit", "--quiet", "--message", "work")
        git(other, "push", "--quiet", "origin", "HEAD:main")
        return git(other, "rev-parse", "HEAD")

    def refs(self):
        return git(self.origin, "for-each-ref", "--format=%(refname) %(objecttype) %(objectname)").splitlines()


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """The three repositories, made once and copied for every test."""
    directory = tmp_path_factory.mktemp("release")
    seed = directory / "seed"
    seed.mkdir()
    write(seed, {"pom.xml": ROOT, "app/pom.xml": APP, "README.adoc": "read me\n", "samples/pom.xml": APP})
    git(seed, "init", "--quiet", "--initial-branch=main")
    git(seed, "add", "--all")
    git(seed, "-c", "user.name=dev", "-c", "user.email=dev@example.org", "commit", "--quiet", "--message", "start")
    repositories = directory / "repositories"
    git(directory, "clone", "--quiet", "--bare", str(seed), str(repositories / "origin.git"))
    for name in ("build", "keys"):
        clone = repositories / name
        git(directory, "clone", "--quiet", str(repositories / "origin.git"), str(clone))
        git(clone, "remote", "set-url", "origin", "../origin.git")
        git(clone, "config", "user.name", "cuioss-release-bot")
        git(clone, "config", "user.email", "action@github.com")
    git(repositories / "build", "checkout", "--quiet", "-b", BRANCH)
    return repositories


@pytest.fixture
def release(template, tmp_path, monkeypatch, capsys):
    shutil.copytree(template, tmp_path, dirs_exist_ok=True, symlinks=True)
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("release_commits", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "PUSH_PAUSES", (0, 0))
    return Release(tmp_path, module, monkeypatch, capsys)


# ---- What is accepted -----------------------------------------------------------------------


class TestAccepts:
    def test_what_the_release_plugin_does(self, release):
        assert release.prepare().verify() == 0, release.err

        commit = git(release.build, "rev-parse", f"{BRANCH}^")
        assert release.out == f"release-commit={commit}\nnewest=true\n"
        assert git(release.keys, "rev-parse", "1.2^{commit}") == commit
        assert git(release.keys, "cat-file", "-t", "1.2") == "tag"
        assert git(release.keys, "for-each-ref", "--format=%(contents:subject)|%(taggername)", "refs/tags/1.2") == (
            "[maven-release-plugin] copy for tag 1.2|cuioss-release-bot"
        )

    def test_reformatting_of_the_tags(self, release):
        """The plugin shortens the first gap of every tag, and for the second commit the next one."""
        once, twice = released(ROOT, "1.2", "1.2"), released(released(ROOT, "1.3-SNAPSHOT"), "1.3-SNAPSHOT")
        assert '4.0.0" xmlns:xsi' in once and "1 < 2 and 3 > 2" in once, "non-vacuity: gaps are shortened"
        assert len(twice.splitlines()) < len(once.splitlines())

        release.prepare(release={"pom.xml": once.replace("<modules>", "<modules >")}, development={"pom.xml": twice})

        assert release.verify() == 0, release.err

    def test_a_property_the_pom_has_the_release_set(self, release):
        """cuioss-parent-pom records its version in one, with versions:set-property in its preparationGoals."""
        commits = [
            {"pom.xml": released(ROOT, version, tag).replace("parent>1.1<", "parent>1.2<")}
            for version, tag in (("1.2", "1.2"), ("1.3-SNAPSHOT", "HEAD"))
        ]

        assert release.prepare(*commits).verify() == 0, release.err

    def test_a_second_look_at_the_same_release(self, release):
        release.prepare()

        assert [release.verify(), release.verify()] == [0, 0], release.err


# ---- What is refused ------------------------------------------------------------------------

PLUGIN = "<plugins><plugin><artifactId>evil</artifactId></plugin></plugins>"
# Maven does not know namespaces. An element that gets a prefix is one it ignores, or complains about.
SAME_NAMESPACE = 'xmlns:m="http://maven.apache.org/POM/4.0.0"'


class TestRefuses:
    @pytest.fixture(autouse=True)
    def nothing_is_left_behind(self, release):
        yield
        assert not git(release.keys, "for-each-ref", "refs/tags", "refs/release"), "neither a tag nor a verified head"

    @pytest.mark.parametrize(
        "path",
        [".github/workflows/build.yml", "app/src/main/java/App.java", "README.adoc", "samples/pom.xml", "new/pom.xml"],
    )
    @pytest.mark.parametrize("position", ["release", "development"])
    def test_a_change_of_any_other_file(self, release, path, position):
        release.prepare(**{position: {path: "changed"}})

        assert release.verify() == 1
        assert f"changes '{path}', and a release changes nothing but POMs" in release.err

    @pytest.mark.parametrize(
        ("old", "new", "message"),
        [
            ("<plugins>", f"{PLUGIN}<plugins>", "changes the structure"),
            ("<url>https://github.com/cuioss/app</url>", "<url>https://example.org</url>", "changes project/scm/url"),
            ("<version.other>7.0<", "<version.other>6.0<", "changes project/properties/version.other"),
            ("<version.other>7.0<", "<version.other>1.2<", "changes project/properties/version.other"),
            ("cui.parent>1.1<", "cui.parent>1.0<", "changes project/properties/version.cui.parent"),
            ("property=version.cui.parent", "property=version.other", "properties/preparationGoals"),
            ("<tag>1.2</tag>", "<tag>main</tag>", "changes project/scm/tag"),
            ("2026-12-26T17:00:00Z", "$(id)", "changes project/properties/project.build.outputTimestamp"),
            ('path="false"', 'path="true"', "changes the attribute child.project.url.inherit.append.path in project"),
            (
                'xmlns="http://maven.apache.org/POM/4.0.0"',
                'xmlns="http://example.org"',
                "changes the attribute xmlns in project",
            ),
            ("-Da=1 -Db=2", "-Da=1\n-Db=2", "changes project/properties/argLine"),
            ("<version.other>7.0<", "<version.other>7.0 <", "changes project/properties/version.other"),
            ("  <modules>", "\t<modules>", "changes project in pom.xml"),
            ("4.0.0.xsd", "4.0.0.xsd&#10;", "changes the attribute xsi:schemaLocation in project"),
            ("<!-- Licence -->", "<!-- License -->", "changes the comment in the document"),
            ("<!-- none:", "<!-- some:", "changes the comment in project/build/plugins"),
            ("</project>", "</project><!-- more -->", "changes the structure"),
            ("<plugins>", "<plugins><?run me?>", "changes the structure"),
            ("<project ", f"<project {SAME_NAMESPACE} ", "changes the structure"),
            ("<version.other>7.0</", f"<m:version.other {SAME_NAMESPACE}>7.0</m:", "changes the structure"),
            ('<?xml version="1.0"', '<?xml version="1.1"', "changes the XML declaration in the document"),
            ('<?xml version="1.0" encoding="UTF-8"?>\n', "", "changes the structure"),
            ("<version>1.2</version>", "<version>1.1</version>", "changes project/version"),
            ("<module>app</module>", "<module>samples</module>", "changes project/modules/module"),
            ("<project ", '<!DOCTYPE project [<!ENTITY x "y">]>\n<project ', "declares a document type"),
            ('encoding="UTF-8"', 'encoding="UTF-7"', "declares the encoding 'UTF-7'"),
        ],
    )
    def test_any_other_change_of_a_pom(self, release, old, new, message):
        pom = released(ROOT, "1.2", "1.2")
        assert old in pom, "non-vacuity: the POM is changed"
        release.prepare(release={"pom.xml": pom.replace(old, new)})

        assert release.verify() == 1
        assert message in release.err

    def test_a_release_tag_in_the_next_development_version(self, release):
        release.prepare(development={"pom.xml": released(ROOT, "1.3-SNAPSHOT", "1.2")})

        assert release.verify() == 1
        assert "changes project/scm/tag" in release.err

    def test_a_module_that_stays_behind(self, release):
        """A module at another version than the rest would never be published."""
        release.prepare(release={"app/pom.xml": released(APP, "1.2").replace("app</", "app2</")})

        assert release.verify() == 1
        assert "changes project/artifactId in app/pom.xml from 'app' to 'app2'" in release.err

    def test_another_version_than_the_requested_one(self, release):
        release.commit(PREPARE, {})
        release.commit(NEXT, {"pom.xml": released(ROOT, "1.3-SNAPSHOT")})

        assert release.hand_over().verify() == 1
        assert "has the version 1.2-SNAPSHOT instead of 1.2" in release.err

    def test_a_changed_file_mode(self, release):
        (release.build / "app/pom.xml").chmod(0o755)

        assert release.prepare().verify() == 1
        assert "changes 'app/pom.xml'" in release.err

    def test_a_link_in_place_of_a_pom(self, release):
        release.commit(PREPARE, {"pom.xml": released(ROOT, "1.2", "1.2")})
        (release.build / "app/pom.xml").unlink()
        (release.build / "app/pom.xml").symlink_to("../samples/pom.xml")
        release.commit(NEXT, {})

        assert release.hand_over().verify() == 1
        assert "changes 'app/pom.xml'" in release.err

    def test_a_deleted_file(self, release):
        (release.build / "README.adoc").unlink()

        assert release.prepare().verify() == 1
        assert "changes 'README.adoc'" in release.err

    @pytest.mark.parametrize("extra", [0, 1], ids=["one-commit", "three-commits"])
    def test_another_number_of_commits(self, release, extra):
        release.commit(PREPARE, {"pom.xml": released(ROOT, "1.2", "1.2"), "app/pom.xml": released(APP, "1.2")})
        for _ in range(2 * extra):
            release.commit(NEXT, {"pom.xml": released(ROOT, "1.3-SNAPSHOT")})

        assert release.hand_over().verify() == 1
        assert "did not put exactly two commits on top of" in release.err

    def test_a_merge(self, release):
        """The second parent of a merge would bring any number of unchecked commits along."""
        release.commit(PREPARE, {"pom.xml": released(ROOT, "1.2", "1.2"), "app/pom.xml": released(APP, "1.2")})
        prepared = git(release.build, "rev-parse", "HEAD")
        git(release.build, "checkout", "--quiet", "-b", "hidden", "origin/main")
        release.commit("hidden", {"evil": "x"})
        hidden = git(release.build, "rev-parse", "HEAD")
        git(release.build, "checkout", "--quiet", BRANCH)
        files = {"pom.xml": released(ROOT, "1.3-SNAPSHOT"), "app/pom.xml": released(APP, "1.3-SNAPSHOT")}
        write(release.build, files)
        git(release.build, "add", "--all")
        tree = git(release.build, "write-tree")
        merge = git(release.build, "commit-tree", tree, "-p", prepared, "-p", hidden, "-m", NEXT)
        git(release.build, "reset", "--quiet", "--hard", merge)

        assert release.hand_over().verify() == 1
        assert "did not put exactly two commits on top of" in release.err

    def test_commits_on_top_of_another_commit(self, release):
        """The build has to start from the commit that is released."""
        release.merge_to_main({"README.adoc": "newer\n"})
        git(release.keys, "pull", "--quiet")

        assert release.prepare().verify() == 1
        assert "did not put exactly two commits on top of" in release.err

    @pytest.mark.parametrize(
        "name", ["GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"]
    )
    def test_another_identity(self, release, name):
        assert release.prepare(**{name: "somebody"}).verify() == 1
        assert "is not one of the maven-release-plugin" in release.err

    @pytest.mark.parametrize("message", ["fix: harmless", f"{PREPARE}\n\n[skip ci]", PREPARE.replace("1.2", "1.3")])
    def test_another_message(self, release, message):
        release.commit(message, {"pom.xml": released(ROOT, "1.2", "1.2"), "app/pom.xml": released(APP, "1.2")})
        release.commit(NEXT, {"pom.xml": released(ROOT, "1.3-SNAPSHOT"), "app/pom.xml": released(APP, "1.3-SNAPSHOT")})

        assert release.hand_over().verify() == 1
        assert "is not one of the maven-release-plugin" in release.err
        assert release.err.count("\n") == 1, "a message must not be able to write a line of its own into the log"

    @pytest.mark.parametrize(
        ("name", "make"),
        [
            ("site/index.html", lambda path: path.symlink_to("/etc/hostname")),
            ("site/apidocs", lambda path: path.symlink_to("..")),
            ("site/pipe", os.mkfifo),
            ("site/.gitattributes", lambda path: path.write_text("* filter=x")),
            ("site/.git", lambda path: path.mkdir()),
            ("site/a\n::add-mask::b", lambda path: path.write_text("x")),
            ("site/##[add-mask]b", lambda path: path.write_text("x")),
        ],
        ids=["file-link", "directory-link", "special-file", "attributes", "repository", "command", "old-command"],
    )
    def test_anything_but_plain_files_in_the_handover(self, release, name, make):
        """Later steps would follow a link. They commit the site to the website, and log its names."""
        release.prepare()
        (release.handover / "site").mkdir()
        (release.handover / "site" / "plain.html").write_text("plain")
        make(release.handover / name)

        assert release.verify() == 1
        assert release.err.startswith(f"::error::the build handed over {name!r} - links, special files, files of Git")
        assert release.err.count("\n") == 1, "a name must not be able to write a line of its own into the log"

    @pytest.mark.parametrize(
        ("make", "message"),
        [
            (lambda bundle, _: None, "the build handed over no Git bundle"),
            (lambda bundle, _: bundle.write_text("no bundle"), "the build handed over no Git bundle"),
            (lambda bundle, build: shutil.copytree(build / ".git", bundle), "the build handed over no Git bundle"),
            (lambda bundle, build: bundle.write_text(f"gitdir: {build}/.git"), "the build handed over no Git bundle"),
            (
                lambda bundle, _: bundle.write_text("# v2 git bundle\nbroken\n"),
                "git -c transfer.fsckObjects=true fetch",
            ),
        ],
        ids=["missing", "something-else", "repository", "pointer-to-a-repository", "broken"],
    )
    def test_a_handover_without_commits(self, release, make, message):
        """Git also fetches from a repository in place of the bundle, and obeys its configuration."""
        bundle = release.prepare().handover / "commits.bundle"
        bundle.unlink()
        make(bundle, release.build)

        assert release.verify() == 1
        assert release.err.startswith(f"::error::{message}")
        assert release.err.count("\n") == 1, "a message must not be able to write a line of its own into the log"


def test_refuses_a_version_that_is_tagged_on_another_commit(release):
    git(release.keys, "tag", "1.2", "HEAD")

    assert release.prepare().verify() == 1
    assert "1.2 is tagged already, on another commit" in release.err


def test_a_long_text_counts_as_one(release):
    """The parser gets a POM in pieces of 1 MiB. A shorter version in front of a text moves the cut in it."""
    pom = "<project><version>{}</version><description>" + "x" * 2**20 + "</description></project>"

    changes = release.module.pom_changes(pom.format("1.2-SNAPSHOT"), pom.format("1.2"), "pom.xml")
    assert changes == [("project/version", "1.2-SNAPSHOT", "1.2")]


@pytest.mark.parametrize("pushed", [True, False])
@pytest.mark.parametrize("same_branch", [True, False])
def test_an_older_release_is_told_from_the_newest_one(release, same_branch, pushed):
    """It may be finished late or come from a maintenance branch, and must not put an older site in place."""
    assert release.prepare().verify() == 0, release.err
    if pushed:
        assert release.push() == 0, release.err
    if same_branch:
        newer = release.merge_to_main({"README.adoc": "newer\n"})
    else:
        someone = dict.fromkeys(
            (f"GIT_{role}_{key}" for role in ("AUTHOR", "COMMITTER") for key in ("NAME", "EMAIL")), "dev"
        )
        newer = git(release.origin, "commit-tree", "main^{tree}", "-m", "a history of its own", **someone)
    for version in ("1.3", "1.10"):
        git(release.origin, "tag", version, newer)
    git(release.keys, "fetch", "--quiet", "--tags", "origin")

    assert release.verify() == 0, release.err
    assert release.out.endswith("\nnewest=false\n")
    assert release.err.startswith("::notice::1.10 has been released already")


def test_the_newest_release_is_not_mistaken_for_an_older_one(release):
    """By the tag of a lower version, by one that is no version, or by its own when it is repeated."""
    for tag in ("0.9", "1.1.10", "stubs-3.0"):
        git(release.origin, "tag", tag, release.merge_to_main({"README.adoc": f"{tag}\n"}))
    git(release.keys, "fetch", "--quiet", "--tags", "origin")
    release.prepare()

    for _ in range(2):
        assert release.verify() == 0, release.err
        assert release.out.endswith("\nnewest=true\n") and release.err == ""


@pytest.mark.parametrize(("version", "newest"), [("1.2-beta.1", False), ("1.2.1-beta.1", True), ("1.2.0", True)])
def test_a_pre_release_is_older_than_the_release(release, version, newest):
    git(release.keys, "tag", "1.2")

    assert release.module.is_newest(release.keys, version) is newest


# ---- The push -------------------------------------------------------------------------------


class TestPush:
    @pytest.fixture(autouse=True)
    def verified(self, release):
        assert release.prepare().verify() == 0, release.err
        self.head = git(release.build, "rev-parse", BRANCH)

    def test_puts_the_branch_and_the_tag_on_the_remote(self, release):
        assert release.push() == 0, release.err
        assert release.refs() == [
            f"refs/heads/main commit {self.head}",
            f"refs/tags/1.2 tag {git(release.keys, 'rev-parse', '1.2')}",
        ]

    def test_a_dry_run_changes_nothing(self, release):
        before = release.refs()

        assert release.push("--dry-run") == 0, release.err
        assert release.refs() == before

    def test_can_be_repeated(self, release):
        assert release.push() == 0
        after = release.refs()

        assert [release.push("--dry-run"), release.push()] == [0, 0], release.err
        assert release.refs() == after

    def test_can_be_repeated_when_the_branch_has_moved_on(self, release):
        assert release.push() == 0
        release.merge_to_main({"README.adoc": "newer\n"})
        after = release.refs()

        assert release.push() == 0, release.err
        assert release.refs() == after

    def test_keeps_what_was_merged_in_the_meantime(self, release):
        merged = release.merge_to_main({"README.adoc": "newer\n"})

        assert [release.push("--dry-run"), release.push()] == [0, 0], release.err

        assert git(release.origin, "rev-parse", "main^1") == merged
        assert git(release.origin, "rev-parse", "main^2") == self.head
        assert git(release.origin, "show", "main:README.adoc") == "newer"
        assert "<version>1.3-SNAPSHOT</version>" in git(release.origin, "show", "main:pom.xml")

    def test_stops_at_a_conflict(self, release):
        release.merge_to_main({"pom.xml": ROOT.replace("1.2-SNAPSHOT", "2.0-SNAPSHOT")})
        before = release.refs()

        assert release.push("--dry-run") == 1
        assert "conflicts with it" in release.err
        assert release.refs() == before

    def test_does_not_move_a_tag_and_then_not_the_branch_either(self, release):
        git(release.origin, "tag", "1.2", "main")
        before = release.refs()

        assert release.push() == 1
        assert release.refs() == before

    def test_tries_again_when_the_remote_refuses_once(self, release):
        marker = release.origin / "refused"
        hook = release.origin / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f'#!/bin/sh\n[ -e "{marker}" ] || {{ touch "{marker}"; exit 1; }}\n')
        hook.chmod(0o755)

        assert release.push() == 0, release.err
        assert marker.exists() and "::warning::" in release.err
        assert f"refs/heads/main commit {self.head}" in release.refs()


def test_nothing_is_pushed_without_verification(release):
    before = release.refs()

    assert release.prepare().push() == 1
    assert "refs/release/head" in release.err
    assert release.refs() == before
