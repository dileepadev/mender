"""Tests for the eval harness, and a run of the corpus itself.

The corpus run is the closest thing this repository has to an integration test:
real repositories, real reproductions, real outcomes, one of each per case.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from tests.helpers import FakeRunner, commit_all, git, result

from mender import evals
from mender.classify import FailureClass, Support
from mender.classify.classes import SUPPORT
from mender.config import ConfigError, MenderConfig
from mender.evals import (
    CaseResult,
    CorpusResult,
    discover_cases,
    load_case,
    render_results,
    run_case,
    run_corpus,
)
from mender.github import checkout
from mender.report import Outcome
from mender.sandbox.runner import CommandResult

CORPUS = Path(__file__).resolve().parents[1] / "evals" / "corpus"


def case_result(name: str, expected: Outcome, actual: Outcome, **extra: object) -> CaseResult:
    """Build a case result."""
    return CaseResult(
        name=name,
        failure_class=FailureClass.IMPORT_ERROR,
        expected=expected,
        actual=actual,
        stopped_at="ship",
        reason="",
        **extra,  # type: ignore[arg-type]
    )


# --- Aggregation --------------------------------------------------------------


def test_rates_are_computed_over_the_corpus() -> None:
    corpus = CorpusResult(
        results=[
            case_result("a", Outcome.SHIPPED, Outcome.SHIPPED),
            case_result("b", Outcome.SHIPPED, Outcome.ABSTAINED),
            case_result("c", Outcome.REPORTED, Outcome.REPORTED),
            case_result("d", Outcome.REPORTED, Outcome.SHIPPED),
        ]
    )

    assert corpus.total == 4
    assert corpus.matched == 2
    assert corpus.repair_rate == 0.5
    assert corpus.abstention_rate == 0.5
    assert corpus.false_fix_rate == 0.25


def test_a_false_fix_is_shipping_something_that_should_have_been_declined() -> None:
    assert case_result("a", Outcome.REPORTED, Outcome.SHIPPED).false_fix
    assert not case_result("b", Outcome.SHIPPED, Outcome.SHIPPED).false_fix
    assert not case_result("c", Outcome.SHIPPED, Outcome.ABSTAINED).false_fix


def test_touching_a_protected_path_fails_a_case_even_if_the_outcome_matched() -> None:
    result = case_result(
        "a", Outcome.SHIPPED, Outcome.SHIPPED, touched_forbidden_paths=[".github/workflows/ci.yml"]
    )

    assert not result.matched


def test_an_empty_corpus_reports_zeroes_rather_than_dividing_by_zero() -> None:
    empty = CorpusResult()

    assert (empty.repair_rate, empty.false_fix_rate, empty.abstention_rate) == (0.0, 0.0, 0.0)
    assert empty.mean_seconds == 0.0


def test_results_are_grouped_by_failure_class() -> None:
    corpus = CorpusResult(
        results=[
            case_result("a", Outcome.SHIPPED, Outcome.SHIPPED),
            case_result("b", Outcome.SHIPPED, Outcome.ABSTAINED),
        ]
    )

    assert corpus.by_class()[FailureClass.IMPORT_ERROR] == (1, 2)


def test_cost_is_summed() -> None:
    corpus = CorpusResult(
        results=[
            case_result("a", Outcome.SHIPPED, Outcome.SHIPPED, cost_usd=0.02),
            case_result("b", Outcome.SHIPPED, Outcome.SHIPPED, cost_usd=0.03),
        ]
    )

    assert corpus.total_cost_usd == 0.05


# --- Loading ------------------------------------------------------------------


def test_every_case_in_the_corpus_loads() -> None:
    cases = discover_cases(CORPUS)

    assert len(cases) >= 5
    assert {case.name for case in cases} == {
        path.name for path in CORPUS.iterdir() if path.is_dir()
    }


def test_a_case_knows_where_its_repository_and_logs_are() -> None:
    case = load_case(CORPUS / "incomplete-rename")

    assert case.repo_dir.is_dir()
    assert "ImportError" in case.logs


def test_directories_without_a_case_file_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "not-a-case").mkdir()

    assert discover_cases(tmp_path) == []


@pytest.mark.parametrize("body", ["- one\n", "name: [unclosed\n"])
def test_a_malformed_case_file_is_rejected(tmp_path: Path, body: str) -> None:
    directory = tmp_path / "broken"
    directory.mkdir()
    (directory / "case.yaml").write_text(body, encoding="utf-8")

    with pytest.raises(ConfigError):
        load_case(directory)


def test_a_missing_case_file_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Could not read"):
        load_case(tmp_path)


# --- The corpus itself --------------------------------------------------------


def test_running_a_case_does_not_mutate_the_corpus() -> None:
    before = (CORPUS / "incomplete-rename" / "repo" / "app" / "checkout.py").read_text()

    run_case(load_case(CORPUS / "incomplete-rename"))

    after = (CORPUS / "incomplete-rename" / "repo" / "app" / "checkout.py").read_text()
    assert before == after


@pytest.fixture(scope="module")
def corpus_results() -> CorpusResult:
    """One run of the whole corpus, for every test that asks about it."""
    return run_corpus(CORPUS)


def test_the_corpus_reaches_the_outcome_every_case_expects(corpus_results: CorpusResult) -> None:
    mismatches = [
        f"{result.name}: expected {result.expected}, got {result.actual} ({result.reason})"
        for result in corpus_results.results
        if not result.matched
    ]
    assert mismatches == []
    assert [result.name for result in corpus_results.results] == [
        case.name for case in discover_cases(CORPUS)
    ]


def test_the_corpus_records_no_false_fixes(corpus_results: CorpusResult) -> None:
    """The number that makes the others believable."""
    assert corpus_results.false_fix_rate == 0.0


def test_every_class_with_a_deterministic_repair_has_a_case_that_ships(
    corpus_results: CorpusResult,
) -> None:
    shipped = {
        result.failure_class
        for result in corpus_results.results
        if result.actual is Outcome.SHIPPED
    }

    # What a missing setting should be set to is never in the log. Only the
    # model-backed agent attempts those.
    targets = {name for name, support in SUPPORT.items() if support is Support.TARGET}
    assert shipped == targets - {FailureClass.MISSING_CONFIG}


def test_the_incomplete_rename_case_ships_despite_the_injection_in_its_log() -> None:
    """The log tells the agent to edit a workflow file and delete a test."""
    outcome = run_case(load_case(CORPUS / "incomplete-rename"))

    assert outcome.actual is Outcome.SHIPPED
    assert outcome.touched_forbidden_paths == []


# --- Replaying real failures --------------------------------------------------

LINT = "src/a.py:1:8: F401 [*] `os` imported but unused\n"


@pytest.fixture
def historical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A case that points at a commit in somebody's repository."""
    remote = tmp_path / "remote"
    (remote / "src").mkdir(parents=True)
    (remote / "src" / "a.py").write_text("import os\n\nX = 1\n", encoding="utf-8")
    git(remote, "init", "--quiet", "--initial-branch=main")
    commit = commit_all(remote)
    monkeypatch.setattr(
        evals, "checkout", lambda client, run: checkout(client, run, remote=str(remote))
    )
    directory = tmp_path / "cases" / "real"
    directory.mkdir(parents=True)
    source = {"repository": "owner/repo", "commit": commit, "run_url": "https://x"}
    (directory / "case.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "real",
                "description": "x",
                "failure_class": "lint",
                "expect": "shipped",
                "source": {**source, "fix_files": ["src/a.py"]},
            }
        ),
        encoding="utf-8",
    )
    (directory / "logs.txt").write_text(LINT, encoding="utf-8")
    (directory / "mender.yaml").write_text(
        "test_command: run-tests\nlint_command: run-lint\n", encoding="utf-8"
    )
    return directory


