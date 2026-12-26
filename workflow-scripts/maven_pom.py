"""Read a Maven reactor from its POMs, without running Maven.

The jobs that hold publishing credentials run no build tool, because a build runs
third-party code. They still have to know what the repository may publish, so they read
it from the POMs of their own checkout. The POMs come out of Git and not out of the
working tree: a release publishes the version of a commit that is never checked out.
"""

import posixpath
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import NamedTuple

# What a groupId, an artifactId and a version consist of. A property reference does not match.
COORDINATE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
XML_ENCODING = re.compile(r"""<\?xml[^>]*\sencoding\s*=\s*["']([^"']*)["']""")


class PomError(Exception):
    """A POM that cannot be read, or that does not say what it has to say."""


class Module(NamedTuple):
    """One module of the reactor and the path of its POM."""

    pom: str
    group_id: str
    artifact_id: str
    version: str

    @property
    def directory(self) -> str:
        """The directory of this version in a Maven repository."""
        return f"{self.group_id.replace('.', '/')}/{self.artifact_id}/{self.version}"

    def __str__(self) -> str:
        return f"{self.group_id}:{self.artifact_id}:{self.version}"


def git(repository: Path, *args: str) -> str:
    """Run git in the repository and return what it prints."""
    command = f"git {' '.join(args)}"
    result = subprocess.run(["git", "-C", str(repository), *args], capture_output=True)
    if result.returncode != 0:
        raise PomError(f"{command} failed: {result.stderr.decode(errors='replace').strip()}")
    try:
        return result.stdout.decode()
    except UnicodeDecodeError as e:
        raise PomError(f"{command} printed something other than UTF-8") from e


def parse_pom(text: str, where: str) -> ET.Element:
    """Parse a POM, and refuse one that Maven could read differently than this function.

    That is one with a document type, whose entities can stand for anything, and one that
    declares another encoding than the UTF-8 it was decoded with.
    """
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise PomError(f"{where} declares a document type")
    encoding = XML_ENCODING.search(text)
    if encoding and encoding[1].upper() != "UTF-8":
        raise PomError(f"{where} declares the encoding {encoding[1]!r} instead of UTF-8")
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise PomError(f"{where} is not well-formed XML: {e}") from e


def _coordinate(pom: str, root: ET.Element, name: str, inherited: bool) -> str:
    value = root.findtext(f"{{*}}{name}")
    if value is None and inherited:
        value = root.findtext(f"{{*}}parent/{{*}}{name}")
    value = (value or "").strip()
    if not COORDINATE.fullmatch(value):
        raise PomError(f"{pom}: <{name}> has to be written out, found '{value}'")
    return value


def reactor_modules(repository: Path, revision: str = "HEAD") -> list[Module]:
    """Every module of the reactor at a revision, the root project first."""
    modules: list[Module] = []
    pending = ["pom.xml"]
    seen: set[str] = set()
    while pending:
        pom = pending.pop(0)
        if pom in seen:
            continue
        seen.add(pom)
        root = parse_pom(git(repository, "show", f"{revision}:{pom}"), pom)
        modules.append(
            Module(
                pom,
                _coordinate(pom, root, "groupId", inherited=True),
                _coordinate(pom, root, "artifactId", inherited=False),
                _coordinate(pom, root, "version", inherited=True),
            )
        )
        for path in ("{*}modules/{*}module", "{*}profiles/{*}profile/{*}modules/{*}module"):
            for element in root.iterfind(path):
                target = posixpath.join(posixpath.dirname(pom), (element.text or "").strip())
                pending.append(posixpath.normpath(target if target.endswith(".xml") else f"{target}/pom.xml"))
    return modules
