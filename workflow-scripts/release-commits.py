#!/usr/bin/env python3
"""Check and push the commits that release:prepare has made in a job without credentials.

reusable-maven-release.yml prepares a release where third-party code runs, and pushes it
from the job that holds the release App's token. That token may push to the default branch
past every branch rule, so the commits are not taken on trust: `verify` accepts exactly
what the maven-release-plugin does to a repository and nothing else.

* There are two commits on top of the released one, "prepare release" and "prepare for next
  development iteration", with the messages and the author the plugin gives them.
* They change nothing but the POMs of the reactor, and in those nothing but the project's
  version, the SCM tag, the output timestamp, properties that hold the project's version, and a
  property the POM itself has the release set to its version. Everything else has to stay as it
  is, comments and white space included.

The tag is created here and not handed over.

`push` puts both commits and the tag on the remote, or neither. It never overwrites the
branch: what was merged while the release was being built is merged with the release.
Run it with --dry-run before publishing, so that a conflict or a missing permission stops the
release while nothing has been published yet. A ruleset that refuses the push is found by the
real push only. Both commands can be repeated after a failure.

A release can be finished late, after a newer one, or come from a maintenance branch. `verify` says
whether it is the newest one. Another must not replace the site and the latest GitHub release.

Usage:
    ./release-commits.py verify --handover DIR --version 1.2.0 --next-version 1.3.0-SNAPSHOT
    ./release-commits.py push --branch main --version 1.2.0 [--dry-run]
"""

import argparse
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from xml.parsers import expat

from maven_pom import PomError, annotation, git, parse_pom, reactor_modules, version_key

# The build commits on this branch and bundles it into this file.
BUILD_BRANCH = "staged-release"
BUNDLE = "commits.bundle"
# Git would also fetch from a directory, or from the one a file names, and obey the configuration there.
BUNDLE_SIGNATURES = (b"# v2 git bundle\n", b"# v3 git bundle\n")
# The verified head of the release, for `push` to find.
VERIFIED_HEAD = "refs/release/head"

# The maven-release-plugin shortens gaps inside of tags when it rewrites a POM.
TAG = re.compile(r"<[^!][^>]*>")
GAP = re.compile(r"\s{2,}", re.ASCII)

PROPERTY = re.compile(r"project/(?:profiles/profile/)?properties/(?P<name>[^/]+)")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z|\d+")
# cuioss-parent-pom has the release record its version in a property, which keeps it until the next one.
RECORDED = re.compile(r"\bversions:set-property\s+-Dproperty=([\w.-]+)")

PUSH_PAUSES = (2, 5, 10, 20)


class ReleaseError(Exception):
    """A release that must not go on."""


# ---- Verification ---------------------------------------------------------------------------


def require_plain_files(directory: Path) -> None:
    """Refuse links, special files, what configures Git, and names that could be a workflow command.

    Later steps would follow a link out of the directory. They commit the site to the website, and
    log what they do.
    """
    for path in directory.rglob("*"):
        mode, name = path.lstat().st_mode, path.name
        plain = stat.S_ISREG(mode) or stat.S_ISDIR(mode)
        if not plain or name.lower().startswith(".git") or not name.isprintable() or "##[" in name:
            raise ReleaseError(
                f"the build handed over {str(path.relative_to(directory))!r} - links, special files, files of Git "
                "and names with control characters are not published"
            )


def _content(pom: str, where: str) -> list[tuple[str, str, str]]:
    """Everything there is in a POM, in order. Only the formatting of the tags does not count.

    Like Maven, this does not know namespaces: <m:version> is not <version>, whatever m stands for.
    """
    parse_pom(pom, where)
    content: list[tuple[str, str, str]] = []
    path: list[str] = []

    def add(kind: str, value: str) -> None:
        content.append(("/".join(path), kind, value))

    def start(name: str, attributes: dict[str, str]) -> None:
        path.append(name)
        add("element", name)
        for attribute, value in sorted(attributes.items()):
            add(f"attribute {attribute}", value)

    parser = expat.ParserCreate()
    # A text comes in one piece as long as the buffer can hold it, and none is longer than the POM
    parser.buffer_text, parser.buffer_size = True, len(pom.encode())
    parser.XmlDeclHandler = lambda *declaration: add("XML declaration", " ".join(map(str, declaration)))
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _: path.pop()
    parser.CharacterDataHandler = lambda text: add("text", text)
    parser.CommentHandler = lambda text: add("comment", text)
    parser.ProcessingInstructionHandler = lambda *instruction: add("instruction", " ".join(instruction))
    parser.Parse(TAG.sub(lambda tag: GAP.sub(" ", tag[0]), pom.replace("\r\n", "\n")), True)
    return content


