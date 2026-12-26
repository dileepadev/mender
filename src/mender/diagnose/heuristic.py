"""A deterministic agent for the failure classes that do not need judgement.

Some failures have exactly one correct repair, derivable from the error message
and the code. An incomplete rename is one: the log names the symbol that
disappeared, the module says what replaced it, and finishing the rename is the
only fix that respects what the author was doing. An unused import flagged by
the linter is another, and so is a file the formatter would lay out differently.

Running these through a model would add cost, latency, and a chance of a
creative answer to a question that has a boring correct one. This agent handles
them without a network call, and abstains — loudly — on everything else.
"""

from __future__ import annotations

import ast
import difflib
import re
import textwrap
from collections.abc import Iterable
from pathlib import Path

from mender.classify import FailureClass
from mender.dependencies import direct_requirements
from mender.diagnose.agent import (
    Diagnosis,
    DiagnosisRequest,
    ProposedEdit,
    RegressionTest,
)
from mender.diagnose.drift import DriftRepair, repair_drifted_import, repair_resolution
from mender.diagnose.editing import UnrepairableError, editable, read_editable
from mender.diagnose.type_errors import repair_type_errors
from mender.policy.weakening import is_test_file
from mender.sandbox.rewrite import python_files

CLOSE_MATCH_CUTOFF = 0.6
AUTHORED_LINE_LENGTH = 79
"""PEP 8's limit, the strictest a repository's linter is likely to enforce."""

_F401_PATTERNS = (
    # Concise layout: path, position, then the rule code.
    re.compile(
        r"^\s*(?P<path>[\w./-]+\.py):(?P<line>\d+):\d+: F401 (?:\[\*\] )?"
        r"`(?P<name>[\w.]+)` imported but unused",
        re.MULTILINE,
    ),
    # Full layout: the rule code first, the location on the next line.
    re.compile(
        r"^F401 (?:\[\*\] )?`(?P<name>[\w.]+)` imported but unused\n"
        r"\s*-->\s(?P<path>[\w./-]+\.py):(?P<line>\d+):\d+",
        re.MULTILINE,
    ),
)


