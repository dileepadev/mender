"""Reading dependency manifests, and changing one version constraint in one.

Used from both sides of the policy line. The deterministic agent uses it to
propose a pin; the policy engine uses it to check that a pin is all that was
proposed. Lockfiles are read here for what they say about the last version that
worked. They are never written: a lockfile is generated, and a hand-edited one
is a hash nobody computed.
"""

from __future__ import annotations

import re
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

REQUIREMENTS_NAMES: tuple[str, ...] = ("requirements*.txt", "constraints*.txt")
LOCKFILE_NAMES: tuple[str, ...] = (
    "uv.lock",
    "poetry.lock",
    "pdm.lock",
    "Pipfile.lock",
    "pylock.toml",
    "pylock.*.toml",
)
_TOML_LOCKFILES = ("uv.lock", "poetry.lock", "pdm.lock")


class DirectRequirement(NamedTuple):
    """One dependency a repository declares by hand."""

    path: str
    name: str
    text: str
    """The requirement exactly as written, for finding it again."""


class RequirementsFile(NamedTuple):
    """A parsed ``requirements.txt``."""

    requirements: list[Requirement]
    other: list[str]
    """Options, URLs, and anything else that is not a plain requirement."""


def is_requirements_file(path: str) -> bool:
    """Whether a path is a pip requirements or constraints file."""
    pure = PurePosixPath(path)
    if any(fnmatchcase(pure.name, pattern) for pattern in REQUIREMENTS_NAMES):
        return True
    return pure.suffix == ".txt" and pure.parent.name == "requirements"


def is_pyproject(path: str) -> bool:
    """Whether a path is a ``pyproject.toml``."""
    return PurePosixPath(path).name == "pyproject.toml"


def is_lockfile(path: str) -> bool:
    """Whether a path is a generated lockfile."""
    name = PurePosixPath(path).name
    return any(fnmatchcase(name, pattern) for pattern in LOCKFILE_NAMES)


def is_manifest(path: str) -> bool:
    """Whether changing a path changes what gets installed."""
    return is_requirements_file(path) or is_pyproject(path) or is_lockfile(path)


def _logical_lines(text: str) -> list[str]:
    """Split a requirements file into lines, joining continuations."""
    return re.sub(r"\\\r?\n", " ", text).splitlines()


def _strip_comment(line: str) -> str:
    """Drop a trailing comment the way pip does: only after whitespace."""
    return re.sub(r"(^|\s+)#.*$", "", line).strip()


def parse_requirements(text: str) -> RequirementsFile:
    """Parse a requirements file into plain requirements and everything else.

    Args:
        text: The file's contents.

    Returns:
        The requirements that name a package and a version constraint, and the
        lines that do anything else.
    """
    requirements: list[Requirement] = []
    other: list[str] = []
    for line in _logical_lines(text):
        entry = _strip_comment(line)
        if not entry:
            continue
        try:
            requirement = Requirement(entry)
        except InvalidRequirement:
            other.append(entry)
            continue
        if requirement.url is not None:
            other.append(entry)
        else:
            requirements.append(requirement)
    return RequirementsFile(requirements, other)


def pyproject_requirements(data: dict[str, Any]) -> list[str]:
    """Collect every requirement string a ``pyproject.toml`` declares."""
    found: list[str] = []
    project = data.get("project")
    if isinstance(project, dict):
        found += _strings(project.get("dependencies"))
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for group in optional.values():
                found += _strings(group)
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for group in groups.values():
            found += _strings(group)
    return found


def without_dependencies(data: dict[str, Any]) -> dict[str, Any]:
    """Return a ``pyproject.toml`` with its dependency lists taken out."""
    rest = dict(data)
    rest.pop("dependency-groups", None)
    project = rest.get("project")
    if isinstance(project, dict):
        rest["project"] = {
            key: value
            for key, value in project.items()
            if key not in {"dependencies", "optional-dependencies"}
        }
    return rest


def _strings(value: Any) -> list[str]:  # noqa: ANN401 - parsed TOML
    """Keep the string entries of a TOML array."""
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def direct_requirements(workspace: Path, name: str) -> list[DirectRequirement]:
    """Find every place a repository declares a dependency by hand.

    Args:
        workspace: The repository root.
        name: The distribution's name, in any spelling.

    Returns:
        Each declaration, with the text it was written as.
    """
    wanted = canonicalize_name(name)
    found: list[DirectRequirement] = []
    candidates = sorted(
        {
            *workspace.glob("*.txt"),
            *workspace.glob("requirements/*.txt"),
            workspace / "pyproject.toml",
        }
    )
    for path in candidates:
        relative = path.relative_to(workspace).as_posix()
        if not path.is_file() or not (is_requirements_file(relative) or is_pyproject(relative)):
            continue
        try:
            text = path.read_text(encoding="utf-8")
            entries = (
                pyproject_requirements(tomllib.loads(text))
                if is_pyproject(relative)
                else [_strip_comment(line) for line in _logical_lines(text)]
            )
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        for entry in dict.fromkeys(entries):
            try:
                requirement = Requirement(entry)
            except InvalidRequirement:
                continue
            if requirement.url is None and canonicalize_name(requirement.name) == wanted:
                found.append(DirectRequirement(relative, requirement.name, entry))
    return found


def with_specifier(requirement: str, specifier: str) -> str:
    """Replace a requirement's version constraint, keeping everything else."""
    parsed = Requirement(requirement)
    extras = f"[{','.join(sorted(parsed.extras))}]" if parsed.extras else ""
    marker = f"; {parsed.marker}" if parsed.marker else ""
    return f"{parsed.name}{extras}{specifier}{marker}"


def replace_requirement(text: str, path: str, old: str, new: str) -> str:
    """Rewrite one requirement in a manifest, leaving the rest byte for byte.

    Args:
        text: The manifest's contents.
        path: Its path, which decides how requirements are delimited.
        old: The requirement exactly as written.
        new: What to write instead.

    Returns:
        The updated contents, unchanged when ``old`` was not found.
    """
    if is_pyproject(path):
        for quote in ('"', "'"):
            text = text.replace(f"{quote}{old}{quote}", f"{quote}{new}{quote}")
        return text
    return re.sub(
        rf"(?m)^(\s*){re.escape(old)}(?=\s*(?:#|$))", lambda m: f"{m.group(1)}{new}", text
    )


def locked_version(workspace: Path, name: str) -> str | None:
    """Look up the version a repository's lockfile records for a package.

    Args:
        workspace: The repository root.
        name: The distribution's name, in any spelling.

    Returns:
        The locked version, or ``None`` when no lockfile names exactly one.
    """
    wanted = canonicalize_name(name)
    for filename in _TOML_LOCKFILES:
        path = workspace / filename
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        packages = data.get("package")
        versions = {
            str(package["version"])
            for package in (packages if isinstance(packages, list) else [])
            if isinstance(package, dict)
            and "version" in package
            and canonicalize_name(str(package.get("name", ""))) == wanted
        }
        if len(versions) == 1:
            return versions.pop()
    return None