def pom_changes(before: str, after: str, where: str) -> list[tuple[str, str, str]]:
    """The texts that differ, as (path, old, new). Any other difference is an error."""
    old, new = (_content(pom, where) for pom in (before, after))
    if [entry[:2] for entry in old] != [entry[:2] for entry in new]:
        raise ReleaseError(
            f"{where}: the release changes the structure of the POM. If that is the release plugin adding <scm> or "
            "its <tag>, write them into the POM first"
        )
    changes = [(path, kind, a, b) for (path, kind, a), (_, _, b) in zip(old, new, strict=True) if a != b]
    for path, kind, a, b in changes:
        if kind != "text":
            raise ReleaseError(
                f"{where}: the release changes the {kind} in {path or 'the document'} from {a!r} to {b!r}"
            )
    return [(path, a, b) for path, _, a, b in changes]


def _is_release_change(
    path: str, old: str, new: str, development: str, target: str, version: str, recorded: set[str]
) -> bool:
    """Whether the maven-release-plugin makes this change when it takes a POM from `development` to `target`."""
    if path == "project/scm/tag":
        return target == version and new == version
    found = PROPERTY.fullmatch(path)
    if found and found["name"].endswith("outputTimestamp"):
        return bool(TIMESTAMP.fullmatch(new))
    if found and found["name"] in recorded:
        return new == version
    return bool(found or path.endswith("/version")) and old == development and new == target


def verify_commit(repository: Path, base: str, commit: str, target: str, version: str) -> None:
    """Accept a commit that takes the reactor of `base` to the version `target` and does nothing else."""
    modules = reactor_modules(repository, base)
    poms = {module.pom for module in modules}
    recorded = set(RECORDED.findall(git(repository, "show", f"{base}:pom.xml")))
    fields = git(repository, "diff-tree", "-r", "-z", base, commit).split("\0")
    for change, path in zip(fields[::2], fields[1::2], strict=False):
        old_mode, new_mode, _, _, status = change.split()
        if (old_mode, new_mode, status) != (":100644", "100644", "M") or path not in poms:
            raise ReleaseError(f"commit {commit} changes {path!r}, and a release changes nothing but POMs")
        before, after = (git(repository, "show", f"{revision}:{path}") for revision in (base, commit))
        for element, old, new in pom_changes(before, after, path):
            if not _is_release_change(element, old, new, modules[0].version, target, version, recorded):
                raise ReleaseError(f"commit {commit} changes {element} in {path} from {old!r} to {new!r}")
    actual = reactor_modules(repository, commit)[0].version
    if actual != target:
        raise ReleaseError(f"commit {commit} has the version {actual} instead of {target}")


def is_newest(repository: Path, version: str) -> bool:
    """Whether no higher version has been released, from this branch or another one."""
    newest = max([version, *git(repository, "tag").split()], key=version_key)
    if version_key(newest) == version_key(version):
        return True
    message = f"{newest} has been released already. {version} leaves the site and the latest GitHub release as they are"
    print(annotation("notice", message), file=sys.stderr)
    return False


def verify(repository: Path, handover: Path, version: str, next_version: str) -> None:
    """Take over the release commits from the build's bundle and tag the release."""
    require_plain_files(handover)
    bundle = handover.resolve() / BUNDLE
    if not bundle.is_file() or not bundle.read_bytes().startswith(BUNDLE_SIGNATURES):
        raise ReleaseError(f"the build handed over no Git bundle {BUNDLE}")
    base = git(repository, "rev-parse", "HEAD").strip()
    fetch = ("-c", "transfer.fsckObjects=true", "fetch", "--quiet", "--no-tags")
    git(repository, *fetch, str(bundle), f"+refs/heads/{BUILD_BRANCH}:{VERIFIED_HEAD}")
    head = git(repository, "rev-parse", VERIFIED_HEAD).strip()
    try:
        _verify_history(repository, base, head, version, next_version)
    except (ReleaseError, PomError):
        git(repository, "update-ref", "-d", VERIFIED_HEAD)
        raise


