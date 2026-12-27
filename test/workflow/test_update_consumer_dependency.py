"""Tests for update-consumer-dependency.py."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

# Add parent to path to access conftest
sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT, run_script

# Add workflow-scripts to path
sys.path.insert(0, str(PROJECT_ROOT / "workflow-scripts"))

SCRIPT_PATH = PROJECT_ROOT / "workflow-scripts/update-consumer-dependency.py"


def _load_module():
    """Load update-consumer-dependency.py as a module for unit testing."""
    spec = importlib.util.spec_from_file_location("update_consumer_dependency", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- Sample POM content ---

PARENT_POM = """\
<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
    <modelVersion>4.0.0</modelVersion>
    <parent>
        <groupId>de.cuioss</groupId>
        <artifactId>cui-java-parent</artifactId>
        <version>1.4.2</version>
        <relativePath/>
    </parent>
    <artifactId>cui-java-tools</artifactId>
    <version>1.0.0-SNAPSHOT</version>
</project>
"""

PARENT_POM_SNAPSHOT = """\
<?xml version="1.0" encoding="UTF-8"?>
<project>
    <parent>
        <groupId>de.cuioss</groupId>
        <artifactId>cui-java-parent</artifactId>
        <version>1.5.0-SNAPSHOT</version>
    </parent>
</project>
"""

BOM_POM_WITH_PROPERTY = """\
<?xml version="1.0" encoding="UTF-8"?>
<project>
    <properties>
        <version.cui.test.juli.logger>2.1.2</version.cui.test.juli.logger>
        <version.cui.http>1.5.0</version.cui.http>
    </properties>
    <dependencyManagement>
        <dependencies>
            <dependency>
                <groupId>de.cuioss.test</groupId>
                <artifactId>cui-test-juli-logger</artifactId>
                <version>${version.cui.test.juli.logger}</version>
            </dependency>
        </dependencies>
    </dependencyManagement>
</project>
"""

BOM_POM_SNAPSHOT_PROPERTY = """\
<?xml version="1.0" encoding="UTF-8"?>
<project>
    <properties>
        <version.cui.http>1.6.0-SNAPSHOT</version.cui.http>
    </properties>
</project>
"""
QUARKUS_PARENT_POM = """\
<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
    <modelVersion>4.0.0</modelVersion>
    <parent>
        <groupId>de.cuioss</groupId>
        <artifactId>cui-quarkus-parent</artifactId>
        <version>1.7.0</version>
        <relativePath/>
    </parent>
    <artifactId>cui-reference-documentation</artifactId>
    <version>1.0.0-SNAPSHOT</version>
