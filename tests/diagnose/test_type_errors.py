"""Tests for the type errors Mender repairs, and the ones it will not.

The output strings are copied from mypy 2.3, including the wrapped layout that
``--pretty`` produces. Where it matters, the repaired file is checked with the
real type checker rather than by reading it.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from mender.classify import FailureClass, classify
from mender.diagnose.agent import Diagnosis, DiagnosisRequest
from mender.diagnose.heuristic import HeuristicAgent
from mender.diagnose.type_errors import add_typing_import, parse_findings
from mender.patch.workspace import apply_patch


@pytest.fixture(autouse=True, scope="module")
def _shared_cache(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Analyse the standard library once, not once per test."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MYPY_CACHE_DIR", str(tmp_path_factory.mktemp("mypy")))
        yield


def check(root: Path, *flags: str) -> str:
    """Run the real type checker and return what it printed."""
    completed = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", *flags, "app"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.stdout


def repository(root: Path, **files: str) -> Path:
    """Write a small package."""
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    for name, content in files.items():
        (root / "app" / f"{name}.py").write_text(content, encoding="utf-8")
    return root


def diagnose(root: Path, output: str, *, diff: str = "") -> Diagnosis:
    """Ask the deterministic agent about some type checker output."""
    return HeuristicAgent().diagnose(
        DiagnosisRequest(
            classification=classify(output),
            failing_output=output,
            workspace=root,
            test_command="pytest",
            diff_since_last_green=diff,
            allow_paths=["app/**"],
        )
    )


REPAIRABLE = {
    "a typing name nobody imported": (
        "def total(values: Any) -> int:\n    return len(values)\n",
        "from typing import Any\n\ndef total(values: Any) -> int:\n    return len(values)\n",
    ),
    "a function that returns nothing": (
        "def log(text: str):\n    print(text)\n",
        "def log(text: str) -> None:\n    print(text)\n",
    ),
    "a signature spread over several lines": (
        "async def log(\n    text: str = ':',\n    *,\n    n: dict[str, int],\n):\n    print(n)\n",
        "async def log(\n    text: str = ':',\n    *,\n    n: dict[str, int],\n"
        ") -> None:\n    print(n)\n",
    ),
    "an implicit optional": (
        "def name(first: str, last: str = None) -> str:\n    return first + (last or '')\n",
        "def name(first: str, last: str | None = None) -> str:\n    return first + (last or '')\n",
    ),
    "an implicit optional in a file that spells it the older way": (
        "from typing import Optional\n\n\n"
        "def name(*, a: Optional[int], last: str = None) -> str:\n    return last or str(a)\n",
        "from typing import Optional\n\n\n"
        "def name(*, a: Optional[int], last: Optional[str] = None) -> str:\n"
        "    return last or str(a)\n",
    ),
    "a suppression that suppresses nothing": (
        "COUNT = 1  # type: ignore\n",
        "COUNT = 1\n",
    ),
    "a suppression followed by another comment": (
        "COUNT = 1  # type: ignore[assignment]  # the default\n",
        "COUNT = 1  # the default\n",
    ),
    "one stale code among several": (
        "COUNT: int = 'a'  # type: ignore[assignment, arg-type]\n",
        "COUNT: int = 'a'  # type: ignore[assignment]\n",
    ),
    "text that is wider in bytes than in characters": (
        "def é(ü: str = 'ñ', last: str = None) -> str:\n    return ü + (last or '')\n",
        "def é(ü: str = 'ñ', last: str | None = None) -> str:\n    return ü + (last or '')\n",
    ),
}


@pytest.mark.parametrize(("broken", "repaired"), REPAIRABLE.values(), ids=REPAIRABLE.keys())
def test_what_the_type_checker_spells_out_is_repaired(
    tmp_path: Path, broken: str, repaired: str
) -> None:
    root = repository(tmp_path, code=broken)
    output = check(root)
    assert classify(output).failure_class is FailureClass.TYPE_ERROR

    diagnosis = diagnose(root, output)

    assert diagnosis.confidence >= 0.8
    assert [edit.content for edit in diagnosis.edits] == [repaired]
    apply_patch(root, diagnosis.to_patch(root))
    assert "Success" in check(root)


MIXED = """\
from app.models import Order


