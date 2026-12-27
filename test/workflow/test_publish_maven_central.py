"""Tests for publish-maven-central.py: what it accepts, what it sends, and where to.

The commands run against a small HTTP server that plays Maven Central, and sign with a real
key that is made for the test run.
"""

import base64
import hashlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from conftest import PROJECT_ROOT

sys.path.insert(0, str(PROJECT_ROOT / "workflow-scripts"))
from maven_pom import Module

SCRIPT = PROJECT_ROOT / "workflow-scripts" / "publish-maven-central.py"

PASSPHRASE = "made up for this test"

needs_gpg = pytest.mark.skipif(shutil.which("gpg") is None, reason="needs gpg")


# ---- Fixtures -------------------------------------------------------------------------------


class Central(http.server.ThreadingHTTPServer):
    """Plays central.sonatype.com and repo1.maven.org, and remembers what it was asked."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.store = {}
        self.requests = []
        self.answers = []  # HTTP status codes for the next requests, before any is served
        self.states = ["PENDING", "VALIDATING", "VALIDATED"]
        self.deployment = "2f8f7a52-0f4b-4a43-9d0b-3f4f6b1c7d11"

    def sent(self, method):
        return [path for sent, path, _ in self.requests if sent == method]


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        central = self.server
        central.requests.append((self.command, self.path, self.headers.get("Authorization")))
        if central.answers and (code := central.answers.pop(0)):
            return self._answer(code, b"")
        if self.command == "PUT":
            central.store[self.path] = body
            return self._answer(201, b"")
        if self.path.startswith("/api/upload"):
            central.store["bundle"] = body
            return self._answer(201, central.deployment.encode())
        if self.path.startswith("/api/status"):
            state = central.states.pop(0)
            errors = {"pkg:maven/de.cuioss/app@1.0": ["already exists"]} if state == "FAILED" else {}
            return self._answer(200, json.dumps({"deploymentState": state, "errors": errors}).encode())
        content = central.store.get(self.path)
        return self._answer(200, content) if content is not None else self._answer(404, b"")

    def _answer(self, code, content):
        self.send_response(code)
        if code in (301, 302, 307, 308):
            self.send_header("Location", f"{self.server.url}/elsewhere")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_GET = do_PUT = do_POST = _serve


@pytest.fixture
def central():
    server = Central()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.fixture
def mod(central, monkeypatch):
    spec = importlib.util.spec_from_file_location("publish_maven_central", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SNAPSHOT_REPOSITORY", f"{central.url}/snapshots")
    monkeypatch.setattr(module, "RELEASE_REPOSITORY", f"{central.url}/maven2")
    monkeypatch.setattr(module, "PUBLISHER_API", f"{central.url}/api")
    monkeypatch.setattr(module, "RETRY_PAUSES", (0, 0))
    monkeypatch.setattr(module, "VALIDATION_POLL_INTERVAL", 0)
    return module


@pytest.fixture(scope="module")
def private_key():
    """A signing key with a passphrase, made in a keyring of its own."""
    with tempfile.TemporaryDirectory(prefix="gnupg-") as home:

        def gpg(*args):
            loopback = ("--batch", "--pinentry-mode", "loopback", "--passphrase", PASSPHRASE)
            command = ["gpg", "--homedir", home, *loopback, *args]
            return subprocess.run(command, check=True, capture_output=True, text=True).stdout

        gpg("--quick-gen-key", "Test <test@example.org>", "ed25519", "sign", "never")
        yield gpg("--armor", "--export-secret-keys")
        subprocess.run(["gpgconf", "--homedir", home, "--kill", "gpg-agent"], capture_output=True)


@pytest.fixture
def secrets(private_key, monkeypatch):
    monkeypatch.setenv("OSS_SONATYPE_USERNAME", "user")
    monkeypatch.setenv("OSS_SONATYPE_PASSWORD", "password")
    monkeypatch.setenv("GPG_PRIVATE_KEY", private_key)
    monkeypatch.setenv("GPG_PASSPHRASE", PASSPHRASE)


def make_repository(directory, version, module="app"):
    """A Git repository with a reactor of two modules, app-parent and app."""
    coordinates = "<groupId>de.cuioss</groupId><artifactId>{}</artifactId><version>{}</version>"
    root = coordinates.format("app-parent", version)
    files = {
        "pom.xml": f"<project>{root}<packaging>pom</packaging><modules><module>app</module></modules></project>",
        "app/pom.xml": f"<project><parent>{root}</parent><artifactId>{module}</artifactId></project>",
    }
    for name, content in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(content)
    for command in (
        ["init", "--quiet"],
        ["add", "--all"],
        ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "--quiet", "--message", "x"],
    ):
        subprocess.run(["git", "-C", str(directory), *command], check=True, capture_output=True)
    return directory


def stage(directory, *names):
    """Stage files whose content is their name, and return the directory."""
    for name in names:
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)
    return directory


def staged_names(version):
    parent, app = (f"de/cuioss/{name}/{version}/{name}-{version}" for name in ("app-parent", "app"))
    return [f"{parent}.pom", f"{app}.pom", f"{app}.jar", f"{app}-sources.jar"]


def run(mod, monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), *map(str, args)])
    return mod.main()


# ---- What may be published ------------------------------------------------------------------

APP = Module("pom.xml", "de.cuioss", "app", "1.0")
OTHER = Module("other/pom.xml", "de.cuioss.other", "app-extra", "1.0", "pom")
APP_FILES = "de/cuioss/app/1.0/app-1.0"


class TestStagedArtifacts:
    def test_maps_every_module_to_its_files(self, mod, tmp_path):
        stage(
            tmp_path,
            *(f"{APP_FILES}{suffix}" for suffix in (".pom", ".jar", "-sources.jar", "-dist.tar.gz", ".nar")),
            "de/cuioss/other/app-extra/1.0/app-extra-1.0.pom",
        )

        artifacts = mod.staged_artifacts(tmp_path, [APP, OTHER])

        assert {module: set(files) for module, files in artifacts.items()} == {
            APP: {".pom", ".jar", "-sources.jar", "-dist.tar.gz", ".nar"},
            OTHER: {".pom"},
        }
        assert artifacts[APP]["-sources.jar"] == tmp_path / f"{APP_FILES}-sources.jar"

    def test_leaves_out_what_only_staging_needs(self, mod, tmp_path):
        stage(
            tmp_path,
            ".index",
            f"{APP_FILES}.pom",
            f"{APP_FILES}.jar",
            *(f"{APP_FILES}.pom.{name}" for name in ("md5", "sha1", "sha256", "sha512")),
            "de/cuioss/app/maven-metadata.xml",
            "de/cuioss/app/1.0/maven-metadata-central-staging.xml",
            "de/cuioss/app/1.0/_remote.repositories",
        )

        assert set(mod.staged_artifacts(tmp_path, [APP])[APP]) == {".pom", ".jar"}

    @pytest.mark.parametrize(
        "name",
        [
            "org/apache/maven/maven-core/1.0/maven-core-1.0.jar",
            "de/cuioss/app/2.0/app-2.0.jar",
            "de/cuioss/app/1.0/app-2.0.jar",
            "de/cuioss/app/1.0/other-1.0.jar",
            "de/cuioss/app/1.0/nested/app-1.0.jar",
            "de/cuioss/app-1.0.jar",
            "app-1.0.jar",
            f"{APP_FILES}.jar.asc",
            f"{APP_FILES}.pom.asc",
            f"{APP_FILES}",
            f"{APP_FILES}-a b.jar",
            f"{APP_FILES}-x\n::error::y.jar",
        ],
        ids=[
            "other-project",
            "other-version",
            "other-version-in-name",
            "other-artifact-in-name",
            "nested",
            "wrong-directory",
            "root",
            "signature",
            "pom-signature",
            "no-extension",
            "blank",
            "line-break",
        ],
    )
    def test_refuses_everything_else(self, mod, tmp_path, name):
        stage(tmp_path, f"{APP_FILES}.pom", name)

        with pytest.raises(mod.PublishError, match="not artifacts of this repository") as error:
            mod.staged_artifacts(tmp_path, [APP])

        assert "\n" not in str(error.value), "a file name must not be able to write a line of its own into the log"

    @pytest.mark.parametrize("name", [f"{APP_FILES}.jar", f"{APP_FILES}.jar.md5", "de/cuioss/link"])
    def test_refuses_links(self, mod, tmp_path, name):
        target = tmp_path / "secret"
        target.write_text("x")
        staged = stage(tmp_path / "staged", f"{APP_FILES}.pom")
        (staged / name).symlink_to(target)

        with pytest.raises(mod.PublishError, match="not artifacts of this repository"):
            mod.staged_artifacts(staged, [APP])

    def test_refuses_an_empty_directory(self, mod, tmp_path):
        with pytest.raises(mod.PublishError, match="staged nothing"):
            mod.staged_artifacts(stage(tmp_path, ".index"), [APP])

    @pytest.mark.parametrize("optional", [False, True])
    def test_refuses_a_module_without_pom(self, mod, tmp_path, optional):
        with pytest.raises(mod.PublishError, match="not stage the POM of de.cuioss:app:1.0"):
            mod.staged_artifacts(stage(tmp_path, f"{APP_FILES}.jar"), [APP._replace(optional=optional)])

    @pytest.mark.parametrize("optional", [False, True])
    @pytest.mark.parametrize(
        ("packaging", "suffix"),
        [
            ("jar", "-sources.jar"),
            ("jar", ".txt"),
            ("jar", ".nar"),
            ("nar", ".jar"),
            ("war", ".jar"),
            ("maven-plugin", ".txt"),
        ],
    )
    def test_refuses_a_module_without_its_main_file(self, mod, tmp_path, packaging, suffix, optional):
        """Its POM would be published as a new build, and the file of the previous build would still be the latest."""
        staged = stage(tmp_path, f"{APP_FILES}.pom", f"{APP_FILES}{suffix}")

        with pytest.raises(mod.PublishError, match=f"not stage the {packaging} of de.cuioss:app:1.0"):
            mod.staged_artifacts(staged, [APP._replace(packaging=packaging, optional=optional)])

    @pytest.mark.parametrize(
        ("packaging", "suffix"),
        [("jar", ".jar"), ("nar", ".nar"), ("war", ".war"), ("maven-plugin", ".jar"), ("bundle", ".jar")],
    )
    def test_the_main_file_depends_on_the_packaging(self, mod, tmp_path, packaging, suffix):
        app = APP._replace(packaging=packaging)
        staged = stage(tmp_path, f"{APP_FILES}.pom", f"{APP_FILES}{suffix}", f"{APP_FILES}.txt")

        assert set(mod.staged_artifacts(staged, [app])[app]) == {".pom", suffix, ".txt"}

    def test_refuses_an_incomplete_handover(self, mod, tmp_path):
        with pytest.raises(mod.PublishError, match="the POM of de.cuioss.other:app-extra:1.0 .* skipPublishing"):
            mod.staged_artifacts(stage(tmp_path, f"{APP_FILES}.pom", f"{APP_FILES}.jar"), [APP, OTHER])

    def test_a_module_that_is_not_published_may_be_missing(self, mod, tmp_path):
        modules = [APP, OTHER._replace(optional=True)]

        assert list(mod.staged_artifacts(stage(tmp_path, f"{APP_FILES}.pom", f"{APP_FILES}.jar"), modules)) == [APP]


# ---- Signatures -----------------------------------------------------------------------------


@needs_gpg
class TestSigning:
    def test_signs_with_the_key_and_leaves_no_keyring(self, mod, private_key, tmp_path, monkeypatch):
        document = tmp_path / "document"
        document.write_bytes(b"content")

        # Not in tmp_path: the address of the socket of gpg-agent may only have about 100 characters.
        with tempfile.TemporaryDirectory(prefix="t-") as parent:
            monkeypatch.setattr(tempfile, "tempdir", parent)
            with mod.signing_key(private_key, PASSPHRASE) as sign:
                signature = sign(document)
                assert [entry[:6] for entry in os.listdir(parent)] == ["gnupg-"]
            assert os.listdir(parent) == [], "the keyring is removed"

        assert signature.startswith(b"-----BEGIN PGP SIGNATURE-----")

    @pytest.mark.parametrize("passphrase", ["wrong", ""])
    def test_fails_with_a_wrong_passphrase(self, mod, private_key, passphrase):
        with pytest.raises(mod.PublishError, match="gpg failed"):
            with mod.signing_key(private_key, passphrase) as sign:
                sign(Path(__file__))

    def test_fails_without_a_key(self, mod):
        with pytest.raises(mod.PublishError, match="gpg failed"):
            with mod.signing_key("no key", PASSPHRASE):
                pass


# ---- HTTP -----------------------------------------------------------------------------------


class TestRequest:
    @pytest.mark.parametrize("code", [408, 429, 500, 502, 503, 504])
    def test_repeats_after_a_transient_failure(self, mod, central, code):
        central.store["/a"] = b"content"
        central.answers = [code, code]

        assert mod.request("GET", f"{central.url}/a") == b"content"
        assert len(central.requests) == 3

    @pytest.mark.parametrize("code", [400, 401, 403, 404, 409])
    def test_does_not_repeat_what_is_refused(self, mod, central, code):
        central.answers = [code]

        with pytest.raises(urllib.error.HTTPError) as error:
            mod.request("GET", f"{central.url}/a")

        assert error.value.code == code
        assert len(central.requests) == 1

    def test_gives_up_in_the_end(self, mod, central):
        central.answers = [503] * 10

        with pytest.raises(urllib.error.HTTPError):
            mod.request("GET", f"{central.url}/a")

        assert len(central.requests) == 3

    @pytest.mark.parametrize(("code", "requests"), [(429, 2), (503, 2), (500, 1), (504, 1)])
    def test_repeats_an_upload_only_when_it_was_not_processed(self, mod, central, code, requests):
        central.answers = [code]
        try:
            mod.request("POST", f"{central.url}/api/upload", data=b"x", repeatable=False)
        except urllib.error.HTTPError as error:
            assert error.code == code

        assert len(central.requests) == requests

    def test_repeats_after_a_broken_connection(self, mod, monkeypatch):
        attempts = []

        def refuse(message, timeout):
            attempts.append(message)
            raise ConnectionResetError("reset")

        monkeypatch.setattr(mod._OPENER, "open", refuse)
        for repeatable, expected in ((True, 3), (False, 1)):
            attempts.clear()
            with pytest.raises(ConnectionResetError):
                mod.request("PUT", "http://127.0.0.1:1/a", data=b"x", repeatable=repeatable)
            assert len(attempts) == expected

    @pytest.mark.parametrize("code", [301, 302, 307, 308])
    def test_never_follows_a_redirect_with_the_credentials(self, mod, central, code):
        central.store["/elsewhere"] = b"content"
        central.answers = [code]

        with pytest.raises(urllib.error.HTTPError):
            mod.request("GET", f"{central.url}/a", {"Authorization": "Basic secret"})

        assert central.sent("GET") == ["/a"]

    def test_the_addresses_are_the_ones_of_maven_central(self):
        spec = importlib.util.spec_from_file_location("publish_maven_central", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.SNAPSHOT_REPOSITORY == "https://central.sonatype.com/repository/maven-snapshots"
        assert module.PUBLISHER_API == "https://central.sonatype.com/api/v1/publisher"
        assert module.RELEASE_REPOSITORY == "https://repo1.maven.org/maven2"


# ---- Snapshots ------------------------------------------------------------------------------

SNAPSHOT = Module("pom.xml", "de.cuioss", "app", "1.0-SNAPSHOT")


def texts(root, path):
    return [element.text for element in root.iterfind(path)]


class TestSnapshotMetadata:
    def test_lists_every_file_and_its_signature(self, mod):
        root = mod.version_metadata(SNAPSHOT, "1.0-20261226.170100-7", [".pom", "-sources.jar"], None)

        assert root.attrib == {"modelVersion": "1.1.0"}
        assert [root.findtext(name) for name in ("groupId", "artifactId", "version")] == [
            "de.cuioss",
            "app",
            "1.0-SNAPSHOT",
        ]
        assert root.findtext("versioning/snapshot/timestamp") == "20261226.170100"
        assert root.findtext("versioning/snapshot/buildNumber") == "7"
        assert root.findtext("versioning/lastUpdated") == "20261226170100"
        entries = [
            {child.tag: child.text for child in entry}
            for entry in root.iterfind("versioning/snapshotVersions/snapshotVersion")
        ]
        value = {"value": "1.0-20261226.170100-7", "updated": "20261226170100"}
        assert entries == [
            {"extension": "pom", **value},
            {"extension": "pom.asc", **value},
            {"classifier": "sources", "extension": "jar", **value},
            {"classifier": "sources", "extension": "jar.asc", **value},
        ]

    def test_keeps_the_last_state_of_what_is_no_longer_built(self, mod):
        first = mod.version_metadata(SNAPSHOT, "1.0-20260101.000000-1", [".pom", "-old.jar"], None)

        second = mod.version_metadata(SNAPSHOT, "1.0-20260102.000000-2", [".pom"], first)

        path = "versioning/snapshotVersions/snapshotVersion"
        assert texts(second, f"{path}/extension") == ["pom", "pom.asc", "jar", "jar.asc"]
        assert texts(second, f"{path}/classifier") == ["old", "old"]
        assert texts(second, f"{path}/value") == ["1.0-20260102.000000-2"] * 2 + ["1.0-20260101.000000-1"] * 2

    def test_adds_the_version_to_those_there_are(self, mod):
        first = mod.artifact_metadata(SNAPSHOT._replace(version="0.9-SNAPSHOT"), "20260101000000", None)
        second = mod.artifact_metadata(SNAPSHOT, "20260102000000", first)
        third = mod.artifact_metadata(SNAPSHOT, "20260103000000", second)

        assert texts(third, "versioning/versions/version") == ["0.9-SNAPSHOT", "1.0-SNAPSHOT"]
        assert third.findtext("versioning/latest") == "1.0-SNAPSHOT"
        assert third.findtext("versioning/lastUpdated") == "20260103000000"


@needs_gpg
class TestPublishSnapshot:
    @pytest.fixture
    def repository(self, tmp_path):
        return make_repository(tmp_path / "repository", "1.0-SNAPSHOT")

    @pytest.fixture
    def staged(self, tmp_path):
        return stage(tmp_path / "staged", ".index", *staged_names("1.0-SNAPSHOT"))

    def test_publishes_files_signatures_checksums_and_metadata(
        self, mod, central, secrets, repository, staged, monkeypatch
    ):
        assert run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", staged) == 0

        base = "/snapshots/de/cuioss/app"
        metadata = ET.fromstring(central.store[f"{base}/1.0-SNAPSHOT/maven-metadata.xml"])
        value = texts(metadata, "versioning/snapshotVersions/snapshotVersion/value")[0]
        assert value.startswith("1.0-2") and value.endswith("-1")
        names = {path.rsplit("/", 1)[1] for path in central.store if path.startswith(f"{base}/1.0-SNAPSHOT/app-")}
        assert names == {
            f"app-{value}{suffix}{addition}"
            for suffix in (".pom", ".jar", "-sources.jar")
            for addition in ("", ".asc", ".md5", ".sha1")
        }
        jar = f"{base}/1.0-SNAPSHOT/app-{value}.jar"
        assert central.store[jar] == b"app-1.0-SNAPSHOT.jar"
        assert central.store[f"{jar}.sha1"].decode() == hashlib.sha1(central.store[jar]).hexdigest()
        assert central.store[f"{jar}.md5"].decode() == hashlib.md5(central.store[jar]).hexdigest()
        assert central.store[f"{jar}.asc"].startswith(b"-----BEGIN PGP SIGNATURE-----")
        assert f"{base}/maven-metadata.xml.sha1" in central.store
        assert "/snapshots/de/cuioss/app-parent/1.0-SNAPSHOT/maven-metadata.xml" in central.store

    def test_metadata_follows_the_files_it_points_to(self, mod, central, secrets, repository, staged, monkeypatch):
        run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", staged)

        is_metadata = ["maven-metadata" in path for path in central.sent("PUT")]
        assert is_metadata == sorted(is_metadata) and any(is_metadata)

    def test_the_token_goes_out_with_uploads_only(self, mod, central, secrets, repository, staged, monkeypatch):
        run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", staged)

        token = f"Basic {base64.b64encode(b'user:password').decode()}"
        assert {(method, authorization) for method, _, authorization in central.requests} == {
            ("GET", None),
            ("PUT", token),
        }

    def test_counts_builds_on(self, mod, central, secrets, repository, staged, monkeypatch):
        for _ in range(2):
            assert run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", staged) == 0

        metadata = ET.fromstring(central.store["/snapshots/de/cuioss/app/1.0-SNAPSHOT/maven-metadata.xml"])
        assert metadata.findtext("versioning/snapshot/buildNumber") == "2"

    @pytest.mark.parametrize(
        "extra", ["org/example/lib/1.0-SNAPSHOT/lib-1.0-SNAPSHOT.jar", "de/cuioss/app/1.0/app-1.0.jar"]
    )
    def test_uploads_nothing_at_all_when_one_file_is_foreign(
        self, mod, central, secrets, repository, staged, monkeypatch, capsys, extra
    ):
        stage(staged, extra)

        assert run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", staged) == 1
        assert central.requests == []
        assert "::error::the build staged files that are not artifacts of this repository" in capsys.readouterr().err

    def test_reports_a_refused_upload(self, mod, central, secrets, repository, staged, monkeypatch, capsys):
        central.answers = [0, 0, 0, 0, 401]

        assert run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", staged) == 1
        assert "answered HTTP 401" in capsys.readouterr().err
        assert not [path for path in central.sent("PUT") if "maven-metadata" in path]

    def test_does_not_publish_a_release_version(self, mod, central, secrets, tmp_path, monkeypatch, capsys):
        repository = make_repository(tmp_path / "released", "1.0")
        staged = stage(tmp_path / "staged-release", *staged_names("1.0"))

        assert run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", staged) == 1
        assert "1.0 is not a snapshot version" in capsys.readouterr().err
        assert central.requests == []


# ---- Releases -------------------------------------------------------------------------------


@needs_gpg
class TestPublishRelease:
    @pytest.fixture
    def repository(self, tmp_path):
        return make_repository(tmp_path / "repository", "1.0")

    @pytest.fixture
    def staged(self, tmp_path):
        return stage(tmp_path / "staged", *staged_names("1.0"))

    @pytest.fixture
    def release(self, mod, repository, staged, monkeypatch):
        arguments = ("--repository", repository, "release", "--staged", staged, "--revision", "HEAD")
        return lambda version="1.0": run(mod, monkeypatch, *arguments, "--version", version)

    @staticmethod
    def bundle(central):
        head, content = central.store["bundle"].split(b"\r\n\r\n", 1)
        assert b'name="bundle"; filename="central-bundle.zip"' in head
        boundary = head.split(b"\r\n", 1)[0]
        assert content.endswith(b"\r\n" + boundary + b"--\r\n")
        return zipfile.ZipFile(io.BytesIO(content.removesuffix(b"\r\n" + boundary + b"--\r\n")))

    def test_uploads_one_bundle_with_signatures_and_checksums(self, central, secrets, release):
        assert release() == 0

        with self.bundle(central) as bundle:
            names = staged_names("1.0")
            additions = ("", ".asc", ".md5", ".sha1", ".sha256", ".sha512")
            assert sorted(bundle.namelist()) == sorted(f"{name}{addition}" for name in names for addition in additions)
            for name in names:
                assert bundle.read(name) == name.rsplit("/", 1)[1].encode()
                assert bundle.read(f"{name}.sha512").decode() == hashlib.sha512(bundle.read(name)).hexdigest()
                assert bundle.read(f"{name}.asc").startswith(b"-----BEGIN PGP SIGNATURE-----")

    def test_waits_until_central_has_validated_it(self, central, secrets, release):
        assert release() == 0

        token = f"UserToken {base64.b64encode(b'user:password').decode()}"
        assert [request for request in central.requests if request[0] == "POST"] == [
            ("POST", "/api/upload?name=app-parent+1.0&publishingType=AUTOMATIC", token),
            *[("POST", f"/api/status?id={central.deployment}", token)] * 3,
        ]
        assert {authorization for method, _, authorization in central.requests if method == "GET"} == {None}

    @pytest.mark.parametrize("state", ["PUBLISHING", "PUBLISHED"])
    def test_is_done_when_central_is_faster(self, central, secrets, release, state):
        central.states = [state]

        assert release() == 0

    def test_reports_why_central_refuses_it(self, central, secrets, release, capsys):
        central.states = ["PENDING", "FAILED"]

        assert release() == 1
        assert "FAILED" in (error := capsys.readouterr().err) and "already exists" in error

    def test_an_unreadable_status_does_not_end_the_release(self, central, secrets, release):
        # The four checksums of the release that is not there yet, the upload, then the status.
        central.answers = [0, 0, 400]

        assert release() == 0

    def test_gives_up_when_the_validation_does_not_end(self, mod, central, secrets, release, monkeypatch, capsys):
        monkeypatch.setattr(mod, "VALIDATION_TIMEOUT", 0)

        assert release() == 1
        assert "was not validated within" in capsys.readouterr().err

    def test_a_repeated_release_is_not_uploaded_again(self, central, secrets, release):
        for name in staged_names("1.0"):
            content = name.rsplit("/", 1)[1].encode()
            central.store[f"/maven2/{name}.sha1"] = hashlib.sha1(content).hexdigest().encode() + b"\n"

        assert release() == 0
        assert central.sent("POST") == []

    def test_another_content_under_the_same_version_is_uploaded_for_central_to_refuse(self, central, secrets, release):
        for name in staged_names("1.0"):
            central.store[f"/maven2/{name}.sha1"] = b"0" * 40
        central.states = ["FAILED"]

        assert release() == 1
        assert len(central.sent("POST")) == 2

    def test_fails_when_the_answer_is_no_deployment_id(self, central, secrets, release, capsys):
        central.deployment = "<html>\nmaintenance"

        assert release() == 1
        assert "instead of a deployment id" in (error := capsys.readouterr().err)
        assert error.count("\n") == 1

    def test_uploads_nothing_at_all_when_a_module_is_missing(self, central, secrets, release, staged):
        shutil.rmtree(staged / "de/cuioss/app")

        assert release() == 1
        assert central.requests == []

    @pytest.mark.parametrize("version", ["1.1", "1.0-SNAPSHOT"])
    def test_publishes_no_other_version_than_the_requested_one(self, central, secrets, release, version):
        assert release(version) == 1
        assert central.requests == []


# ---- Commands -------------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["OSS_SONATYPE_USERNAME", "GPG_PRIVATE_KEY", "GPG_PASSPHRASE"])
def test_names_the_secrets_that_are_missing(mod, central, tmp_path, monkeypatch, capsys, missing):
    for name in mod.SECRETS:
        monkeypatch.setenv(name, "" if name == missing else "x")
    repository = make_repository(tmp_path / "repository", "1.0-SNAPSHOT")

    assert run(mod, monkeypatch, "--repository", repository, "snapshot", "--staged", tmp_path) == 1
    error = capsys.readouterr().err
    assert missing in error and "deploy-target: github-packages" in error
    assert not [name for name in mod.SECRETS if name != missing and name in error]
    assert central.requests == []


@pytest.mark.parametrize("module", ["app", "${name}"])
def test_coordinates_are_those_of_the_root_project(tmp_path, module):
    """Also when another module cannot be read: that must not stop a run that has nothing to publish."""
    repository = make_repository(tmp_path, "1.0-SNAPSHOT", module)

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "coordinates"], cwd=repository, capture_output=True, text=True, env=os.environ
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "group-id=de.cuioss\nartifact-id=app-parent\nversion=1.0-SNAPSHOT\n"


def test_reports_a_directory_that_is_no_repository(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "coordinates"], cwd=tmp_path, capture_output=True, text=True, env=os.environ
    )

    assert result.returncode == 1
    assert result.stderr.startswith("::error::git show HEAD:pom.xml failed") and result.stdout == ""
