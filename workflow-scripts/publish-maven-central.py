#!/usr/bin/env python3
"""Sign and publish to Maven Central what a build without credentials has staged.

reusable-maven-build.yml and reusable-maven-release.yml publish in two jobs. The first one
runs Maven, its plugins and npm, holds no key, and lets central-publishing-maven-plugin
stage the files instead of uploading them (-DskipUpload=true). The second one holds the
Sonatype token and the signing key, runs no build tool, and hands the staged files to this
script.

So the staged files come from a job that has executed third-party code, and they are
treated that way:

* A file is published only as an artifact of a module of this repository, at the version
  this commit has. Both are read from the POMs of the job's own checkout. Anything else in
  the staged directory is an error, and then nothing is uploaded at all.
* A module without its files is an error as well, unless the POMs leave it out. A release cannot be
  completed later, and next to a new POM a snapshot would keep the main file of the build before.
* Checksums and signatures are made here; a signature that was staged is an error.
* The addresses are constants below and a redirect is an error, so the credentials go to
  central.sonatype.com or nowhere.

What this cannot do is judge the content of a jar. A build that ran manipulated code can
still produce a manipulated artifact of its own repository; it can no longer take the keys.

Usage:
    ./publish-maven-central.py coordinates >> "$GITHUB_OUTPUT"
    ./publish-maven-central.py snapshot --staged DIR
    ./publish-maven-central.py release --staged DIR --revision COMMIT --version 1.2.0

`snapshot` and `release` read OSS_SONATYPE_USERNAME, OSS_SONATYPE_PASSWORD, GPG_PRIVATE_KEY
and GPG_PASSPHRASE from the environment.
"""

import argparse
import base64
import contextlib
import datetime
import hashlib
import http.client
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from maven_pom import Module, PomError, annotation, reactor_modules, root_module

SNAPSHOT_REPOSITORY = "https://central.sonatype.com/repository/maven-snapshots"
PUBLISHER_API = "https://central.sonatype.com/api/v1/publisher"
RELEASE_REPOSITORY = "https://repo1.maven.org/maven2"

SECRETS = ("OSS_SONATYPE_USERNAME", "OSS_SONATYPE_PASSWORD", "GPG_PRIVATE_KEY", "GPG_PASSPHRASE")

# What follows <artifactId>-<version> in the name of an artifact: ".pom", "-sources.jar".
SUFFIX = re.compile(r"(?:-(?P<classifier>[A-Za-z0-9_-]+))?\.(?P<extension>(?:tar\.)?[A-Za-z0-9]+)")
# The extension of the main file, where it is not the packaging itself.
EXTENSIONS = dict.fromkeys(("bundle", "ejb", "maven-archetype", "maven-plugin"), "jar")
# What the staging directory holds besides the artifacts. None of it is published.
BY_PRODUCT = re.compile(r"\.index|_remote\.repositories|maven-metadata[A-Za-z-]*\.xml|.+\.(?:md5|sha1|sha256|sha512)")

PARALLEL_UPLOADS = 5  # what Maven uses
HTTP_TIMEOUT = 300
TRANSIENT = frozenset({408, 429, 500, 502, 503, 504})
NOT_PROCESSED = frozenset({429, 503})
RETRY_PAUSES = (5, 15, 30, 60)
VALIDATION_TIMEOUT = 1800
VALIDATION_POLL_INTERVAL = 10


class PublishError(Exception):
    """Something that ends the publication."""


class Upload(NamedTuple):
    """One file for Central, with its path below the repository root."""

    path: str
    data: bytes


# ---- What may be published ------------------------------------------------------------------