def describe(order: Order, note: str = None) -> Optional[str]:
    raw: Any = order.total
    return note or str(raw)


class Printer:
    def emit(self, order: Order):
        print(describe(order))


def main() -> None:
    Printer().emit(Order())
"""


@pytest.mark.parametrize("flags", [(), ("--pretty",), ("--show-column-numbers",)])
def test_several_errors_are_repaired_together_however_they_are_printed(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    root = repository(
        tmp_path,
        models="class Order:\n    def __init__(self) -> None:\n        self.total = 0\n",
        billing=MIXED,
    )

    diagnosis = diagnose(root, check(root, *flags))

    assert diagnosis.has_fix, diagnosis.root_cause
    apply_patch(root, diagnosis.to_patch(root))
    assert "Success" in check(root)


def test_one_error_beyond_repair_means_nothing_is_changed(tmp_path: Path) -> None:
    """A check that still reports one error is still red."""
    root = repository(
        tmp_path, code="def log(text: str):\n    print(text)\n\n\nCOUNT: int = 'many'\n"
    )

    diagnosis = diagnose(root, check(root))

    assert not diagnosis.has_fix
    assert "app/code.py:5" in diagnosis.root_cause
    assert "Silencing it is not a repair" in diagnosis.root_cause


@pytest.mark.parametrize(
    "code",
    [
        "def total(n: int):\n    return n + 1\n",
        "def numbers(n: int):\n    yield n\n",
        "class Base:\n    def run(self, n: int):\n        raise NotImplementedError\n",
        'class Base:\n    def run(self, n: int):\n        """Override this."""\n',
        "class Base:\n    def run(self, n: int):\n        ...\n",
        "def total(n, m):\n    print(n, m)\n",
    ],
    ids=["returns", "yields", "raises", "docstring", "ellipsis", "untyped-arguments"],
)
def test_a_return_type_is_never_guessed(tmp_path: Path, code: str) -> None:
    root = repository(tmp_path, code=code)

    assert not diagnose(root, check(root)).has_fix


def test_a_nested_function_that_returns_does_not_hide_one_that_does_not(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        code=(
            "def outer(n: int):\n    def inner() -> int:\n        return n\n\n    print(inner())\n"
        ),
    )

    diagnosis = diagnose(root, check(root))

    assert diagnosis.edits[0].content.startswith("def outer(n: int) -> None:\n")


# --- Names that look alike ---------------------------------------------------

RENAME_DIFF = """\
--- a/app/models.py
+++ b/app/models.py
@@ -1,3 +1,3 @@
-def format_price(cents: int) -> str:
+def format_prices(cents: int) -> str:
     return str(cents)