class HeuristicAgent:
    """Repairs the mechanical failure classes without consulting a model."""

    name = "heuristic"

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        """Diagnose a reproduced failure, or abstain.

        Args:
            request: The assembled diagnosis packet.

        Returns:
            A diagnosis with edits when the class is one this agent handles, and
            a zero-edit diagnosis explaining why not when it is not.
        """
        handlers = {
            FailureClass.IMPORT_ERROR: self._incomplete_rename,
            FailureClass.LINT: self._unused_imports,
            FailureClass.FORMAT: self._formatting,
            FailureClass.TYPE_ERROR: self._type_errors,
            FailureClass.DEPENDENCY_DRIFT: self._unresolvable_dependencies,
        }
        handler = handlers.get(request.classification.failure_class)
        if handler is None:
            return self._abstain(
                f"No deterministic repair exists for a "
                f"{request.classification.failure_class} failure."
            )
        try:
            return handler(request)
        except UnrepairableError as reason:
            return self._abstain(str(reason))

    # --- Broken imports ------------------------------------------------------

    def _incomplete_rename(self, request: DiagnosisRequest) -> Diagnosis:
        """Finish a rename whose call sites were not all updated."""
        detail = request.classification.detail
        missing, module = detail.get("name"), detail.get("module")
        if module and not missing and "." in module and _is_dependency(request, module):
            return self._drifted(repair_drifted_import(request, module))
        if not missing or not module:
            return self._abstain(
                "The import error does not name both a symbol and a module, so "
                "the rename cannot be resolved deterministically."
            )

        module_path = _resolve_module(request.workspace, module)
        if module_path is None and _is_dependency(request, module):
            return self._drifted(repair_drifted_import(request, module))
        if module_path is None:
            return self._abstain(
                f"Module {module!r} is imported but has no file in the workspace. "
                f"This is a missing dependency or a deleted module, not a rename."
            )

        replacement = _closest_definition(request.workspace / module_path, missing)
        if replacement is None:
            return self._abstain(
                f"Module {module!r} defines nothing resembling {missing!r}, so the "
                f"symbol was removed rather than renamed. A human should decide "
                f"what replaces it."
            )

        edits = _rewrite_symbol(request, missing, replacement)
        if not edits:
            return self._abstain(
                f"{missing!r} is not referenced anywhere Mender is allowed to edit."
            )

        modules = _importable_modules(edit.path for edit in edits)
        regression = _import_regression_test(module, modules, missing, replacement)

        return Diagnosis(
            root_cause=(
                f"{missing!r} was renamed to {replacement!r} in {module}, but "
                f"{'1 file still uses' if len(edits) == 1 else f'{len(edits)} files still use'} "
                f"the old name, so the import fails."
            ),
            confidence=0.9,
            edits=edits,
            regression_test=regression,
            agent=self.name,
            notes=(
                "Renaming the definition back would also turn the pipeline green "
                "and would undo a deliberate change. The minimal patch that "
                "respects the author's intent is to finish the rename."
            ),
        )

    # --- Lint ----------------------------------------------------------------

    def _unused_imports(self, request: DiagnosisRequest) -> Diagnosis:
        """Remove imports the linter reported as unused."""
        by_file: dict[str, list[tuple[int, str]]] = {}
        for pattern in _F401_PATTERNS:
            for match in pattern.finditer(request.failing_output):
                findings = by_file.setdefault(match.group("path"), [])
                finding = (int(match.group("line")), match.group("name"))
                if finding not in findings:
                    findings.append(finding)
        if not by_file:
            return self._abstain(
                "The lint failure is not an unused import, which is the only "
                "lint rule this agent repairs deterministically."
            )

        edits: list[ProposedEdit] = []
        for path, findings in by_file.items():
            if not editable(request, path):
                continue
            source = read_editable(request, path)
            updated = source
            for line_number, name in sorted(findings, reverse=True):
                updated = _remove_import(updated, line_number, name)
            if updated != source:
                edits.append(ProposedEdit(path=path, content=updated))

        if not edits:
            return self._abstain(
                "Every unused import the linter reported is outside the paths "
                "Mender is allowed to edit."
            )

        removed = sum(len(findings) for findings in by_file.values())
        return Diagnosis(
            root_cause=(
                f"{removed} unused import(s) across {len(edits)} file(s) fail the "
                f"linter (ruff F401)."
            ),
            confidence=0.9,
            edits=edits,
            regression_test=None,
            agent=self.name,
            notes=(
                "No new test is added: the lint command is itself the check that "
                "fails before this patch and passes after it."
            ),
        )

    # --- Formatting ----------------------------------------------------------

    def _formatting(self, request: DiagnosisRequest) -> Diagnosis:
        """Accept what the repository's own formatter would write."""
        if not request.formatted:
            return self._abstain(
                "The code is not formatted the way this repository wants it. Its own "
                "formatter knows the repair: set `format_fix_command` in mender.yaml "
                "and Mender will run it."
            )
        outside = [path for path in request.formatted if not editable(request, path)]
        if outside:
            return self._abstain(
                f"The formatter would also change {', '.join(outside)}, which Mender is not "
                f"allowed to edit. Formatting the rest would leave the check red."
            )
        return Diagnosis(
            root_cause=(
                f"{len(request.formatted)} file(s) are not laid out the way the formatter "
                f"this repository uses would lay them out."
            ),
            confidence=0.95,
            edits=[
                ProposedEdit(path=path, content=content)
                for path, content in request.formatted.items()
            ],
            regression_test=None,
            agent=self.name,
            notes=(
                "Written by the repository's own formatter, run in the sandbox. No new test "
                "is added: the formatting check is itself the check that fails before this "
                "patch and passes after it."
            ),
        )

    # --- Types ---------------------------------------------------------------

    def _type_errors(self, request: DiagnosisRequest) -> Diagnosis:
        """Repair type errors the type checker already explained how to fix."""
        repair = repair_type_errors(request)
        return Diagnosis(
            root_cause=f"The type checker fails on {repair.summary}.",
            confidence=repair.confidence,
            edits=repair.edits,
            regression_test=None,
            agent=self.name,
            notes=(
                "Nothing is suppressed. No new test is added: the type checker is itself the "
                "check that fails before this patch and passes after it."
            ),
        )

    # --- Dependencies --------------------------------------------------------

    def _unresolvable_dependencies(self, request: DiagnosisRequest) -> Diagnosis:
        """Change the version constraint that stops dependencies installing."""
        return self._drifted(repair_resolution(request))

    def _drifted(self, repair: DriftRepair) -> Diagnosis:
        """Turn a changed constraint into a diagnosis."""
        return Diagnosis(
            root_cause=repair.root_cause,
            confidence=repair.confidence,
            edits=repair.edits,
            regression_test=None,
            agent=self.name,
            notes=(
                f"{repair.notes} The lockfile, if there is one, is not regenerated here: that "
                f"is the resolver's job. No new test is added: the command that failed is the "
                f"check that fails before this patch and passes after it."
            ),
        )

    # --- Abstention ----------------------------------------------------------

    def _abstain(self, reason: str) -> Diagnosis:
        """Return a diagnosis that proposes nothing, and says why."""
        return Diagnosis(
            root_cause=reason,
            confidence=0.0,
            edits=[],
            regression_test=None,
            agent=self.name,
        )


# --- Module and symbol resolution --------------------------------------------


def _resolve_module(workspace: Path, module: str) -> str | None:
    """Find the file backing a dotted module name, if the repository has one."""
    relative = Path(*module.split("."))
    for root in ("", "src"):
        for candidate in (relative.with_suffix(".py"), relative / "__init__.py"):
            path = Path(root) / candidate if root else candidate
            if (workspace / path).is_file():
                return path.as_posix()
    return None


