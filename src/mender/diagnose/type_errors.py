"""Type errors whose repair the type checker has already spelled out.

mypy says exactly what is wrong for a handful of errors: a typing name nobody
imported, a function that returns nothing and does not say so, a parameter that
defaults to ``None`` and is not annotated for it, a suppression that no longer
suppresses anything. Each has one repair, and it is not silencing the checker.

It is all or nothing. A type checker that still reports one error is still red,
so a finding this module does not know how to repair means no patch at all.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from collections import defaultdict
from typing import NamedTuple

from mender.diagnose.agent import DiagnosisRequest, ProposedEdit
from mender.diagnose.editing import (
    Replacement,
    UnrepairableError,
    column,
    parse,
    read_editable,
    renamed_in_diff,
    replace_spans,
)

type FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

ANNOTATION_CONFIDENCE = 0.9
RENAME_CONFIDENCE = 0.85
SPELLING_CONFIDENCE = 0.6
"""For a rename suggested only by two names looking alike.

Below the default threshold on purpose. ``tax`` and ``tag`` look alike, and code
that reads the wrong one type-checks perfectly.
"""

MAX_WRAPPED_LINES = 6

_DIAGNOSTIC = re.compile(
    r"^(?P<path>[^\s:][^:\n]*\.pyi?):(?P<line>\d+)(?::\d+){0,3}: "
    r"(?P<severity>error|note): (?P<message>.*)$"
)
_CODE = re.compile(r"^(?P<message>.*?)\s+\[(?P<code>[a-z][a-z0-9-]*)\]$")
_TOTAL = re.compile(r"^Found (?P<count>\d+) errors? in \d+ files?", re.MULTILINE)

_UNDEFINED = re.compile(r'^Name "(?P<name>\w+)" is not defined$')
_SUGGESTED_IMPORT = re.compile(r'\(Suggestion: "from typing import (?P<name>\w+)"\)')
_UNUSED_IGNORE = re.compile(r'^Unused "type: ignore(?:\[(?P<codes>[^\]]+)\])?" comment$')
_MISSING_RETURN = "Function is missing a return type annotation"
_IMPLICIT_OPTIONAL = re.compile(
    r'^Incompatible default for (?:argument|parameter) "(?P<name>\w+)" '
    r'\(default has type "None", (?:argument|parameter) has type ".+"\)$'
)
_MISSPELT = re.compile(
    r'^(?P<owner>Module(?: "(?P<module>[\w.]+)")?|"[^"]+") has no attribute "(?P<old>\w+)"; '
    r'maybe "(?P<new>\w+)"\?$'
)
_RETURNS_ANY = re.compile(r'^Returning Any from function declared to return ".+"$')
_UNTYPED_CALL = re.compile(r'^Call to untyped function "(?P<name>\w+)" in typed context$')


class Finding(NamedTuple):
    """One error mypy reported, with the notes attached to it."""

    path: str
    line: int
    message: str
    code: str
    notes: tuple[str, ...] = ()


class TypeRepair(NamedTuple):
    """A proposed repair for every type error in a run."""

    edits: list[ProposedEdit]
    summary: str
    confidence: float


class _FileRepair:
    """The changes collected for one file."""

    def __init__(self, path: str, source: str) -> None:
        self.path = path
        self.source = source
        self.lines = source.splitlines(keepends=True)
        self.tree = parse(path, source)
        self.replacements: list[Replacement] = []
        self.imports: set[str] = set()
        self.annotated: set[str] = set()
        self.renamed = False

    def finish(self) -> str:
        """Apply everything collected."""
        updated = replace_spans(self.source, self.replacements)
        for name in sorted(self.imports):
            updated = add_typing_import(updated, name)
        return updated


def parse_findings(output: str) -> list[Finding]:
    """Read mypy's errors, including the ones ``--pretty`` wrapped.

    Args:
        output: Everything the type checker printed.

    Returns:
        The errors, each with the notes that follow it on the same line.
    """
    findings: list[Finding] = []
    lines = output.splitlines()
    for index, text in enumerate(lines):
        match = _DIAGNOSTIC.match(text)
        if match is None:
            continue
        path, line = match["path"].removeprefix("./"), int(match["line"])
        if match["severity"] == "note":
            owners = [f for f in findings if (f.path, f.line) == (path, line)]
            if owners:
                position = findings.index(owners[-1])
                notes = (*owners[-1].notes, match["message"])
                findings[position] = owners[-1]._replace(notes=notes)
            continue
        message = match["message"].rstrip()
        for following in lines[index + 1 : index + 1 + MAX_WRAPPED_LINES]:
            if _CODE.match(message) or following[:1] in {"", " "} or _DIAGNOSTIC.match(following):
                break
            message = f"{message} {following.strip()}"
        coded = _CODE.match(message)
        findings.append(
            Finding(
                path,
                line,
                coded["message"] if coded else message,
                coded["code"] if coded else "",
            )
        )
    return findings


def repair_type_errors(request: DiagnosisRequest) -> TypeRepair:
    """Repair every type error in a run, or none of them.

    Args:
        request: The diagnosis packet.

    Returns:
        The edits, what they do, and how sure they are.

    Raises:
        UnrepairableError: If any error is not one with a mechanical repair.
    """
    findings = parse_findings(request.failing_output)
    if not findings:
        raise UnrepairableError("The output contains no type error this agent can read.")
    total = _TOTAL.search(request.failing_output)
    if total is not None and int(total["count"]) != len(findings):
        raise UnrepairableError(
            f"The type checker counted {total['count']} error(s) and {len(findings)} could be "
            f"read. Repairing some of them would leave the check red."
        )

    files: dict[str, _FileRepair] = {}
    counts: dict[str, int] = defaultdict(int)
    confidence = ANNOTATION_CONFIDENCE
    consequences: list[Finding] = []

    for finding in findings:
        if _UNTYPED_CALL.match(finding.message) or _RETURNS_ANY.match(finding.message):
            consequences.append(finding)
            continue
        if finding.path not in files:
            files[finding.path] = _FileRepair(finding.path, read_editable(request, finding.path))
        file = files[finding.path]
        if not 1 <= finding.line <= len(file.lines):
            raise UnrepairableError(f"{finding.path} has no line {finding.line}.")
        what, sure = _repair(file, finding, request)
        counts[what] += 1
        confidence = min(confidence, sure)

    # Annotating a function settles the errors at its call sites, and a name that
    # resolves again stops being `Any` wherever it was returned. Either error on
    # its own is about something nobody here is changing. This is only a reason
    # to try: the proof runs the type checker again, over everything.
    annotated = {name for file in files.values() for name in file.annotated}
    for finding in consequences:
        call = _UNTYPED_CALL.match(finding.message)
        source = files.get(finding.path)
        if not (call["name"] in annotated if call else source is not None and source.renamed):
            raise _beyond(finding)

    edits = [
        ProposedEdit(path=file.path, content=updated)
        for file in files.values()
        if (updated := file.finish()) != file.source
    ]
    summary = ", ".join(f"{count} {what}" for what, count in counts.items())
    return TypeRepair(edits, summary, confidence)


def _repair(file: _FileRepair, finding: Finding, request: DiagnosisRequest) -> tuple[str, float]:
    """Collect the repair for one finding, and say what it was."""
    message = finding.message

    undefined = _UNDEFINED.match(message)
    if undefined is not None:
        suggested = {
            match["name"] for note in finding.notes if (match := _SUGGESTED_IMPORT.search(note))
        }
        # Several undefined names on one line share their notes.
        if undefined["name"] not in suggested:
            raise _beyond(finding)
        file.imports.add(undefined["name"])
        return "typing name(s) used without being imported", ANNOTATION_CONFIDENCE

    unused = _UNUSED_IGNORE.match(message)
    if unused is not None:
        codes = {code.strip() for code in (unused["codes"] or "").split(",") if code.strip()}
        file.replacements.append(_drop_ignore(file, finding, codes))
        return "`type: ignore` comment(s) that no longer suppress anything", ANNOTATION_CONFIDENCE

    if message == _MISSING_RETURN:
        function = _function_at(file, finding)
        file.replacements.append(_annotate_none(file, finding, function))
        file.annotated.add(function.name)
        return (
            "function(s) that return nothing and are not annotated as such",
            ANNOTATION_CONFIDENCE,
        )

    implicit = _IMPLICIT_OPTIONAL.match(message)
    if implicit is not None:
        file.replacements.append(_make_optional(file, finding, implicit["name"]))
        return "parameter(s) defaulting to `None` without allowing it", ANNOTATION_CONFIDENCE

    misspelt = _MISSPELT.match(message)
    if misspelt is not None:
        old, new = misspelt["old"], misspelt["new"]
        file.replacements += (
            _rename_import(file, finding, old, new)
            if misspelt["module"]
            else _rename_attribute(file, finding, old, new)
        )
        file.renamed = True
        renamed = renamed_in_diff(request.diff_since_last_green, old, new)
        return (
            f"reference(s) to `{old}`, "
            + (f"since renamed to `{new}`" if renamed else f"which looks like `{new}`"),
            RENAME_CONFIDENCE if renamed else SPELLING_CONFIDENCE,
        )

    raise _beyond(finding)


def _beyond(finding: Finding) -> UnrepairableError:
    """Build the refusal for an error with no mechanical repair."""
    return UnrepairableError(
        f"{finding.path}:{finding.line} has a type error with no mechanical repair: "
        f"{finding.message} [{finding.code or 'no code'}]. Silencing it is not a repair."
    )


# --- One error at a time -----------------------------------------------------


def _tokens(source: str) -> list[tokenize.TokenInfo]:
    """Tokenise a file that is already known to parse."""
    try:
        return list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError) as exc:  # pragma: no cover - parsed already
        raise UnrepairableError(f"The file could not be tokenised: {exc}.") from exc


def _drop_ignore(file: _FileRepair, finding: Finding, codes: set[str]) -> Replacement:
    """Remove a suppression, or just the codes in it that suppress nothing."""
    pattern = re.compile(r"#\s*type:\s*ignore(?:\[(?P<codes>[^\]]*)\])?\s*")
    for token in _tokens(file.source):
        if token.type != tokenize.COMMENT or token.start[0] != finding.line:
            continue
        match = pattern.search(token.string)
        if match is None:
            continue
        start = token.start[1] + match.start()
        end = token.start[1] + match.end()
        kept = [
            code.strip()
            for code in (match["codes"] or "").split(",")
            if code.strip() and code.strip() not in codes
        ]
        if codes and kept:
            rest = "  " if token.string[match.end() :] else ""
            return Replacement(finding.line, start, end, f"# type: ignore[{', '.join(kept)}]{rest}")
        text = file.lines[finding.line - 1]
        remainder = token.string[match.end() :]
        if not remainder.strip():
            # Nothing follows, so the space before the comment goes too.
            start = len(text[:start].rstrip())
        elif not remainder.lstrip().startswith("#"):
            return Replacement(finding.line, start, end, "# ")
        return Replacement(finding.line, start, end, "")
    raise _beyond(finding)


def _function_at(file: _FileRepair, finding: Finding) -> FunctionNode:
    """Find the function defined on a line."""
    for node in ast.walk(file.tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.lineno == finding.line:
            return node
    raise _beyond(finding)


def _own_nodes(function: FunctionNode) -> list[ast.AST]:
    """Walk a function's body without entering the functions inside it."""
    found: list[ast.AST] = []
    pending: list[ast.AST] = list(function.body)
    while pending:
        node = pending.pop()
        found.append(node)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            pending.extend(ast.iter_child_nodes(node))
    return found