"""


def renamed(root: Path) -> Path:
    """A package with a renamed function and a stale import of it."""
    return repository(
        root,
        models="def format_prices(cents: int) -> str:\n    return str(cents)\n",
        billing=(
            "from app.models import format_price\n\n\n"
            "def bill(cents: int) -> str:\n    return format_price(cents)\n"
        ),
    )


def test_a_rename_the_history_confirms_is_finished(tmp_path: Path) -> None:
    root = renamed(tmp_path)

    diagnosis = diagnose(root, check(root), diff=RENAME_DIFF)

    assert diagnosis.confidence >= 0.8
    assert diagnosis.edits[0].content.count("format_prices") == 2
    apply_patch(root, diagnosis.to_patch(root))
    assert "Success" in check(root)


@pytest.mark.parametrize(
    "diff",
    [
        "",
        "-def format_price(cents: int) -> str:\n",
        "+def format_prices(cents: int) -> str:\n",
        "+def format_price(cents: int) -> str:\n-def format_prices(cents: int) -> str:\n",
        "-# format_price\n+# format_prices\n",
    ],
    ids=["none", "removed-only", "added-only", "backwards", "only-mentioned"],
)
def test_a_resemblance_alone_is_not_enough_to_act_on(tmp_path: Path, diff: str) -> None:
    root = renamed(tmp_path)

    diagnosis = diagnose(root, check(root), diff=diff)

    assert diagnosis.confidence < 0.8


def test_a_similar_attribute_is_only_a_suggestion(tmp_path: Path) -> None:
    """The code would type-check either way, and charge people the wrong amount."""
    root = repository(
        tmp_path,
        code=(
            "class Order:\n    def __init__(self) -> None:\n        self.taxes = 1\n\n\n"
            "def due(order: Order) -> int:\n    return order.taxed\n"
        ),
    )
    output = check(root)
    assert 'maybe "taxes"' in output

    diagnosis = diagnose(root, output)

    assert diagnosis.edits[0].content.endswith("return order.taxes\n")
    assert diagnosis.confidence < 0.8


def test_a_rename_never_collides_with_a_name_already_in_use(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        models="def format_prices(cents: int) -> str:\n    return str(cents)\n",
        billing=(
            "from app.models import format_price\n\n"
            "format_prices = 3\nTEXT = format_price(format_prices)\n"
        ),
    )

    diagnosis = diagnose(root, check(root), diff=RENAME_DIFF)

    assert not diagnosis.has_fix
    assert "already uses the name" in diagnosis.root_cause


def test_an_any_that_nothing_here_explains_is_not_waved_through(tmp_path: Path) -> None:
    root = repository(
        tmp_path,
        code=(
            "import json\n\n\ndef load(text: str) -> str:\n    return json.loads(text)\n\n\n"
            "def log(text: str):\n    print(text)\n"
        ),
    )

    assert not diagnose(root, check(root)).has_fix


# --- Hostile and incomplete output -------------------------------------------


def test_a_truncated_report_is_not_half_repaired(tmp_path: Path) -> None:
    root = repository(tmp_path, code="def log(text: str):\n    print(text)\n")
    output = check(root).replace("Found 1 error", "Found 7 errors")

    diagnosis = diagnose(root, output)

    assert not diagnosis.has_fix
    assert "counted 7" in diagnosis.root_cause


@pytest.mark.parametrize("path", ["../outside.py", "deploy/code.py", "/etc/code.py"])
def test_output_cannot_direct_an_edit_outside_the_allowed_paths(tmp_path: Path, path: str) -> None:
    (tmp_path / "repo").mkdir()
    root = repository(tmp_path / "repo")
    (tmp_path / "outside.py").write_text("COUNT = 1  # type: ignore\n", encoding="utf-8")

    diagnosis = diagnose(root, f'{path}:1: error: Unused "type: ignore" comment  [unused-ignore]\n')

    assert not diagnosis.has_fix


def test_a_finding_past_the_end_of_the_file_is_refused(tmp_path: Path) -> None:
    root = repository(tmp_path, code="COUNT = 1\n")

    diagnosis = diagnose(
        root, 'app/code.py:99: error: Unused "type: ignore" comment  [unused-ignore]\n'
    )

    assert not diagnosis.has_fix


def test_notes_are_attached_to_the_error_on_their_line() -> None:
    findings = parse_findings(
        'a.py:1: error: Name "Any" is not defined  [name-defined]\n'
        'a.py:2: note: (Suggestion: "from typing import Any")\n'
        "a.py:1: note: about line one\n"
    )

    assert [finding.notes for finding in findings] == [("about line one",)]


# --- Where an import goes ----------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("x = 1\n", "from typing import Any\n\nx = 1\n"),
        ('"""Doc."""\n\nx = 1\n', '"""Doc."""\n\nfrom typing import Any\n\nx = 1\n'),
        (
            "from __future__ import annotations\n\nx = 1\n",
            "from __future__ import annotations\n\nfrom typing import Any\n\nx = 1\n",
        ),
        ("import os\nimport re\n", "import os\nimport re\nfrom typing import Any\n"),
        (
            "import os\nfrom uuid import UUID\n",
            "import os\nfrom typing import Any\nfrom uuid import UUID\n",
        ),
        (
            "from typing import TYPE_CHECKING, cast\n",
            "from typing import TYPE_CHECKING, Any, cast\n",
        ),
        ("import yaml\n", "from typing import Any\n\nimport yaml\n"),
    ],
)
def test_an_import_lands_where_a_sorter_would_put_it(before: str, after: str) -> None:
    updated = add_typing_import(before, "Any")

    assert updated == after
    sorted_by_ruff = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--select", "I", "-"],
        input=updated,
        capture_output=True,
        text=True,
        check=False,
    )
    assert sorted_by_ruff.returncode == 0, sorted_by_ruff.stdout