def staged_artifacts(staged: Path, modules: list[Module]) -> dict[Module, dict[str, Path]]:
    """Map every module to its staged files, by what follows <artifactId>-<version> in their names.

    Fails when the directory holds anything that is neither an artifact of one of the modules
    nor a known by-product of staging, a link included, and when a module comes without its POM
    or its main file or, unless it is optional, does not come at all.
    """
    by_directory = {module.directory: module for module in modules}
    artifacts: dict[Module, dict[str, Path]] = {}
    foreign = []
    for path in sorted(staged.rglob("*")):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode) or (stat.S_ISREG(mode) and BY_PRODUCT.fullmatch(path.name)):
            continue
        module = by_directory.get(path.parent.relative_to(staged).as_posix())
        prefix = f"{module.artifact_id}-{module.version}" if module else ""
        suffix = path.name[len(prefix) :]
        if module and stat.S_ISREG(mode) and path.name.startswith(prefix) and SUFFIX.fullmatch(suffix):
            artifacts.setdefault(module, {})[suffix] = path
        else:
            foreign.append(path.relative_to(staged).as_posix())
    if foreign:
        names = ", ".join(map(repr, foreign))
        raise PublishError(f"the build staged files that are not artifacts of this repository: {names}")
    if not artifacts:
        raise PublishError(f"the build staged nothing in {staged}")
    missing = []
    for module in modules:
        suffixes = artifacts.get(module, {})
        if ".pom" not in suffixes and (suffixes or not module.optional):
            missing.append(f"the POM of {module}")
        elif suffixes and f".{EXTENSIONS.get(module.packaging, module.packaging)}" not in suffixes:
            missing.append(f"the {module.packaging} of {module}")
    if missing:
        raise PublishError(
            f"the build did not stage {', '.join(missing)} - "
            "a module that is not meant to be published needs the property skipPublishing"
        )
    return artifacts


# ---- Signatures and checksums ---------------------------------------------------------------


@contextlib.contextmanager
def signing_key(private_key: str, passphrase: str) -> Iterator[Callable[[Path], bytes]]:
    """Import the key into a keyring of its own and yield the function that signs a file with it."""
    with tempfile.TemporaryDirectory(prefix="gnupg-", ignore_cleanup_errors=True) as home:

        def gpg(stdin: bytes, *args: str) -> bytes:
            result = subprocess.run(["gpg", "--homedir", home, "--batch", *args], input=stdin, capture_output=True)
            if result.returncode != 0:
                raise PublishError(f"gpg failed: {result.stderr.decode(errors='replace').strip()}")
            return result.stdout

        def sign(path: Path) -> bytes:
            loopback = ("--pinentry-mode", "loopback", "--passphrase-fd", "0")
            signature = gpg(passphrase.encode(), *loopback, "--armor", "--detach-sign", "--output", "-", str(path))
            gpg(signature, "--verify", "-", str(path))
            return signature

        try:
            gpg(private_key.encode(), "--import")
            yield sign
        finally:
            subprocess.run(["gpgconf", "--homedir", home, "--kill", "gpg-agent"], capture_output=True)


def with_checksums(path: str, data: bytes, algorithms: Iterable[str]) -> list[Upload]:
    """A file and one more for each of its checksums."""
    checksums = [Upload(f"{path}.{name}", hashlib.new(name, data).hexdigest().encode()) for name in algorithms]
    return [Upload(path, data), *checksums]