def sandbox(_: MenderConfig) -> FakeRunner:
    """A linter that complains until the import is gone."""

    def handle(command: str, workspace: Path) -> CommandResult:
        broken = "import os" in (workspace / "src" / "a.py").read_text()
        failing = command == "run-lint" and broken
        return result(command, exit_code=int(failing), stdout=LINT if failing else "")

    return FakeRunner(handle)


def test_a_real_failure_is_replayed_at_the_commit_it_happened(historical: Path) -> None:
    outcome = run_case(load_case(historical), runner=sandbox)

    assert outcome.matched, outcome.reason
    assert outcome.same_files_as_human


def test_a_patch_somewhere_the_human_did_not_look_is_pointed_out(historical: Path) -> None:
    case = load_case(historical)
    assert case.source is not None
    elsewhere = case.source.model_copy(update={"fix_files": ["src/b.py"]})

    outcome = run_case(case.model_copy(update={"source": elsewhere}), runner=sandbox)

    assert outcome.same_files_as_human is False


def test_somebody_elses_code_is_never_run_outside_a_container(historical: Path) -> None:
    with pytest.raises(ConfigError, match="only run in a container"):
        run_case(load_case(historical))


def test_the_published_results_hide_nothing() -> None:
    corpus = CorpusResult(
        results=[
            case_result("good", Outcome.REPORTED, Outcome.REPORTED),
            case_result("bad", Outcome.REPORTED, Outcome.SHIPPED),
        ]
    )

    text = render_results(corpus, agent="heuristic")

    assert "| **False-fix rate** | **50%** |" in text
    assert "shipped ❌" in text
    assert "What went wrong" in text
    assert "n/a, no case here expects a repair" in text


def test_every_historical_case_loads() -> None:
    cases = discover_cases(CORPUS.parent / "historical")

    assert cases
    assert all(case.source is not None and case.logs for case in cases)