def _annotate_none(file: _FileRepair, finding: Finding, function: FunctionNode) -> Replacement:
    """Add ``-> None`` to a function that demonstrably returns nothing."""
    body = _own_nodes(function)
    if any(isinstance(node, ast.Return) and node.value is not None for node in body) or any(
        isinstance(node, ast.Yield | ast.YieldFrom) for node in body
    ):
        raise UnrepairableError(
            f"{finding.path}:{finding.line} `{function.name}` returns a value and does not say "
            f"what type. Choosing one is a decision about its interface."
        )
    statements = [
        node
        for node in function.body
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
    ]
    if not statements or all(isinstance(node, ast.Raise) for node in statements):
        raise UnrepairableError(
            f"{finding.path}:{finding.line} `{function.name}` has no body to infer a return "
            f"type from. It may be meant to be overridden."
        )

    depth = 0
    started = False
    for token in _tokens(file.source):
        if token.start[0] < finding.line or token.type not in {tokenize.OP, tokenize.NAME}:
            continue
        started = started or token.string == "def"
        if not started:
            continue
        if token.string in "([{":
            depth += 1
        elif token.string in ")]}":
            depth -= 1
        elif token.string == ":" and depth == 0:
            return Replacement(token.start[0], token.start[1], token.start[1], " -> None")
    raise _beyond(finding)  # pragma: no cover - a parsed function has a colon


