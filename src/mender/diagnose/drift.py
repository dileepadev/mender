"""Dependency drift: read what the installer said, and propose a version.

Three situations have an answer that is already written down somewhere:

* A pinned version that no longer exists, when its neighbours do.
* Two requirements that cannot both hold, when one of them just changed.
* A package that updated itself into something incompatible, when a lockfile
  still records the version that worked.

Only the constraint on a package the repository already declares is ever
changed, and only in a manifest it has opened to Mender. Anything else — a
package that is not declared, a conflict between two transitive dependencies, a
version that would have to be guessed — is handed to a human.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from mender.dependencies import (
    DirectRequirement,
    direct_requirements,
    locked_version,
    replace_requirement,
    with_specifier,
)
from mender.diagnose.agent import DiagnosisRequest, ProposedEdit
from mender.diagnose.editing import UnrepairableError, read_editable

LOCKED_CONFIDENCE = 0.9
SIBLING_CONFIDENCE = 0.85
CONFLICT_CONFIDENCE = 0.9
UNEXPLAINED_CONFLICT_CONFIDENCE = 0.7
"""For a conflict the history does not explain.

Either side could be the one to move. Below the default threshold on purpose.
"""

_MISSING_VERSION = re.compile(
    r"Could not find a version that satisfies the requirement (?P<requirement>[^\n(]+?)\s*"
    r"(?:\((?!from versions)[^\n]*?\)\s*)?\(from versions: (?P<versions>[^)\n]*)\)"
)
_UV_MISSING_VERSION = re.compile(
    r"there is no version of (?P<requirement>[\w.-]+(?:\[[\w,.-]+\])?==[\w.+!-]+)"
)
_USER_REQUESTED = re.compile(r"^\s*The user requested (?P<requirement>[^\n]+?)\s*$", re.MULTILINE)
_DEPENDS_ON = re.compile(
    r"^\s*(?P<dependent>[\w.-]+)(?:\[[\w,.-]+\])? (?P<version>[^\s]+) depends on "
    r"(?P<requirement>[^\n]+?)\s*$",
    re.MULTILINE,
)


class DriftRepair(NamedTuple):
    """A proposed change to one version constraint."""

    edits: list[ProposedEdit]
    root_cause: str
    confidence: float
    notes: str


def repair_resolution(request: DiagnosisRequest) -> DriftRepair:
    """Repair dependencies that will not install.

    Args:
        request: The diagnosis packet, with the installer's output.

    Returns:
        The changed constraint and why it was chosen.

    Raises:
        UnrepairableError: If the output does not determine a version.
    """
    output = request.failing_output
    missing = _MISSING_VERSION.search(output)
    if missing is not None:
        listed = [text.strip() for text in missing["versions"].split(",")]
        return _nonexistent_version(request, missing["requirement"], listed)
    missing = _UV_MISSING_VERSION.search(output)
    if missing is not None:
        return _nonexistent_version(request, missing["requirement"], [])
    if _DEPENDS_ON.search(output) is not None:
        return _conflict(request, output)
    raise UnrepairableError(
        "The dependencies could not be installed, and the output does not say which version "
        "would work."
    )


def repair_drifted_import(request: DiagnosisRequest, module: str) -> DriftRepair:
    """Pin a third-party package back to the version that worked.

    Args:
        request: The diagnosis packet.
        module: The module that no longer provides what is imported from it.

    Returns:
        The pin and where the version came from.

    Raises:
        UnrepairableError: If the package is not declared, or no lockfile
            records a version of it.
    """
    package = module.partition(".")[0]
    declared = _declared_once(request, package)
    locked = locked_version(request.workspace, package)
    if locked is None:
        raise UnrepairableError(
            f"{module!r} comes from the dependency {declared.name}, which no longer provides "
            f"what this repository imports. No lockfile records the version that did."
        )
    if Requirement(declared.text).specifier == SpecifierSet(f"=={locked}"):
        raise UnrepairableError(
            f"{declared.name} is already pinned to {locked}, the version in the lockfile. This "
            f"is not drift: the code and the pin disagree."
        )
    return _change(
        request,
        declared,
        f"=={locked}",
        root_cause=(
            f"{declared.path} allows {declared.name} to update ({declared.text!r}), and a newer "
            f"release no longer provides what {module!r} is imported for."
        ),
        confidence=LOCKED_CONFIDENCE,
        notes=f"The lockfile records {declared.name} {locked}, so that is what is pinned.",
    )


# --- The two ways an install fails -------------------------------------------


def _nonexistent_version(request: DiagnosisRequest, text: str, listed: list[str]) -> DriftRepair:
    """Replace a pin on a version that is not there."""
    wanted = _requirement(text)
    pins = [item for item in wanted.specifier if item.operator == "=="]
    if len(wanted.specifier) != 1 or not pins or pins[0].version.endswith(".*"):
        raise UnrepairableError(
            f"No available version satisfies {text.strip()!r}, and it is not a pin on a single "
            f"version. Which range was meant is not something the output says."
        )
    pinned = pins[0].version
    declared = _declared_once(request, wanted.name)
    if Requirement(declared.text).specifier != wanted.specifier:
        raise UnrepairableError(
            f"{wanted.name}=={pinned} does not exist, and it is not the version {declared.path} "
            f"asks for. Another package requires it."
        )

    cause = f"{declared.path} pins {declared.name} to {pinned}, which does not exist."
    locked = locked_version(request.workspace, wanted.name)
    if locked is not None and locked != pinned and (not listed or locked in listed):
        return _change(
            request,
            declared,
            f"=={locked}",
            root_cause=cause,
            confidence=LOCKED_CONFIDENCE,
            notes=f"The lockfile records {declared.name} {locked}, so that is what is pinned.",
        )

    sibling = _nearest_patch_release(pinned, listed)
    if sibling is None:
        raise UnrepairableError(
            f"{cause} No other release in the same minor series does either, so any "
            f"replacement would be a guess about compatibility."
        )
    return _change(
        request,
        declared,
        f"=={sibling}",
        root_cause=cause,
        confidence=SIBLING_CONFIDENCE,
        notes=(
            f"{sibling} is the closest release to it in the same minor series, where a change "
            f"in behaviour is least likely."
        ),
    )


def _nearest_patch_release(pinned: str, listed: list[str]) -> str | None:
    """Find the closest release that shares a version's major and minor numbers."""
    try:
        target = Version(pinned)
    except InvalidVersion:
        return None
    siblings: list[Version] = []
    for text in listed:
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        same_series = (version.epoch, version.major, version.minor) == (
            target.epoch,
            target.major,
            target.minor,
        )
        if same_series and not version.is_prerelease:
            siblings.append(version)
    newer = [version for version in siblings if version > target]
    if newer:
        return str(min(newer))
    return str(max(siblings)) if siblings else None