def _verify_history(repository: Path, base: str, head: str, version: str, next_version: str) -> None:
    release = git(repository, "rev-parse", f"{head}^").strip()
    history = [line.split() for line in git(repository, "rev-list", "--parents", f"{base}..{head}").splitlines()]
    if history != [[head, release], [release, base]]:
        raise ReleaseError(f"the build did not put exactly two commits on top of {base}")
    name, email = (git(repository, "config", key).strip() for key in ("user.name", "user.email"))
    for commit, target, message in (
        (release, version, f"prepare release {version}"),
        (head, next_version, "prepare for next development iteration"),
    ):
        expected = f"{name} <{email}>\n{name} <{email}>\n[maven-release-plugin] {message}"
        actual = git(repository, "show", "--no-patch", "--format=%an <%ae>%n%cn <%ce>%n%B", commit).strip()
        if actual != expected:
            raise ReleaseError(f"commit {commit} is not one of the maven-release-plugin: {actual!r}")
        verify_commit(repository, base, commit, target, version)

    tag = f"refs/tags/{version}"
    if not git(repository, "for-each-ref", tag):
        git(
            repository,
            "tag",
            "--annotate",
            "--message",
            f"[maven-release-plugin] copy for tag {version}",
            version,
            release,
        )
    elif git(repository, "rev-parse", f"{tag}^{{commit}}").strip() != release:
        raise ReleaseError(f"{version} is tagged already, on another commit")
    newest = is_newest(repository, version)
    print(f"release-commit={release}\nnewest={str(newest).lower()}")


# ---- Push -----------------------------------------------------------------------------------


def _is_ancestor(repository: Path, ancestor: str, commit: str) -> bool:
    command = ["git", "-C", str(repository), "merge-base", "--is-ancestor", ancestor, commit]
    return subprocess.run(command).returncode == 0


def branch_target(repository: Path, current: str, head: str, version: str) -> str:
    """What the branch has to point to in order to hold both its present commit and the release."""
    if _is_ancestor(repository, head, current):
        return current
    if _is_ancestor(repository, current, head):
        return head
    try:
        tree = git(repository, "merge-tree", "--write-tree", current, head).strip()
    except PomError as e:
        raise ReleaseError(f"the branch has changed since the release was started and conflicts with it: {e}") from e
    print(f"The branch has moved to {current} in the meantime, merging the release into it", file=sys.stderr)
    return git(repository, "commit-tree", tree, "-p", current, "-p", head, "-m", f"Merge release {version}").strip()


def push(repository: Path, branch: str, version: str, dry_run: bool) -> None:
    """Push the release to the branch and its tag, both or neither."""
    head = git(repository, "rev-parse", VERIFIED_HEAD).strip()
    for pause in (*PUSH_PAUSES, None):
        try:
            git(repository, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{branch}")
            current = git(repository, "rev-parse", "FETCH_HEAD").strip()
            target = branch_target(repository, current, head, version)
            options = ("--atomic", "--dry-run") if dry_run else ("--atomic",)
            git(repository, "push", *options, "origin", f"{target}:refs/heads/{branch}", f"refs/tags/{version}")
            print(f"{'Can push' if dry_run else 'Pushed'} {target} to {branch}, and the tag {version}", file=sys.stderr)
            return
        except PomError as e:
            if pause is None:
                raise
            print(annotation("warning", f"{e}, trying again in {pause} s"), file=sys.stderr)
            time.sleep(pause)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repository", type=Path, default=Path("."), help="Checkout of the commit that is released")
    commands = parser.add_subparsers(dest="command", required=True)
    verify_parser = commands.add_parser(
        "verify", help="Check the commits; prints release-commit and newest for $GITHUB_OUTPUT"
    )
    verify_parser.add_argument("--handover", type=Path, required=True, help=f"Directory with the build's {BUNDLE}")
    verify_parser.add_argument("--next-version", required=True, help="The next development version")
    push_parser = commands.add_parser("push", help="Push the verified commits and the tag")
    push_parser.add_argument("--branch", required=True, help="Branch the release was started from")
    push_parser.add_argument("--dry-run", action="store_true", help="Only check that the push would work")
    for command in (verify_parser, push_parser):
        command.add_argument("--version", required=True, help="The version that is released")

    args = parser.parse_args()
    try:
        if args.command == "verify":
            verify(args.repository, args.handover, args.version, args.next_version)
        else:
            push(args.repository, args.branch, args.version, args.dry_run)
    except (ReleaseError, PomError) as e:
        print(annotation("error", e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
