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
CENTRAL_PLUGIN = "central-publishing-maven-plugin"
XML_ENCODING = re.compile(r"""<\?xml[^>]*\sencoding\s*=\s*["']([^"']*)["']""")


class PomError(Exception):
    """A POM that cannot be read, or that does not say what it has to say."""


class Module(NamedTuple):
    """One module of the reactor and the path of its POM."""

    pom: str
    group_id: str
    artifact_id: str
    version: str
    packaging: str = "jar"
    # Whether a complete build may stage nothing for it: the POMs tell CENTRAL_PLUGIN to leave it out,
    # or it belongs to the reactor in a profile only. Which profiles are active is not known here, so
    # one that leaves out a module counts, too.
    optional: bool = False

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


def annotation(level: str, message: object) -> str:
    """The workflow command that shows a message on the run.

    A message may quote what a build handed over. Escaped, it cannot end its line and start
    another command.
    """
    return f"::{level}::" + str(message).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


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


def version_key(version: str) -> tuple[bool, list[int], bool, str]:
    """What tells a higher version from a lower one.

    2.4 and 2.4.0 are the same. A version with a qualifier is lower than the one without, as in 2.4.0-beta.2,
    2.4.0-beta.10, 2.4.0-RC1, 2.4.0-SNAPSHOT, 2.4.0. As in Maven, 2.4.0-1 is higher than 2.4.0. Lower than all
    of them is what starts with no number.
    """
    start = re.split(r"[^\d.-]", version, maxsplit=1)[0]
    qualifier = version[len(start) :].lower()
    numbers = [int(number) for number in re.findall(r"\d+", start)]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    qualifier_key = re.sub(r"\d+", lambda number: number[0].zfill(20), qualifier)
    return version[:1].isdigit(), numbers, not qualifier, qualifier_key


def _coordinate(pom: str, root: ET.Element, name: str, inherited: bool) -> str:
    value = root.findtext(f"{{*}}{name}")
    if value is None and inherited:
        value = root.findtext(f"{{*}}parent/{{*}}{name}")
    value = (value or "").strip()
    if not COORDINATE.fullmatch(value):
        raise PomError(f"{pom}: <{name}> has to be written out, found '{value}'")
    return value


def _module(pom: str, root: ET.Element, optional: bool = False) -> Module:
    return Module(
        pom,
        _coordinate(pom, root, "groupId", inherited=True),
        _coordinate(pom, root, "artifactId", inherited=False),
        _coordinate(pom, root, "version", inherited=True),
        root.findtext("{*}packaging", "jar").strip(),
        optional,
    )


def _texts(root: ET.Element, path: str) -> list[str]:
    return [(element.text or "").strip() for element in root.iterfind(path)]


def root_module(repository: Path) -> Module:
    """The root project alone. The others need not even be readable."""
    return _module("pom.xml", parse_pom(git(repository, "show", "HEAD:pom.xml"), "pom.xml"))


def reactor_modules(repository: Path, revision: str = "HEAD") -> list[Module]:
    """Every module of the reactor at a revision, the root project first."""
    modules: list[Module] = []
    excluded: set[str] = set()
    pending = [("pom.xml", False)]
    seen: set[str] = set()
    while pending:
        pom, optional = pending.pop(0)
        if pom in seen:
            continue
        seen.add(pom)
        root = parse_pom(git(repository, "show", f"{revision}:{pom}"), pom)
        optional = optional or "true" in _texts(root, ".//{*}skipPublishing")
        for plugin in root.iterfind(".//{*}plugin"):
            if CENTRAL_PLUGIN in _texts(plugin, "{*}artifactId"):
                excluded.update(_texts(plugin, ".//{*}excludeArtifacts/*"))
        modules.append(_module(pom, root, optional))
        for parent, in_profile in (("", False), ("{*}profiles/{*}profile/", True)):
            for path in _texts(root, f"{parent}{{*}}modules/{{*}}module"):
                target = posixpath.join(posixpath.dirname(pom), path)
                target = posixpath.normpath(target if target.endswith(".xml") else f"{target}/pom.xml")
                pending.append((target, optional or in_profile))
    return [module._replace(optional=module.optional or module.artifact_id in excluded) for module in modules]