# ---- HTTP -----------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the Authorization header on to wherever a redirect points."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    repeatable: bool = True,
) -> bytes:
    """Send a request and return the body of the answer.

    A transient failure is retried. A request that is not repeatable is retried only when the
    server says it did not process it.
    """
    headers = {"User-Agent": "maven-central-publisher", "Cache-Control": "no-cache", **(headers or {})}
    for pause in (*RETRY_PAUSES, None):
        try:
            message = urllib.request.Request(url, data=data, headers=headers, method=method)
            with _OPENER.open(message, timeout=HTTP_TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            if pause is None or e.code not in (TRANSIENT if repeatable else NOT_PROCESSED):
                raise
            failure = f"HTTP {e.code}"
        except (OSError, http.client.HTTPException) as e:
            if pause is None or not repeatable:
                raise
            failure = str(e)
        print(annotation("warning", f"{method} {url}: {failure}, trying again in {pause} s"))
        time.sleep(pause)
    raise AssertionError("unreachable")


def _credentials(scheme: str, username: str, password: str) -> dict[str, str]:
    return {"Authorization": f"{scheme} {base64.b64encode(f'{username}:{password}'.encode()).decode()}"}


# ---- Snapshots ------------------------------------------------------------------------------


def _read_metadata(path: str) -> ET.Element | None:
    """The maven-metadata.xml that is published at the moment, None if there is none."""
    try:
        return ET.fromstring(request("GET", f"{SNAPSHOT_REPOSITORY}/{path}"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    except ET.ParseError as e:
        raise PublishError(f"{SNAPSHOT_REPOSITORY}/{path} is not well-formed XML: {e}") from e


def _metadata(module: Module, versioning: ET.Element, **attributes: str) -> ET.Element:
    root = ET.Element("metadata", attributes)
    ET.SubElement(root, "groupId").text = module.group_id
    ET.SubElement(root, "artifactId").text = module.artifact_id
    root.append(versioning)
    return root


def version_metadata(module: Module, value: str, suffixes: Iterable[str], previous: ET.Element | None) -> ET.Element:
    """<version>/maven-metadata.xml: which timestamped file each classifier and extension stands for."""
    _, timestamp, build_number = value.rsplit("-", 2)
    updated = timestamp.replace(".", "")
    versioning = ET.Element("versioning")
    ET.SubElement(versioning, "lastUpdated").text = updated
    snapshot = ET.SubElement(versioning, "snapshot")
    ET.SubElement(snapshot, "timestamp").text = timestamp
    ET.SubElement(snapshot, "buildNumber").text = build_number
    entries = ET.SubElement(versioning, "snapshotVersions")

    def add(classifier: str | None, extension: str, value: str, updated: str) -> None:
        entry = ET.SubElement(entries, "snapshotVersion")
        if classifier:
            ET.SubElement(entry, "classifier").text = classifier
        ET.SubElement(entry, "extension").text = extension
        ET.SubElement(entry, "value").text = value
        ET.SubElement(entry, "updated").text = updated

    published = set()
    for suffix in suffixes:
        match = SUFFIX.fullmatch(suffix)
        assert match, suffix
        classifier, extension = match["classifier"], match["extension"]
        for name in (extension, f"{extension}.asc"):
            add(classifier, name, value, updated)
            published.add((classifier or "", name))
    # Like Maven: an artifact this build no longer has stays available in its last state.
    for entry in previous.iterfind("versioning/snapshotVersions/snapshotVersion") if previous is not None else ():
        classifier, extension = entry.findtext("classifier", ""), entry.findtext("extension", "")
        if (classifier, extension) not in published:
            add(classifier, extension, entry.findtext("value", ""), entry.findtext("updated", ""))

    root = _metadata(module, versioning, modelVersion="1.1.0")
    ET.SubElement(root, "version").text = module.version
    return root


def artifact_metadata(module: Module, updated: str, previous: ET.Element | None) -> ET.Element:
    """<artifactId>/maven-metadata.xml: the versions there are."""
    versions = [e.text for e in previous.iterfind("versioning/versions/version")] if previous is not None else []
    if module.version not in versions:
        versions.append(module.version)
    versioning = ET.Element("versioning")
    ET.SubElement(versioning, "latest").text = module.version
    container = ET.SubElement(versioning, "versions")
    for version in versions:
        ET.SubElement(container, "version").text = version
    ET.SubElement(versioning, "lastUpdated").text = updated
    return _metadata(module, versioning)


def publish_snapshot(
    artifacts: dict[Module, dict[str, Path]],
    sign: Callable[[Path], bytes],
    credentials: dict[str, str],
    now: datetime.datetime,
) -> None:
    """Upload every artifact under a timestamped name, and then the metadata that points to it."""
    timestamp = now.strftime("%Y%m%d.%H%M%S")
    files: list[Upload] = []
    metadata: list[Upload] = []
    for module, staged in artifacts.items():
        version_path = f"{module.directory}/maven-metadata.xml"
        artifact_path = f"{module.directory.rsplit('/', 1)[0]}/maven-metadata.xml"
        previous = _read_metadata(version_path)
        last_build = previous.findtext("versioning/snapshot/buildNumber") if previous is not None else None
        value = f"{module.version.removesuffix('SNAPSHOT')}{timestamp}-{int(last_build or 0) + 1}"
        for suffix, path in staged.items():
            target = f"{module.directory}/{module.artifact_id}-{value}{suffix}"
            files += [*with_checksums(target, path.read_bytes(), ("sha1", "md5")), Upload(f"{target}.asc", sign(path))]
        for target, root in (
            (version_path, version_metadata(module, value, staged, previous)),
            (artifact_path, artifact_metadata(module, timestamp.replace(".", ""), _read_metadata(artifact_path))),
        ):
            ET.indent(root)
            document = f'<?xml version="1.0" encoding="UTF-8"?>\n{ET.tostring(root, encoding="unicode")}\n'
            metadata += with_checksums(target, document.encode(), ("sha1", "md5"))
        print(f"{module.group_id}:{module.artifact_id}:{value}: {', '.join(sorted(staged))}")

    def put(upload: Upload) -> None:
        headers = {**credentials, "Content-Type": "application/octet-stream"}
        request("PUT", f"{SNAPSHOT_REPOSITORY}/{upload.path}", headers, upload.data)

    # The metadata makes a build visible, so it follows when all the files are there.
    with ThreadPoolExecutor(PARALLEL_UPLOADS) as pool:
        list(pool.map(put, files))
    for upload in metadata:
        put(upload)
    print(f"Published {len(artifacts)} modules with {len(files) + len(metadata)} files to {SNAPSHOT_REPOSITORY}")


# ---- Releases -------------------------------------------------------------------------------


def already_published(files: Iterable[Upload]) -> bool:
    """Whether Central has exactly these files, because an earlier attempt of the job got as far as this."""
    for upload in files:
        try:
            published = request("GET", f"{RELEASE_REPOSITORY}/{upload.path}.sha1", repeatable=False)
        except (OSError, http.client.HTTPException):
            return False
        if published.split()[:1] != [hashlib.sha1(upload.data).hexdigest().encode()]:
            return False
    return True


def _wait_until_valid(deployment: str, credentials: dict[str, str]) -> None:
    """Return when Central has accepted the bundle. From then on it publishes it by itself."""
    deadline = time.monotonic() + VALIDATION_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(VALIDATION_POLL_INTERVAL)
        try:
            status = json.loads(request("POST", f"{PUBLISHER_API}/status?id={deployment}", credentials))
        except (OSError, http.client.HTTPException, ValueError) as e:
            # The bundle is with Central, so giving up on it now would leave a release half done.
            print(annotation("warning", f"could not read the status of deployment {deployment}: {e}"))
            continue
        state = status.get("deploymentState")
        if state in ("VALIDATED", "PUBLISHING", "PUBLISHED"):
            print(f"Deployment {deployment} is {state}")
            return
        if state not in ("PENDING", "VALIDATING"):
            raise PublishError(f"Central refused deployment {deployment}: {state} {json.dumps(status.get('errors'))}")
    raise PublishError(
        f"deployment {deployment} was not validated within {VALIDATION_TIMEOUT} s - "
        "see https://central.sonatype.com/publishing/deployments"
    )


def publish_release(
    artifacts: dict[Module, dict[str, Path]],
    sign: Callable[[Path], bytes],
    credentials: dict[str, str],
    name: str,
) -> None:
    """Upload everything as one bundle and wait until Central has accepted it."""
    files: list[Upload] = []
    signatures: list[Upload] = []
    for module, staged in artifacts.items():
        for suffix, path in staged.items():
            target = f"{module.directory}/{module.artifact_id}-{module.version}{suffix}"
            files.append(Upload(target, path.read_bytes()))
            signatures.append(Upload(f"{target}.asc", sign(path)))
        print(f"{module}: {', '.join(sorted(staged))}")
    if already_published(files):
        print(f"{name} is on Maven Central already, with the same content")
        return

    content = io.BytesIO()
    with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as bundle:
        for file in files:
            for upload in with_checksums(*file, algorithms=("md5", "sha1", "sha256", "sha512")):
                bundle.writestr(upload.path, upload.data)
        for signature in signatures:
            bundle.writestr(signature.path, signature.data)
    boundary = uuid.uuid4().hex
    part = 'Content-Disposition: form-data; name="bundle"; filename="central-bundle.zip"'
    body = b"".join(
        (
            f"--{boundary}\r\n{part}\r\nContent-Type: application/octet-stream\r\n\r\n".encode(),
            content.getvalue(),
            f"\r\n--{boundary}--\r\n".encode(),
        )
    )
    query = urllib.parse.urlencode({"name": name, "publishingType": "AUTOMATIC"})
    headers = {**credentials, "Content-Type": f"multipart/form-data; boundary={boundary}"}
    answer = request("POST", f"{PUBLISHER_API}/upload?{query}", headers, body, repeatable=False).decode().strip()
    try:
        deployment = str(uuid.UUID(answer))
    except ValueError as e:
        raise PublishError(f"Central answered the upload with {answer[:200]!r} instead of a deployment id") from e
    print(f"Uploaded {name} as deployment {deployment}, waiting for its validation")
    _wait_until_valid(deployment, credentials)


# ---- Commands -------------------------------------------------------------------------------


def cmd_coordinates(args: argparse.Namespace) -> None:
    root = root_module(args.repository)
    print(f"group-id={root.group_id}\nartifact-id={root.artifact_id}\nversion={root.version}")


def _publish(args: argparse.Namespace, revision: str, version: str) -> None:
    missing = [name for name in SECRETS if not os.environ.get(name)]
    if missing:
        raise PublishError(
            f"publishing to Maven Central needs the secrets {' '.join(missing)} - pass them from the caller, "
            "or set maven-build.deploy-target: github-packages in project.yml"
        )
    username, password, private_key, passphrase = (os.environ[name] for name in SECRETS)
    modules = reactor_modules(args.repository, revision)
    artifacts = staged_artifacts(args.staged, modules)
    other_version = [str(module) for module in artifacts if module.version != version]
    if other_version:
        raise PublishError(f"this run publishes {version}, not {', '.join(other_version)}")
    left_out = [module.artifact_id for module in modules if module not in artifacts]
    if left_out:
        print(f"Not published, as the POMs say: {', '.join(left_out)}")
    with signing_key(private_key, passphrase) as sign:
        if args.command == "snapshot":
            now = datetime.datetime.now(datetime.timezone.utc)
            publish_snapshot(artifacts, sign, _credentials("Basic", username, password), now)
        else:
            name = f"{modules[0].artifact_id} {version}"
            publish_release(artifacts, sign, _credentials("UserToken", username, password), name)


def cmd_snapshot(args: argparse.Namespace) -> None:
    version = root_module(args.repository).version
    if not version.endswith("-SNAPSHOT"):
        raise PublishError(f"{version} is not a snapshot version")
    _publish(args, "HEAD", version)


def cmd_release(args: argparse.Namespace) -> None:
    if args.version.endswith("-SNAPSHOT"):
        raise PublishError(f"{args.version} is not a release version")
    _publish(args, args.revision, args.version)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repository", type=Path, default=Path("."), help="Checkout of the repository to publish")
    commands = parser.add_subparsers(dest="command", required=True)
    coordinates = commands.add_parser("coordinates", help="Print the root project's coordinates for $GITHUB_OUTPUT")
    coordinates.set_defaults(run=cmd_coordinates)
    snapshot = commands.add_parser("snapshot", help="Publish the staged artifacts of the checked-out commit")
    snapshot.set_defaults(run=cmd_snapshot)
    release = commands.add_parser("release", help="Publish the staged artifacts of a release commit")
    release.add_argument("--revision", required=True, help="The release commit")
    release.add_argument("--version", required=True, help="The version to release")
    release.set_defaults(run=cmd_release)
    for command in (snapshot, release):
        command.add_argument("--staged", type=Path, required=True, help="What the build staged, as a Maven repository")

    args = parser.parse_args()
    try:
        args.run(args)
    except urllib.error.HTTPError as e:
        print(annotation("error", f"{e.url} answered HTTP {e.code} {e.reason}"), file=sys.stderr)
        return 1
    except (PublishError, PomError, OSError, http.client.HTTPException) as e:
        print(annotation("error", e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