</project>
"""


class TestParentVersionUpdate:
    """Test update_parent_version function."""

    def test_updates_matching_parent(self):
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(PARENT_POM, "de.cuioss", "cui-java-parent", "1.4.4")
        assert old_ver == "1.4.2"
        assert "<version>1.4.4</version>" in updated
        assert "<version>1.4.2</version>" not in updated

    def test_already_current_version(self):
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(PARENT_POM, "de.cuioss", "cui-java-parent", "1.4.2")
        assert old_ver is None
        assert updated == PARENT_POM

    def test_different_artifact_no_match(self):
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(PARENT_POM, "de.cuioss", "cui-other-parent", "1.4.4")
        assert old_ver is None
        assert updated == PARENT_POM

    def test_different_group_no_match(self):
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(PARENT_POM, "org.other", "cui-java-parent", "1.4.4")
        assert old_ver is None
        assert updated == PARENT_POM

    def test_skips_snapshot_version(self):
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(PARENT_POM_SNAPSHOT, "de.cuioss", "cui-java-parent", "1.5.0")
        assert old_ver is None
        assert updated == PARENT_POM_SNAPSHOT

    def test_preserves_formatting(self):
        mod = _load_module()
        # Verify surrounding XML structure is preserved
        updated, old_ver = mod.update_parent_version(PARENT_POM, "de.cuioss", "cui-java-parent", "1.4.4")
        assert "<relativePath/>" in updated
        assert "<artifactId>cui-java-tools</artifactId>" in updated
        assert "<version>1.0.0-SNAPSHOT</version>" in updated


class TestUpdatePropertyVersion:
    """Test update_property_version function (direct property update)."""

    def test_updates_named_property(self):
        mod = _load_module()
        all_poms = {"/repo/bom/pom.xml": BOM_POM_WITH_PROPERTY}
        old_ver, updated = mod.update_property_version(all_poms, "version.cui.test.juli.logger", "2.2.0")
        assert old_ver == "2.1.2"
        assert "/repo/bom/pom.xml" in updated
        assert "<version.cui.test.juli.logger>2.2.0</version.cui.test.juli.logger>" in updated["/repo/bom/pom.xml"]
        # Other property should be unchanged
        assert "<version.cui.http>1.5.0</version.cui.http>" in updated["/repo/bom/pom.xml"]

    def test_already_current_version(self):
        mod = _load_module()
        all_poms = {"/repo/bom/pom.xml": BOM_POM_WITH_PROPERTY}
        old_ver, updated = mod.update_property_version(all_poms, "version.cui.test.juli.logger", "2.1.2")
        assert old_ver is None
        assert updated == {}

    def test_property_not_found(self):
        mod = _load_module()
        all_poms = {"/repo/pom.xml": "<project><properties></properties></project>"}
        old_ver, updated = mod.update_property_version(all_poms, "version.nonexistent", "1.0.0")
        assert old_ver is None
        assert updated == {}

    def test_skips_snapshot_property(self):
        mod = _load_module()
        all_poms = {"/repo/pom.xml": BOM_POM_SNAPSHOT_PROPERTY}
        old_ver, updated = mod.update_property_version(all_poms, "version.cui.http", "1.6.0")
        assert old_ver is None
        assert updated == {}

    def test_searches_multiple_poms(self):
        """Property might be in a child module, not the root POM."""
        mod = _load_module()
        root_pom = "<project><properties></properties></project>"
        all_poms = {
            "/repo/pom.xml": root_pom,
            "/repo/bom/pom.xml": BOM_POM_WITH_PROPERTY,
        }
        old_ver, updated = mod.update_property_version(all_poms, "version.cui.test.juli.logger", "2.2.0")
        assert old_ver == "2.1.2"
        assert "/repo/bom/pom.xml" in updated
        assert "/repo/pom.xml" not in updated

    def test_updates_different_property_in_same_pom(self):
        """Can target a different property in the same POM."""
        mod = _load_module()
        all_poms = {"/repo/bom/pom.xml": BOM_POM_WITH_PROPERTY}
        old_ver, updated = mod.update_property_version(all_poms, "version.cui.http", "1.6.0")
        assert old_ver == "1.5.0"
        assert "<version.cui.http>1.6.0</version.cui.http>" in updated["/repo/bom/pom.xml"]
        # Other property should be unchanged
        assert "<version.cui.test.juli.logger>2.1.2</version.cui.test.juli.logger>" in updated["/repo/bom/pom.xml"]


class TestVersionValidation:
    """Test _validate_version function."""

    def test_accepts_simple_version(self):
        mod = _load_module()
        assert mod._validate_version("1.4.4") is True

    def test_accepts_snapshot(self):
        mod = _load_module()
        assert mod._validate_version("1.5.0-SNAPSHOT") is True

    def test_accepts_qualifier(self):
        mod = _load_module()
        assert mod._validate_version("2.0.0-beta.1") is True

    def test_rejects_xml_injection(self):
        mod = _load_module()
        assert mod._validate_version("1.0</version><evil>") is False

    def test_rejects_backreference(self):
        mod = _load_module()
        assert mod._validate_version(r"\g<0>") is False

    def test_rejects_empty(self):
        mod = _load_module()
        assert mod._validate_version("") is False

    def test_parent_update_rejects_bad_version(self):
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(PARENT_POM, "de.cuioss", "cui-java-parent", "1.0</version><x>")
        assert old_ver is None
        assert updated == PARENT_POM

    def test_property_update_rejects_bad_version(self):
        mod = _load_module()
        all_poms = {"/repo/bom/pom.xml": BOM_POM_WITH_PROPERTY}
        old_ver, updated = mod.update_property_version(all_poms, "version.cui.test.juli.logger", "2.0</bad>")
        assert old_ver is None
        assert updated == {}


class TestParentArtifactOverride:
    """A consumer inheriting a different parent of the same reactor.

    The parent matcher is an exact artifactId match, so a release propagating
    cui-java-parent skips a cui-quarkus-parent consumer entirely - and reports it
    as "no changes needed" rather than as a miss. That is a silent drift: it left
    cui-reference-documentation two releases behind before anyone noticed.
    """

    def test_default_artifact_does_not_match_quarkus_consumer(self):
        """Negative control: without the override the miss is real, not theoretical."""
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(QUARKUS_PARENT_POM, "de.cuioss", "cui-java-parent", "1.7.2")
        assert old_ver is None
        assert updated == QUARKUS_PARENT_POM

    def test_override_matches_quarkus_consumer(self):
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(QUARKUS_PARENT_POM, "de.cuioss", "cui-quarkus-parent", "1.7.2")
        assert old_ver == "1.7.0"
        assert "<version>1.7.2</version>" in updated
        assert "<version>1.7.0</version>" not in updated

    def test_override_does_not_leak_across_consumers(self):
        """The override must not make a cui-java-parent consumer stop matching."""
        mod = _load_module()
        updated, old_ver = mod.update_parent_version(PARENT_POM, "de.cuioss", "cui-quarkus-parent", "1.7.2")
        assert old_ver is None
        assert updated == PARENT_POM

    def test_override_drives_branch_name(self):
        """A Quarkus consumer gets its own branch, not one colliding with cui-java-parent."""
        mod = _load_module()
        assert mod._make_branch_name("cui-quarkus-parent", "1.7.2") == "chore/update-cui-quarkus-parent-1.7.2"
        assert mod._make_branch_prefix("cui-quarkus-parent") == "chore/update-cui-quarkus-parent-"

    def test_override_drives_commit_message_and_pr_title(self):
        """The commit message doubles as the PR title, so it must name the real artifact.

        Reported by review on #265: branch, prefix and PR body used the effective
        artifact while the commit message still used the propagated one, so a Quarkus
        consumer got a PR titled "update cui-java-parent" for a change to
        cui-quarkus-parent - the wrong-artifact reporting this override exists to fix.
        """
        mod = _load_module()
        assert (
            mod._make_commit_message("cui-quarkus-parent", "1.7.0", "1.7.2")
            == "chore: update cui-quarkus-parent from 1.7.0 to 1.7.2"
        )

    def test_cli_accepts_parent_artifact_id(self):
        """The flag exists and is rejected only for the documented reasons."""
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "cui-reference-documentation",
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-java-parent",
            "--new-version",
            "1.7.2",
            "--scope",
            "parent",
            "--parent-artifact-id",
            "cui-quarkus-parent",
            "--help",
        )
        assert result.returncode == 0
        assert "--parent-artifact-id" in result.stdout


BOM_IMPORTER_POM = """\
<project>
    <parent>
        <groupId>org.apache.nifi</groupId>
        <artifactId>nifi-extension-bundles</artifactId>
        <version>2.13.0</version>
    </parent>
    <properties>
        <version.cui.parent>2.1.0</version.cui.parent>
    </properties>