def _is_dependency(request: DiagnosisRequest, module: str) -> bool:
    """Whether a module comes from a package this repository declares."""
    package = module.partition(".")[0]
    return _resolve_module(request.workspace, package) is None and bool(
        direct_requirements(request.workspace, package)
    )


def _closest_definition(module_file: Path, missing: str) -> str | None:
    """Find the top-level name in a module that a missing symbol became.

    Uses the closest textual match among the module's public definitions. A
    rename is nearly always a small edit to a name; anything that is not a close
    match is a removal, and this agent abstains on those.
    """
    try:
        tree = ast.parse(module_file.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None

    names: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            names.extend(target.id for target in node.targets if isinstance(target, ast.Name))
    if missing in names:
        return None  # The symbol is present; this is not an incomplete rename.

    matches = difflib.get_close_matches(missing, names, n=1, cutoff=CLOSE_MATCH_CUTOFF)
    return matches[0] if matches else None


def _rewrite_symbol(request: DiagnosisRequest, old: str, new: str) -> list[ProposedEdit]:
    """Replace whole-word occurrences of a symbol everywhere it is allowed."""
    pattern = re.compile(rf"\b{re.escape(old)}\b")
    edits: list[ProposedEdit] = []
    for path in python_files(request.workspace):
        if not editable(request, path):
            continue
        try:
            source = read_editable(request, path)
        except UnrepairableError:
            continue
        if old not in source:
            continue
        updated = pattern.sub(new, source)
        if updated != source:
            edits.append(ProposedEdit(path=path, content=updated))
    return edits


# --- Import rewriting --------------------------------------------------------


def _remove_import(source: str, line_number: int, qualified: str) -> str:
    """Drop one unused name from the import statement on a given line.

    A single-name import is removed outright. A multi-name import keeps its
    other names, so removing one unused symbol never silently deletes three
    used ones.
    """
    lines = source.splitlines(keepends=True)
    if not 1 <= line_number <= len(lines):
        return source
    index = line_number - 1
    raw = lines[index]
    stripped = raw.strip()
    indent = raw[: len(raw) - len(raw.lstrip())]

    try:
        statement = ast.parse(stripped).body[0]
    except (SyntaxError, IndexError):
        return source
    if not isinstance(statement, ast.Import | ast.ImportFrom):
        return source

    kept = [alias for alias in statement.names if not _is_alias(statement, alias, qualified)]
    if len(kept) == len(statement.names):
        return source
    if not kept:
        del lines[index]
        return "".join(lines)

    statement.names = kept
    newline = "\n" if raw.endswith("\n") else ""
    lines[index] = f"{indent}{ast.unparse(statement)}{newline}"
    return "".join(lines)


def _is_alias(statement: ast.Import | ast.ImportFrom, alias: ast.alias, qualified: str) -> bool:
    """Whether an alias is the one the linter named."""
    if alias.asname == qualified or alias.name == qualified:
        return True
    if isinstance(statement, ast.ImportFrom) and statement.module:
        return f"{statement.module}.{alias.name}" == qualified
    return False


# --- Regression test authoring -----------------------------------------------


def _importable_modules(paths: Iterable[str]) -> list[str]:
    """Convert repository paths into importable dotted module names."""
    modules: list[str] = []
    for text in paths:
        if is_test_file(text) or not text.endswith(".py"):
            continue
        trimmed = text[4:] if text.startswith("src/") else text
        dotted = trimmed[:-3].replace("/", ".")
        dotted = dotted.removesuffix(".__init__")
        if dotted:
            modules.append(dotted)
    return sorted(set(modules))


def _import_regression_test(
    module: str, modules: list[str], old: str, new: str
) -> RegressionTest | None:
    """Author a test that fails while any call site still uses the old name.

    Importing a module executes its imports, so a stale reference raises at
    collection time. The test therefore fails without the patch and passes with
    it, which is exactly what the proof step has to demonstrate.

    The file has to satisfy the repository's own linter and formatter as well,
    or a correct fix is turned down for how its test is laid out. So nothing in
    it grows with the names involved except the prose, which is wrapped, and the
    names themselves.
    """
    targets = sorted(set(modules) | {module})
    if not targets:
        return None
    slug = module.replace(".", "_")
    path = f"tests/test_mender_regression_{slug}.py"
    listed = "\n".join(f'    "{name}",' for name in targets)
    explanation = textwrap.fill(
        f"Guards the rename of `{old}` to `{new}` in `{module}`. Importing a module "
        f"listed here fails while it still refers to the old name.",
        width=AUTHORED_LINE_LENGTH,
        break_long_words=False,
        break_on_hyphens=False,
    )
    content = f'''"""Regression test authored by Mender.

{explanation}
"""

from __future__ import annotations

import importlib

MODULES = [
{listed}
]


def test_every_call_site_imports() -> None:
    for name in MODULES:
        importlib.import_module(name)
'''
    return RegressionTest(
        path=path,
        content=content,
        test_id=f"{path}::test_every_call_site_imports",
        rationale=(
            f"Importing each call site fails with the stale reference to "
            f"`{old}` and succeeds once the rename is finished."
        ),
    )