def _make_optional(file: _FileRepair, finding: Finding, name: str) -> Replacement:
    """Let a parameter that defaults to ``None`` be ``None``."""
    for function in ast.walk(file.tree):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        arguments = function.args
        positional = [*arguments.posonlyargs, *arguments.args]
        pairs = [
            *zip(reversed(positional), reversed(arguments.defaults), strict=False),
            *zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True),
        ]
        for argument, default in pairs:
            annotation = argument.annotation
            if (
                argument.arg != name
                or default is None
                or annotation is None
                or finding.line not in {function.lineno, argument.lineno, default.lineno}
            ):
                continue
            quoted = any(
                isinstance(node, ast.Constant) and isinstance(node.value, str)
                for node in ast.walk(annotation)
            )
            if quoted or annotation.lineno != annotation.end_lineno:
                raise _beyond(finding)
            start = column(file.lines, annotation.lineno, annotation.col_offset)
            end = column(file.lines, annotation.lineno, annotation.end_col_offset or 0)
            text = file.lines[annotation.lineno - 1][start:end]
            optional = f"Optional[{text}]" if _imports_optional(file.tree) else f"{text} | None"
            return Replacement(annotation.lineno, start, end, optional)
    raise _beyond(finding)


def _imports_optional(tree: ast.Module) -> bool:
    """Whether a file already spells optional types the older way."""
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "typing"
        and any(alias.name == "Optional" and alias.asname is None for alias in node.names)
        for node in tree.body
    )


