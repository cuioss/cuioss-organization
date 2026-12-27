"""Tests for maven_pom.py: what a reactor consists of, read from Git without running Maven."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

sys.path.insert(0, str(PROJECT_ROOT / "workflow-scripts"))
from maven_pom import Module, PomError, annotation, git, parse_pom, reactor_modules, root_module, version_key

PROJECT = '<project xmlns="http://maven.apache.org/POM/4.0.0">{}</project>'
ROOT = PROJECT.format(
    "<groupId>de.cuioss</groupId><artifactId>app-parent</artifactId><version>1.2-SNAPSHOT</version>"
    "<packaging>pom</packaging><modules><module>core</module><module>tools/cli-pom.xml</module></modules>"
    "<profiles><profile><modules><module>extra</module></modules></profile></profiles>"
)
PARENT = (
    "<parent><groupId>de.cuioss</groupId><artifactId>app-parent</artifactId><version>1.2-SNAPSHOT</version></parent>"
)


@pytest.fixture
def repository(tmp_path):
    """A repository with a reactor of five POMs, one of them nested, one of them in a profile."""
    files = {
        "pom.xml": ROOT,
        "core/pom.xml": PROJECT.format(
            f"{PARENT}<artifactId>core</artifactId><packaging> pom </packaging>"
            "<modules><module>../core-api</module></modules>"
        ),
        "core-api/pom.xml": PROJECT.format(
            f"{PARENT}<groupId>de.cuioss.api</groupId><artifactId>core-api</artifactId>"
        ),
        "tools/cli-pom.xml": PROJECT.format(f"{PARENT}<artifactId> cli </artifactId>"),
        "extra/pom.xml": PROJECT.format(f"{PARENT}<artifactId>extra</artifactId>"),
        "unrelated/pom.xml": PROJECT.format(f"{PARENT}<artifactId>unrelated</artifactId>"),
    }
    commit(tmp_path, files, init=True)
    return tmp_path


def commit(repository, files, init=False):
    def run(*args):
        subprocess.run(["git", "-C", str(repository), *args], check=True, capture_output=True)

    if init:
        run("init", "--quiet", "--initial-branch=main")
    for name, content in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    run("add", "--all")
    run("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "--quiet", "--message", "x")


def test_finds_every_module_with_its_coordinates(repository):
    assert reactor_modules(repository) == [
        Module("pom.xml", "de.cuioss", "app-parent", "1.2-SNAPSHOT", "pom"),
        Module("core/pom.xml", "de.cuioss", "core", "1.2-SNAPSHOT", "pom"),
        Module("tools/cli-pom.xml", "de.cuioss", "cli", "1.2-SNAPSHOT"),
        Module("extra/pom.xml", "de.cuioss", "extra", "1.2-SNAPSHOT", optional=True),
        Module("core-api/pom.xml", "de.cuioss.api", "core-api", "1.2-SNAPSHOT"),
    ]


def test_the_root_project_can_be_read_without_the_others(repository):
    commit(repository, {"extra/pom.xml": PROJECT.format(f"{PARENT}<artifactId>${{name}}</artifactId>")})

    with pytest.raises(PomError):
        reactor_modules(repository)
    assert root_module(repository) == Module("pom.xml", "de.cuioss", "app-parent", "1.2-SNAPSHOT", "pom")


def test_reads_the_revision_and_not_the_working_tree(repository):
    old = git(repository, "rev-parse", "HEAD").strip()
    commit(repository, {"extra/pom.xml": PROJECT.format(f"{PARENT}<artifactId>renamed</artifactId>")})
    (repository / "extra/pom.xml").write_text("changed, but not committed")

    assert "renamed" in [module.artifact_id for module in reactor_modules(repository)]
    assert "extra" in [module.artifact_id for module in reactor_modules(repository, old)]


def test_a_module_listed_twice_is_reported_once(repository):
    commit(
        repository,
        {
            "extra/pom.xml": PROJECT.format(
                f"{PARENT}<artifactId>extra</artifactId><modules><module>../core</module><module>..</module></modules>"
            )
        },
    )

    assert len(reactor_modules(repository)) == 5


PLUGIN = (
    "<build><plugins><plugin><artifactId>central-publishing-maven-plugin</artifactId>"
    "<configuration>{}</configuration></plugin></plugins></build>"
)


@pytest.mark.parametrize(
    ("pom", "content", "optional"),
    [
        ("core/pom.xml", "<properties><skipPublishing>true</skipPublishing></properties>", {"core", "core-api"}),
        ("core/pom.xml", PLUGIN.format("<skipPublishing> true </skipPublishing>"), {"core", "core-api"}),
        ("core/pom.xml", "<properties><skipPublishing>false</skipPublishing></properties>", set()),
        ("core/pom.xml", "<properties><maven.deploy.skip>true</maven.deploy.skip></properties>", set()),
        (
            "pom.xml",
            PLUGIN.format("<excludeArtifacts><artifact>cli</artifact><artifact>core-api</artifact></excludeArtifacts>"),
            {"cli", "core-api"},
        ),
        (
            "pom.xml",
            PLUGIN.replace("central-publishing", "other").format("<excludeArtifacts><a>cli</a></excludeArtifacts>"),
            set(),
        ),
    ],
    ids=["property", "configuration", "false", "deploy-plugin", "excluded-by-the-root", "excluded-from-another-plugin"],
)
def test_knows_which_modules_are_not_published(repository, pom, content, optional):
    commit(repository, {pom: (repository / pom).read_text().replace("</project>", f"{content}</project>")})

    found = {module.artifact_id for module in reactor_modules(repository) if module.optional}
    assert found == {"extra", *optional}, "the one in a profile always is"


@pytest.mark.parametrize(
    ("lower", "higher"),
    [
        ("1.9.3", "1.10"),
        ("3.3", "3.3.1"),
        ("0.9.10", "1"),
        ("1.4.4", "2.0-SNAPSHOT"),
        ("2.4.0-SNAPSHOT", "2.4"),
        ("2.4.0-RC1", "2.4.0"),
        ("2.4-RC9", "2.4.0-RC10"),
        ("2.4.0-beta.2", "2.4.0-beta.10"),
        ("2.4.0-Beta.10", "2.4.0-RC1"),
        ("2.4.0-RC1", "2.4.1-beta"),
        ("2.4.0", "2.4.0-1beta"),
        ("v9.9", "0.1"),
        ("stubs-3.0", "0.0-beta.1"),
        ("0.0-beta.1", "0.0"),
    ],
)
def test_a_higher_version_is_told_from_a_lower_one(lower, higher):
    assert version_key(lower) < version_key(higher)


@pytest.mark.parametrize(("one", "other"), [("2.4", "2.4.0"), ("2.4.0", "2.4.0.0"), ("2.4-RC1", "2.4.0-rc1")])
def test_two_forms_of_a_version_are_none_higher_than_the_other(one, other):
    assert version_key(one) == version_key(other)


def test_directory_is_the_one_of_a_maven_repository():
    assert Module("pom.xml", "de.cuioss.test", "my.app", "1.0").directory == "de/cuioss/test/my.app/1.0"


@pytest.mark.parametrize(
    "pom",
    [
        "<groupId>${group}</groupId><artifactId>a</artifactId><version>1</version>",
        "<groupId>g</groupId><artifactId>a</artifactId><version>${revision}</version>",
        "<groupId>g</groupId><artifactId>a</artifactId>",
        "<groupId>g</groupId><version>1</version>",
        "<groupId>g</groupId><artifactId>../a</artifactId><version>1</version>",
        "<groupId>g</groupId><artifactId>a</artifactId><version>1\n2</version>",
        "<groupId>.g</groupId><artifactId>a</artifactId><version>1</version>",
        "<parent><groupId>g</groupId><artifactId>p</artifactId><version>1</version></parent>",
    ],
    ids=[
        "group-property",
        "version-property",
        "no-version",
        "no-artifact",
        "path",
        "line-break",
        "leading-dot",
        "artifact-is-not-inherited",
    ],
)
def test_refuses_coordinates_that_are_not_written_out(tmp_path, pom):
    commit(tmp_path, {"pom.xml": PROJECT.format(pom)}, init=True)

    with pytest.raises(PomError, match="has to be written out"):
        reactor_modules(tmp_path)


def test_refuses_a_module_without_pom(repository):
    commit(
        repository,
        {
            "extra/pom.xml": PROJECT.format(
                f"{PARENT}<artifactId>extra</artifactId><modules><module>gone</module></modules>"
            )
        },
    )

    with pytest.raises(PomError, match="extra/gone/pom.xml"):
        reactor_modules(repository)


def test_a_module_cannot_lead_out_of_the_repository(repository):
    commit(
        repository,
        {
            "extra/pom.xml": PROJECT.format(
                f"{PARENT}<artifactId>extra</artifactId><modules><module>../../outside</module></modules>"
            )
        },
    )

    with pytest.raises(PomError):
        reactor_modules(repository)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('<!DOCTYPE project [<!ENTITY v "1">]><project>&v;</project>', "document type"),
        ('<?xml version="1.0" encoding="UTF-16"?><project/>', "encoding 'UTF-16'"),
        ("<?xml version='1.0' encoding = 'latin1' ?><project/>", "encoding 'latin1'"),
        ("<project>", "not well-formed"),
        ("", "not well-formed"),
    ],
    ids=["entity", "utf-16", "latin-1", "truncated", "empty"],
)
def test_refuses_a_pom_maven_could_read_differently(text, message):
    with pytest.raises(PomError, match=f"some/pom.xml.*{message}"):
        parse_pom(text, "some/pom.xml")


@pytest.mark.parametrize(
    "declaration", ["", '<?xml version="1.0"?>', '<?xml version="1.0" encoding="utf-8"?>\n', "\ufeff"]
)
def test_accepts_utf_8_however_it_is_declared(declaration):
    assert parse_pom(f"{declaration}<project><name>Prüfung</name></project>", "pom.xml").findtext("name") == "Prüfung"


def test_refuses_bytes_that_are_not_utf_8(tmp_path):
    commit(tmp_path, {"pom.xml": "<project><name>Prüfung</name></project>".encode("latin-1")}, init=True)

    with pytest.raises(PomError, match="other than UTF-8"):
        reactor_modules(tmp_path)


def test_git_failure_names_the_command_and_the_reason(repository):
    with pytest.raises(PomError, match="git show HEAD:nowhere failed: .*nowhere"):
        git(repository, "show", "HEAD:nowhere")


def test_a_message_stays_one_command():
    """It may quote a file name of a build, and `::add-mask::` at the start of a line would be obeyed."""
    assert annotation("error", PomError("50 % of a\r\n::add-mask::b")) == "::error::50 %25 of a%0D%0A::add-mask::b"