def _conflict(request: DiagnosisRequest, output: str) -> DriftRepair:
    """Move a direct pin to where the package that needs it can be installed."""
    dependents = {
        (match["dependent"], match["version"], match["requirement"])
        for match in _DEPENDS_ON.finditer(output)
    }
    requested = {match["requirement"] for match in _USER_REQUESTED.finditer(output)}
    if len(dependents) != 1 or len(requested) != 1:
        raise UnrepairableError(
            "More than two requirements are in conflict. Which one should give way is a "
            "decision about the project, not a repair."
        )
    dependent, version, needs = dependents.pop()
    needed, pinned = _requirement(needs), _requirement(requested.pop())
    if canonicalize_name(needed.name) != canonicalize_name(pinned.name) or not needed.specifier:
        raise UnrepairableError("The conflict is not between a pin and what depends on it.")

    declared = _declared_once(request, needed.name)
    explained = _changed_in(request.diff_since_last_green, dependent) and not _changed_in(
        request.diff_since_last_green, needed.name
    )
    # pip prints the constraint it was given, in an order of its own.
    ordered = ",".join(sorted((str(item) for item in needed.specifier), reverse=True))
    return _change(
        request,
        declared,
        ordered,
        root_cause=(
            f"{declared.path} asks for {declared.text!r}, and {dependent} {version} needs "
            f"{needs!r}."
        ),
        confidence=CONFLICT_CONFIDENCE if explained else UNEXPLAINED_CONFLICT_CONFIDENCE,
        notes=(
            f"{dependent} changed since the last green run and {declared.name} did not, so the "
            f"constraint that was left behind is the one that moves."
            if explained
            else f"Nothing in the history says whether {dependent} or {declared.name} should move."
        ),
    )


# --- Shared ------------------------------------------------------------------


def _requirement(text: str) -> Requirement:
    """Parse a requirement out of an installer's message.

    pip joins the parts of a constraint with "and" when it explains a conflict.
    """
    try:
        return Requirement(text.strip().replace(" and ", ","))
    except InvalidRequirement as exc:
        raise UnrepairableError(f"{text.strip()!r} is not a requirement Mender can read.") from exc


def _changed_in(diff: str, package: str) -> bool:
    """Whether a diff adds a line that starts by naming a package."""
    name = re.sub(r"[-_.]+", "[-_.]+", canonicalize_name(package))
    return (
        re.search(rf"^\+(?!\+)\s*[\"']?{name}(?![\w.-])", diff, re.MULTILINE | re.IGNORECASE)
        is not None
    )


def _declared_once(request: DiagnosisRequest, package: str) -> DirectRequirement:
    """Find the one place a repository declares a package."""
    declared = direct_requirements(request.workspace, package)
    if not declared:
        raise UnrepairableError(
            f"{package!r} is not a dependency this repository declares. Adding one is a "
            f"decision about what code gets installed, and not Mender's to make."
        )
    if len(declared) > 1:
        places = ", ".join(sorted({item.path for item in declared}))
        raise UnrepairableError(
            f"{package!r} is declared more than once ({places}). Changing one of them would "
            f"leave the others to disagree with it."
        )
    return declared[0]


def _change(
    request: DiagnosisRequest,
    declared: DirectRequirement,
    specifier: str,
    *,
    root_cause: str,
    confidence: float,
    notes: str,
) -> DriftRepair:
    """Write a new constraint into the manifest that declares a package."""
    source = read_editable(request, declared.path)
    replacement = with_specifier(declared.text, specifier)
    updated = replace_requirement(source, declared.path, declared.text, replacement)
    if updated == source:
        raise UnrepairableError(
            f"{declared.text!r} could not be found in {declared.path} to be changed."
        )
    return DriftRepair(
        [ProposedEdit(path=declared.path, content=updated)],
        root_cause,
        confidence,
        f"{declared.text!r} becomes {replacement!r}. {notes}",
    )