</project>
"""


class TestBomImporterInTheParentScope:
    """A consumer with a parent of its own that only imports the BOMs of the released reactor.

    nifi-extensions inherits from org.apache.nifi, so no parent hint can reach it. Its version
    of the cuioss BOMs is a property, which a parent release has to update instead.
    """

    @staticmethod
    def _propagate(pom, new_version="2.2.0", version_property="version.cui.parent"):
        """Run a parent propagation without GitHub; return the result, the PR arguments and the final POM."""
        from subprocess import CompletedProcess
        from unittest.mock import patch

        mod = _load_module()
        seen = {}

        def clone(full_repo, target_dir):
            target_dir.mkdir(parents=True)
            seen["file"] = target_dir / "pom.xml"
            seen["file"].write_text(pom, encoding="utf-8")
            return CompletedProcess([], 0, "", "")

        def create(full_repo, repo_dir, branch, title, body, auto_merge_config):
            seen.update(branch=branch, title=title, body=body, pom=seen["file"].read_text(encoding="utf-8"))
            return mod.make_result("pr_created", pr_url="https://github.com/cuioss/nifi-extensions/pull/1")

        def git(args, cwd, check=True):
            changed = seen["file"].read_text(encoding="utf-8") != pom
            return CompletedProcess(args, int(changed) if args[:1] == ["diff"] else 0, "", "")

        with (
            patch.object(mod, "clone_consumer_repo", clone),
            patch.object(mod, "create_pr_and_auto_merge", create),
            patch.object(mod, "close_stale_prs", lambda *args, **kwargs: []),
            patch.object(mod, "run_git", git),
            patch.object(mod, "configure_git_author", lambda repo_dir: None),
            patch.object(mod, "find_open_prs_by_branch_prefix", lambda *args: []),
        ):
            result = mod.update_consumer_dependency(
                "cuioss",
                "nifi-extensions",
                "de.cuioss",
                "cui-java-parent",
                new_version,
                "parent",
                version_property=version_property,
            )
        return result, seen

    def test_the_property_is_updated_and_the_foreign_parent_kept(self):
        result, seen = self._propagate(BOM_IMPORTER_POM)
        assert result["status"] == "pr_created"
        assert seen["pom"] == BOM_IMPORTER_POM.replace("2.1.0", "2.2.0")

    def test_the_pull_request_names_the_property(self):
        _, seen = self._propagate(BOM_IMPORTER_POM)
        assert seen["branch"] == "chore/update-version.cui.parent-2.2.0"
        assert seen["title"] == "chore: update version.cui.parent from 2.1.0 to 2.2.0"
        assert seen["body"].startswith("Updates `version.cui.parent` from `2.1.0` to `2.2.0`")

    def test_a_current_consumer_gets_no_pull_request(self):
        result, seen = self._propagate(BOM_IMPORTER_POM, new_version="2.1.0")
        assert result["status"] == "no_changes"
        assert "pom" not in seen

    def test_an_undefined_property_is_an_error_and_not_no_changes(self):
        result, seen = self._propagate(BOM_IMPORTER_POM, version_property="version.no.such")
        assert result["status"] == "error"
        assert "version.no.such" in result["error"]
        assert "pom" not in seen


class TestNeverBackToAnOlderVersion:
    """A release can be propagated late, repeated, or come from a maintenance branch."""

    @staticmethod
    def _propagate(monkeypatch, current, updates=(), opened_meanwhile=(), from_forks=(), others=0, version="2.2.0"):
        """Propagate a version to a consumer; return the status, the new branch and the versions of the closed PRs.

        GitHub lists the newest PR first, so the `others` come before the updates. With None it gives no answer.
        """
        from subprocess import CompletedProcess

        import consumer_update_utils

        mod = _load_module()
        pom = PARENT_POM.replace("1.4.2", current)
        prs, seen = [*updates, *from_forks, *["other"] * (others or 0)], {"branch": None, "closed": []}

        def gh(args, check=True, cwd=None):
            if args[:2] == ["pr", "list"]:
                if others is None:
                    return CompletedProcess(args, 1, "", "HTTP 502")
                listed = [
                    {
                        "number": number,
                        "url": f"https://github.com/pull/{number}",
                        "headRefName": f"chore/update-{name}",
                        "isCrossRepository": name in from_forks,
                    }
                    for number, name in reversed([*enumerate(prs)])
                ]
                return CompletedProcess(args, 0, json.dumps(listed[: int(args[args.index("--limit") + 1])]), "")
            if args[:2] == ["pr", "close"]:
                seen["closed"].append(prs[int(args[2])])
            return CompletedProcess(args, 0, "", "")

        def clone(full_repo, target_dir):
            target_dir.mkdir(parents=True)
            (target_dir / "pom.xml").write_text(pom, encoding="utf-8")
            return CompletedProcess([], 0, "", "")

        def create(full_repo, repo_dir, branch, *args):
            assert (repo_dir / "pom.xml").read_text(encoding="utf-8") == PARENT_POM.replace("1.4.2", version)
            seen["branch"] = branch
            prs.extend([branch.removeprefix("chore/update-"), *opened_meanwhile])
            return mod.make_result("pr_created", pr_url="https://github.com/pull/new")

        def git(args, cwd, check=True):
            changed = (cwd / "pom.xml").read_text(encoding="utf-8") != pom
            return CompletedProcess(args, int(changed) if args[:1] == ["diff"] else 0, "", "")

        monkeypatch.setattr(consumer_update_utils, "run_gh", gh)
        monkeypatch.setattr(mod, "run_git", git)
        monkeypatch.setattr(mod, "configure_git_author", lambda repo_dir: None)
        monkeypatch.setattr(mod, "clone_consumer_repo", clone)
        monkeypatch.setattr(mod, "create_pr_and_auto_merge", create)
        result = mod.update_consumer_dependency("cuioss", "app", "de.cuioss", "cui-java-parent", version, "parent")
        return result["status"], seen["branch"], seen["closed"]

    def test_an_older_consumer_is_updated_and_older_updates_are_closed(self, monkeypatch):
        updates = ["cui-java-parent-2.1.9", "cui-java-parent-2.1.10", "cui-quarkus-parent-2.1.9"]

        assert self._propagate(monkeypatch, "2.1.0", updates) == (
            "pr_created",
            "chore/update-cui-java-parent-2.2.0",
            ["cui-java-parent-2.1.10", "cui-java-parent-2.1.9"],
        )

    @pytest.mark.parametrize("current", ["2.2.1", "2.10.0", "3"])
    def test_a_newer_consumer_is_left_alone(self, monkeypatch, current):
        assert self._propagate(monkeypatch, current) == ("no_changes", None, [])

    @pytest.mark.parametrize("others", [0, 150])
    @pytest.mark.parametrize("current", ["2.1.0", "2.2.0"])
    def test_an_open_update_to_a_newer_version_is_left_alone(self, monkeypatch, current, others):
        updates = ["cui-java-parent-2.1.9", "cui-java-parent-2.10.0"]

        assert self._propagate(monkeypatch, current, updates, others=others) == ("no_changes", None, [])

    @pytest.mark.parametrize("current", ["2.1.0", "2.2.0"])
    def test_nothing_is_changed_when_the_open_updates_are_unknown(self, monkeypatch, current):
        assert self._propagate(monkeypatch, current, others=None) == ("error", None, [])

    @pytest.mark.parametrize(("current", "updates"), [("2.2.0", []), ("2.1.0", ["cui-java-parent-2.2.0"])])
    def test_a_pre_release_does_not_replace_the_release(self, monkeypatch, current, updates):
        assert self._propagate(monkeypatch, current, updates, version="2.2.0-beta.1") == ("no_changes", None, [])

    def test_a_release_replaces_its_pre_releases(self, monkeypatch):
        updates = ["cui-java-parent-2.2.0-RC1"]

        status, _, closed = self._propagate(monkeypatch, "2.2.0-beta.1", updates)

        assert (status, closed) == ("pr_created", updates)

    def test_a_newer_update_that_is_opened_at_the_same_moment_is_not_closed(self, monkeypatch):
        updates = ["cui-java-parent-2.1.9"]

        status, _, closed = self._propagate(monkeypatch, "2.1.0", updates, opened_meanwhile=["cui-java-parent-2.10.0"])

        assert (status, closed) == ("pr_created", updates)

    def test_nobody_can_block_the_updates_from_a_fork(self, monkeypatch):
        """The branch of a fork can have any name."""
        updates, forks = ["cui-java-parent-2.1.9"], ["cui-java-parent-99", "cui-java-parent-2.1.8"]

        status, _, closed = self._propagate(monkeypatch, "2.1.0", updates, from_forks=forks)

        assert (status, closed) == ("pr_created", updates)


class TestBranchNaming:
    """Test branch name generation."""

    def test_branch_name(self):
        mod = _load_module()
        assert mod._make_branch_name("cui-java-parent", "1.4.4") == "chore/update-cui-java-parent-1.4.4"

    def test_branch_prefix(self):
        mod = _load_module()
        assert mod._make_branch_prefix("cui-java-parent") == "chore/update-cui-java-parent-"


class TestArgumentValidation:
    """Test command line argument validation."""

    def test_requires_repo(self):
        result = run_script(
            SCRIPT_PATH,
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-java-parent",
            "--new-version",
            "1.4.4",
            "--scope",
            "parent",
        )
        assert result.returncode != 0
        assert "required" in result.stderr.lower() or "--repo" in result.stderr

    def test_requires_group_id(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "test",
            "--artifact-id",
            "cui-java-parent",
            "--new-version",
            "1.4.4",
            "--scope",
            "parent",
        )
        assert result.returncode != 0

    def test_requires_artifact_id(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "test",
            "--group-id",
            "de.cuioss",
            "--new-version",
            "1.4.4",
            "--scope",
            "parent",
        )
        assert result.returncode != 0

    def test_requires_new_version(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "test",
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-java-parent",
            "--scope",
            "parent",
        )
        assert result.returncode != 0

    def test_requires_scope(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "test",
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-java-parent",
            "--new-version",
            "1.4.4",
        )
        assert result.returncode != 0

    def test_rejects_invalid_scope(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "test",
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-java-parent",
            "--new-version",
            "1.4.4",
            "--scope",
            "invalid",
        )
        assert result.returncode != 0

    def test_accepts_valid_parent_scope(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "nonexistent-repo-12345",
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-java-parent",
            "--new-version",
            "1.4.4",
            "--scope",
            "parent",
        )
        # Will fail on clone, but should pass argument validation
        assert "required" not in result.stderr.lower()

    def test_accepts_valid_dependency_scope(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "nonexistent-repo-12345",
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-http",
            "--new-version",
            "1.3.0",
            "--scope",
            "dependency",
            "--version-property",
            "version.cui.http",
        )
        assert "required" not in result.stderr.lower()


class TestFindPomFiles:
    """Test find_pom_files function."""

    def test_finds_root_pom(self, temp_dir):
        mod = _load_module()
        (temp_dir / "pom.xml").write_text("<project/>")
        result = mod.find_pom_files(temp_dir)
        assert len(result) == 1

    def test_finds_multi_module_poms(self, temp_dir):
        mod = _load_module()
        (temp_dir / "pom.xml").write_text("<project/>")
        child = temp_dir / "child-module"
        child.mkdir()
        (child / "pom.xml").write_text("<project/>")
        result = mod.find_pom_files(temp_dir)
        assert len(result) == 2

    def test_empty_dir(self, temp_dir):
        mod = _load_module()
        result = mod.find_pom_files(temp_dir)
        assert result == []


class TestOwnerRouting:
    """`--org` decides which account every GitHub call of a propagation addresses."""

    @staticmethod
    def _propagate(mod, org, temp_dir):
        """Run a parent propagation with the GitHub-facing helpers replaced; return what they were given."""
        from subprocess import CompletedProcess
        from unittest.mock import patch

        seen = {"stale": []}

        def clone(full_repo, target_dir):
            seen["clone"] = full_repo
            target_dir.mkdir(parents=True)
            (target_dir / "pom.xml").write_text(PARENT_POM, encoding="utf-8")
            return CompletedProcess([], 0, "", "")

        def create(full_repo, repo_dir, branch, title, body, auto_merge_config):
            seen["pr"] = full_repo
            return mod.make_result("pr_created", pr_url=f"https://github.com/{full_repo}/pull/1")

        def close(full_repo, *args, **kwargs):
            seen["stale"].append(full_repo)
            return []

        def git(args, cwd, check=True):
            # `git diff --quiet` exits 1 when the working tree changed.
            return CompletedProcess(args, 1 if args[:1] == ["diff"] else 0, "", "")

        with (
            patch.object(mod, "clone_consumer_repo", clone),
            patch.object(mod, "create_pr_and_auto_merge", create),
            patch.object(mod, "close_stale_prs", close),
            patch.object(mod, "run_git", git),
            patch.object(mod, "configure_git_author", lambda repo_dir: None),
            patch.object(mod, "find_open_prs_by_branch_prefix", lambda *args: []),
        ):
            result = mod.update_consumer_dependency(
                org, "plan-marshall-mcp", "de.cuioss", "cui-java-parent", "1.4.4", "parent"
            )
        return result, seen

    def test_another_organisation_is_addressed_throughout(self, temp_dir):
        result, seen = self._propagate(_load_module(), "plan-marshall", temp_dir)
        assert result["pr_url"] == "https://github.com/plan-marshall/plan-marshall-mcp/pull/1"
        assert seen == {
            "clone": "plan-marshall/plan-marshall-mcp",
            "pr": "plan-marshall/plan-marshall-mcp",
            "stale": ["plan-marshall/plan-marshall-mcp"],
        }

    def test_the_default_organisation_is_cuioss(self):
        result = run_script(
            SCRIPT_PATH,
            "--repo",
            "no-such-repository-for-the-org-default-test",
            "--group-id",
            "de.cuioss",
            "--artifact-id",
            "cui-java-parent",
            "--new-version",
            "1.4.4",
            "--scope",
            "parent",
        )
        assert "Processing cuioss/no-such-repository-for-the-org-default-test" in result.stdout