def _rename_import(file: _FileRepair, finding: Finding, old: str, new: str) -> list[Replacement]:
    """Rename an imported symbol, and every use of it in the same file."""
    spans: list[Replacement] = []
    imported = False
    for node in ast.walk(file.tree):
        if isinstance(node, ast.Name | ast.arg) and new in {
            getattr(node, "id", None),
            getattr(node, "arg", None),
        }:
            raise UnrepairableError(
                f"{file.path} already uses the name `{new}` for something, so finishing the "
                f"rename there would change what it means."
            )
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == old and node.lineno <= finding.line <= (node.end_lineno or 0):
                    start = column(file.lines, alias.lineno, alias.col_offset)
                    spans.append(Replacement(alias.lineno, start, start + len(old), new))
                    imported = alias.asname is None
    if not spans:
        raise _beyond(finding)
    if imported:
        for node in ast.walk(file.tree):
            if isinstance(node, ast.Name) and node.id == old:
                start = column(file.lines, node.lineno, node.col_offset)
                spans.append(Replacement(node.lineno, start, start + len(old), new))
    return spans


def _rename_attribute(file: _FileRepair, finding: Finding, old: str, new: str) -> list[Replacement]:
    """Rename an attribute where the type checker says it does not exist."""
    spans = [
        Replacement(node.end_lineno, end - len(old), end, new)
        for node in ast.walk(file.tree)
        if isinstance(node, ast.Attribute)
        and node.attr == old
        and node.lineno == finding.line
        and node.end_lineno is not None
        and node.end_col_offset is not None
        for end in (column(file.lines, node.end_lineno, node.end_col_offset),)
    ]
    # Two on one line may be on two different objects, and only one is wrong.
    if len(spans) != 1:
        raise _beyond(finding)
    return spans


# --- Imports -----------------------------------------------------------------


def add_typing_import(source: str, name: str) -> str:
    """Import one name from ``typing``, where a sorted import block would have it.

    Args:
        source: A file that parses.
        name: The name to import.

    Returns:
        The updated contents.
    """
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    imports = [node for node in tree.body if isinstance(node, ast.Import | ast.ImportFrom)]

    for node in imports:
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "typing"
            and node.level == 0
            and node.lineno == node.end_lineno
            and lines[node.lineno - 1].strip() == ast.unparse(node)
        ):
            names = {alias.name if not alias.asname else ast.unparse(alias) for alias in node.names}
            ordered = sorted({*names, name}, key=_import_order)
            lines[node.lineno - 1] = f"from typing import {', '.join(ordered)}\n"
            return "".join(lines)

    statement = f"from typing import {name}\n"
    standard = [node for node in imports if _is_standard(node)]
    later = [
        node
        for node in standard
        if isinstance(node, ast.ImportFrom) and (node.module or "") > "typing"
    ]
    if later:
        lines.insert(later[0].lineno - 1, statement)
    elif standard:
        lines.insert(standard[-1].end_lineno or 0, statement)
    else:
        futures = [node for node in imports if _is_future(node)]
        others = [node for node in imports if not _is_future(node)]
        if futures:
            lines.insert(futures[-1].end_lineno or 0, f"\n{statement}")
        elif others:
            lines.insert(others[0].lineno - 1, f"{statement}\n")
        elif ast.get_docstring(tree, clean=False) is not None:
            lines.insert(tree.body[0].end_lineno or 0, f"\n{statement}")
        else:
            first = tree.body[0].lineno - 1 if tree.body else 0
            lines.insert(first, f"{statement}\n")
    return "".join(lines)


def _import_order(name: str) -> tuple[int, str]:
    """Sort constants, then classes, then the rest, as isort and ruff do."""
    if name.isupper() and len(name) > 1:
        return 0, name
    return (1 if name[:1].isupper() else 2), name


def _is_future(node: ast.Import | ast.ImportFrom) -> bool:
    """Whether an import is ``from __future__``."""
    return isinstance(node, ast.ImportFrom) and node.module == "__future__"


def _is_standard(node: ast.Import | ast.ImportFrom) -> bool:
    """Whether an import is from the standard library, ``__future__`` aside."""
    if isinstance(node, ast.Import):
        modules = [alias.name for alias in node.names]
    elif node.level:
        return False
    else:
        modules = [node.module or ""]
    return not _is_future(node) and all(
        module.partition(".")[0] in sys.stdlib_module_names for module in modules
    )
