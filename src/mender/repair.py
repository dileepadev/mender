"""The loop, wired end to end.

Watch, classify, reproduce, diagnose, fix, prove, ship — with an exit at every
stage. Most of this module is those exits. Mender is designed to stop more often
than it ships, so the paths that decline to act are the ones worth reading.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from mender.classify import Classification, FailureClass, Support, classify
from mender.config import MenderConfig
from mender.diagnose.agent import (
    AgentError,
    Diagnosis,
    DiagnosisAgent,
    ProposedEdit,
    RegressionTest,
)
from mender.diagnose.context import build_request, tail
from mender.models import FailedRun, Patch, PathError
from mender.patch.workspace import WorkspaceError
from mender.policy.engine import PolicyDecision, PolicyEngine
from mender.redaction import redact
from mender.report import Outcome, RepairReport, Stage
from mender.sandbox.docker import SandboxError
from mender.sandbox.environment import Environment
from mender.sandbox.reproduce import Reproduction, reproduce
from mender.sandbox.rewrite import capture_rewrites
from mender.sandbox.runner import CommandResult, Runner
from mender.ship.evidence import render
from mender.ship.publish import Publisher, ShipError
from mender.tracing import NullTracer, Tracer
from mender.verify.prover import Proof, Prover

MAX_TRACED_CHARS = 20_000

_COMMAND_BY_CLASS: dict[FailureClass, str] = {
    FailureClass.LINT: "lint_command",
    FailureClass.FORMAT: "format_command",
    FailureClass.TYPE_ERROR: "type_check_command",
}


def command_for(classification: Classification, config: MenderConfig) -> str:
    """Choose the command that reproduces a given failure class.

    A lint failure does not reproduce by running the tests. The class decides
    which of the repository's configured commands is the one that was red.

    Args:
        classification: What the classifier concluded.
        config: The repository's validated configuration.

    Returns:
        The command to run, falling back to the test command when the class has
        no dedicated one or the repository did not configure it.
    """
    if classification.failure_class is FailureClass.DEPENDENCY_DRIFT:
        # Dependencies that will not resolve fail while installing, not while
        # testing.
        return config.sandbox.setup_command or config.test_command
    attribute = _COMMAND_BY_CLASS.get(classification.failure_class)
    if attribute is None:
        return config.test_command
    command: str | None = getattr(config, attribute)
    if command is None and classification.failure_class is FailureClass.FORMAT:
        command = config.lint_command
    return command or config.test_command


class Repairer:
    """Runs one failed CI run through the whole loop."""

    def __init__(
        self,
        config: MenderConfig,
        *,
        runner: Runner,
        agent: DiagnosisAgent,
        publisher: Publisher,
        halted: Callable[[], str | None] | None = None,
        tracer: Tracer | None = None,
    ) -> None:
        """Assemble the loop from its replaceable parts.

        Args:
            config: The repository's validated configuration.
            runner: The sandbox backend everything executes in.
            agent: The diagnosis agent.
            publisher: Where the evidence package goes.
            halted: Asked before starting and again before publishing. Returns
                the reason Mender is switched off, or ``None`` when it is not.
            tracer: Records each stage. Defaults to recording nothing.
        """
        self.config = config
        self.runner = runner
        self.agent = agent
        self.publisher = publisher
        self.halted = halted
        self.tracer: Tracer = tracer or NullTracer()
        self.policy = PolicyEngine(config.policy)
        self.environment = Environment(runner, config)
        self.prover = Prover(runner, config, environment=self.environment)

    def repair(
        self, run: FailedRun, workspace: Path, *, source: Path | None = None
    ) -> RepairReport:
        """Take one failed run as far through the loop as it honestly goes.

        Args:
            run: The ingested failed run, including its logs.
            workspace: A checkout of the repository at the failing commit. The
                sandbox can write to it.
            source: The same checkout, never shown to a sandbox. Git runs here:
                a repository's own test suite must not get to leave a hook
                behind for the host to execute. Defaults to the workspace.

        Returns:
            The report, whether it ends in a pull request or an abstention.
        """
        run = run.model_copy(update={"logs": redact(run.logs)})
        with self.tracer.span(
            "repair-failed-run",
            kind="agent",
            input={"job": run.job, "logs": tail(run.logs, MAX_TRACED_CHARS)},
            metadata={
                "repository": run.repository,
                "commit": run.commit,
                "branch": run.branch or "",
                "run_url": run.run_url or "",
                "agent": getattr(self.agent, "name", "unknown"),
                "sandbox": getattr(self.runner, "name", "unknown"),
            },
        ) as span:
            started = time.monotonic()
            try:
                report = self._repair(run, workspace, source or workspace)
            except SandboxError as exc:
                report = self._report(
                    run, Outcome.ERROR, Stage.REPRODUCE, str(exc), started, [f"error: {exc}"]
                )
            except AgentError as exc:
                report = self._report(
                    run, Outcome.ERROR, Stage.DIAGNOSE, str(exc), started, [f"error: {exc}"]
                )
            except WorkspaceError as exc:
                # Something the repository ran has moved the ground from under
                # the patch. Nothing measured after that can be believed.
                report = self._report(
                    run, Outcome.ERROR, Stage.PROVE, str(exc), started, [f"error: {exc}"]
                )
            span.update(
                output=report.headline,
                metadata={
                    "outcome": str(report.outcome),
                    "stopped_at": str(report.stopped_at),
                    "failure_class": (
                        str(report.classification.failure_class) if report.classification else ""
                    ),
                    "cost_usd": report.cost_usd,
                    "url": report.url or "",
                },
            )
            return report

    def _repair(self, run: FailedRun, workspace: Path, source: Path) -> RepairReport:
        """Run the stages in order, leaving at the first one that says to."""
        started = time.monotonic()
        trace: list[str] = []

        halt = self._halt_reason()
        if halt is not None:
            trace.append(f"halted: {halt}")
            return self._report(run, Outcome.HALTED, Stage.WATCH, halt, started, trace)

        with self.tracer.span(
            "classify-failure", input=tail(run.logs, MAX_TRACED_CHARS)
        ) as classify_span:
            classification = classify(run.logs)
            classify_span.update(output=classification.model_dump(mode="json"))
        trace.append(
            f"classify: {classification.failure_class} "
            f"({classification.confidence}, rule {classification.rule or 'none'})"
        )

        stop = self._stop_at_classify(run, classification, trace, started)
        if stop is not None:
            return self._finish(stop, source)

        command = command_for(classification, self.config)
        installing = command == self.config.sandbox.setup_command
        if not installing:
            setup = self._prepare(workspace)
            if setup is not None:
                trace.append(f"setup: `{setup.command}` exited {setup.exit_code}")
                if not setup.ok:
                    return self._finish(
                        self._report(
                            run,
                            Outcome.REPORTED,
                            Stage.REPRODUCE,
                            f"The sandbox could not be prepared: `{setup.command}` exited "
                            f"{setup.exit_code}. A failure that cannot be reproduced is "
                            f"never repaired.",
                            started,
                            trace,
                            command=setup.command,
                            classification=classification,
                        ),
                        source,
                    )

        with self.tracer.span("reproduce-failure", kind="tool", input=command) as reproduce_span:
            reproduction = reproduce(
                self.environment.setup_runner if installing else self.runner,
                self.config,
                workspace,
                command=command,
                expected=classification,
            )
            reproduce_span.update(
                output=tail(reproduction.first_run.output, MAX_TRACED_CHARS),
                metadata={
                    "reproduced": reproduction.reproduced,
                    "flaky": reproduction.flaky,
                    "attempts": reproduction.attempts,
                    "failures": reproduction.failures,
                    "summary": reproduction.summary,
                },
            )
        trace.append(f"reproduce: {reproduction.summary}")

        if not reproduction.reproduced:
            return self._finish(
                self._report(
                    run,
                    Outcome.REPORTED,
                    Stage.REPRODUCE,
                    reproduction.summary
                    + (" Mender does not edit flaky tests." if reproduction.flaky else ""),
                    started,
                    trace,
                    command=command,
                    classification=classification,
                    reproduction=reproduction,
                ),
                source,
            )

        baseline_suite = self._baseline_suite(workspace, command, reproduction)
        return self._finish(
            self._attempt_repair(
                run=run,
                workspace=workspace,
                source=source,
                classification=classification,
                reproduction=reproduction,
                command=command,
                baseline_suite=baseline_suite,
                started=started,
                trace=trace,
            ),
            source,
        )

    # --- Stage exits ---------------------------------------------------------

    def _stop_at_classify(
        self,
        run: FailedRun,
        classification: Classification,
        trace: list[str],
        started: float,
    ) -> RepairReport | None:
        """Stop before reproduction when the class is not one Mender repairs."""
        support = classification.support
        if support is Support.UNSUPPORTED:
            reason = (
                "The failure signature is not one Mender recognises. Reporting what "
                "was seen rather than guessing."
            )
        elif support is Support.REPORT_ONLY:
            reason = (
                f"Failures of class {classification.failure_class} are detected and "
                f"reported, never repaired. Matched: {classification.evidence}"
            )
        elif support is Support.LATER:
            reason = (
                f"Failures of class {classification.failure_class} are recognised but out of "
                f"scope for now — confident wrongness on subtle bugs is the fastest "
                f"way to lose trust."
            )
        elif classification.confidence < self.config.diagnose.confidence_threshold:
            reason = (
                f"Classification confidence {classification.confidence} is below the "
                f"configured threshold "
                f"{self.config.diagnose.confidence_threshold}."
            )
        else:
            return None

        return self._report(
            run,
            Outcome.REPORTED,
            Stage.CLASSIFY,
            reason,
            started,
            trace,
            classification=classification,
        )

    def _attempt_repair(
        self,
        *,
        run: FailedRun,
        workspace: Path,
        source: Path,
        classification: Classification,
        reproduction: Reproduction,
        command: str,
        baseline_suite: CommandResult,
        started: float,
        trace: list[str],
    ) -> RepairReport:
        """Diagnose, patch, check, and prove — retrying within the configured budget."""
        request = build_request(
            classification=classification,
            failing_output=reproduction.first_run.output,
            workspace=workspace,
            config=self.config,
            commit=run.commit,
            last_green_commit=run.last_green_commit,
            source=source,
            formatted=self._formatter_output(workspace, classification),
        )
        other_checks = self._other_checks(workspace, command)

        limits = self.config.diagnose
        spent = 0.0
        last: RepairReport | None = None
        previous: tuple[list[ProposedEdit], RegressionTest | None] | None = None

        for attempt in range(1, limits.max_attempts + 1):
            with self.tracer.span(
                "diagnose-failure",
                kind="agent",
                input=request.failing_output,
                metadata={"attempt": attempt, "previous_attempts": request.previous_attempts},
            ) as diagnose_span:
                diagnosis = self.agent.diagnose(request)
                diagnose_span.update(output=diagnosis.model_dump(mode="json"))
            spent += diagnosis.cost_usd
            diagnosis.cost_usd = round(spent, 6)
            trace.append(
                f"diagnose (attempt {attempt}): confidence {diagnosis.confidence}, "
                f"{len(diagnosis.edits)} edit(s), ${spent:.4f} spent"
            )

            proposal = (diagnosis.edits, diagnosis.regression_test)
            if last is not None and proposal == previous:
                # Running the same patch through the same checks could only end
                # differently if one of them were flaky, and that is not proof.
                trace.append("stop: the agent proposed the same patch again")
                last.diagnosis = diagnosis
                last.trace = list(trace)
                return last
            previous = proposal

            last = self._evaluate(
                run=run,
                workspace=workspace,
                classification=classification,
                reproduction=reproduction,
                diagnosis=diagnosis,
                command=command,
                baseline_suite=baseline_suite,
                other_checks=other_checks,
                started=started,
                trace=trace,
            )
            if last.outcome is Outcome.SHIPPED:
                return last
            if not self._retryable(last):
                return last
            if spent >= limits.max_cost_usd:
                last.reason += (
                    f" Stopped retrying: ${spent:.4f} spent against a "
                    f"${limits.max_cost_usd:.2f} budget."
                )
                return last
            request.previous_attempts.append(last.reason)

        if last is None:  # pragma: no cover - max_attempts is validated as >= 1
            raise RuntimeError("The diagnosis loop ran zero attempts.")
        return last

    def _evaluate(
        self,
        *,
        run: FailedRun,
        workspace: Path,
        classification: Classification,
        reproduction: Reproduction,
        diagnosis: Diagnosis,
        command: str,
        baseline_suite: CommandResult,
        other_checks: dict[str, CommandResult],
        started: float,
        trace: list[str],
    ) -> RepairReport:
        """Take one diagnosis through policy and proof."""

        def report(
            outcome: Outcome,
            stage: Stage,
            reason: str,
            *,
            patch: Patch | None = None,
            decision: PolicyDecision | None = None,
            proof: Proof | None = None,
        ) -> RepairReport:
            return self._report(
                run,
                outcome,
                stage,
                reason,
                started,
                trace,
                command=command,
                classification=classification,
                reproduction=reproduction,
                diagnosis=diagnosis,
                patch=patch,
                decision=decision,
                proof=proof,
            )

        if not diagnosis.has_fix:
            return report(
                Outcome.ABSTAINED,
                Stage.DIAGNOSE,
                f"The agent proposed no change. {diagnosis.root_cause}",
            )
        if diagnosis.confidence < self.config.diagnose.confidence_threshold:
            return report(
                Outcome.ABSTAINED,
                Stage.DIAGNOSE,
                f"Diagnosis confidence {diagnosis.confidence} is below the "
                f"configured threshold {self.config.diagnose.confidence_threshold}.",
            )

        try:
            patch = diagnosis.to_patch(workspace)
        except (PathError, WorkspaceError, OSError, UnicodeDecodeError) as exc:
            return report(
                Outcome.REJECTED,
                Stage.FIX,
                f"The proposed patch could not be built: {exc}",
            )

        with self.tracer.span(
            "check-policy",
            kind="guardrail",
            input=tail(patch.unified_diff(), MAX_TRACED_CHARS),
            metadata=dict(self.policy.describe_limits()),
        ) as policy_span:
            decision = self.policy.evaluate(patch)
            policy_span.update(
                output={
                    "approved": decision.approved,
                    "violations": [str(violation) for violation in decision.violations],
                }
            )
        trace.append(f"policy: {decision.reason}")
        if not decision.approved:
            return report(
                Outcome.REJECTED,
                Stage.FIX,
                decision.reason,
                patch=patch,
                decision=decision,
            )

        with self.tracer.span("prove-fix", kind="evaluator", input=command) as prove_span:
            proof = self.prover.prove(
                workspace,
                patch,
                failing_command=command,
                baseline_suite=baseline_suite,
                regression=diagnosis.regression_test,
                other_checks=other_checks,
            )
            prove_span.update(
                output={
                    "proven": proof.proven,
                    "checks": [check.model_dump() for check in proof.checks],
                }
            )
        trace.append(f"prove: {proof.reason}")
        if not proof.proven:
            return report(
                Outcome.ABSTAINED,
                Stage.PROVE,
                proof.reason,
                patch=patch,
                decision=decision,
                proof=proof,
            )

        return report(
            Outcome.SHIPPED,
            Stage.SHIP,
            proof.reason,
            patch=patch,
            decision=decision,
            proof=proof,
        )

    # --- Helpers -------------------------------------------------------------

    def _retryable(self, report: RepairReport) -> bool:
        """Whether another attempt could plausibly do better.

        A rejected or unproven patch is worth one more try with the reason fed
        back. An agent that declined to propose anything is not — asking the
        same question again is how a system talks itself into a bad answer.
        """
        if report.stopped_at is Stage.DIAGNOSE:
            return False
        return report.outcome in {Outcome.REJECTED, Outcome.ABSTAINED}

    def _halt_reason(self) -> str | None:
        """Why Mender is switched off for this repository, if it is."""
        if not self.config.enabled:
            return "`enabled: false` in mender.yaml."
        return self.halted() if self.halted is not None else None

    def _prepare(self, workspace: Path) -> CommandResult | None:
        """Install dependencies, recording the step when there is one."""
        if self.environment.setup_command is None:
            return None
        with self.tracer.span(
            "prepare-sandbox", kind="tool", input=self.environment.setup_command
        ) as span:
            setup = self.environment.prepare(workspace)
            if setup is not None:
                span.update(
                    output=tail(setup.output, MAX_TRACED_CHARS),
                    metadata={"exit_code": setup.exit_code},
                )
            return setup

    def _formatter_output(
        self, workspace: Path, classification: Classification
    ) -> dict[str, str] | None:
        """Ask the repository's own formatter what a formatting fix looks like."""
        fix = self.config.format_fix_command
        if classification.failure_class is not FailureClass.FORMAT or fix is None:
            return None
        rewritten, outcome = capture_rewrites(
            self.runner, fix, workspace, timeout_seconds=self.config.sandbox.timeout_seconds
        )
        return rewritten if outcome.ok else None

    def _other_checks(self, workspace: Path, command: str) -> dict[str, CommandResult]:
        """Run the configured checks that were not the failing one, pre-patch."""
        configured = (
            self.config.lint_command,
            self.config.type_check_command,
            self.config.format_command,
        )
        return {
            other: self.runner.run(
                other,
                workspace=workspace,
                timeout_seconds=self.config.sandbox.timeout_seconds,
            )
            for other in configured
            if other is not None and other not in {command, self.config.test_command}
        }

    def _baseline_suite(
        self, workspace: Path, command: str, reproduction: Reproduction
    ) -> CommandResult:
        """Get a pre-patch run of the full suite to measure regressions against."""
        if command == self.config.test_command:
            return reproduction.first_run
        return self.runner.run(
            self.config.test_command,
            workspace=workspace,
            timeout_seconds=self.config.sandbox.timeout_seconds,
        )

    def _report(
        self,
        run: FailedRun,
        outcome: Outcome,
        stage: Stage,
        reason: str,
        started: float,
        trace: list[str],
        *,
        command: str = "",
        classification: Classification | None = None,
        reproduction: Reproduction | None = None,
        diagnosis: Diagnosis | None = None,
        patch: Patch | None = None,
        decision: PolicyDecision | None = None,
        proof: Proof | None = None,
    ) -> RepairReport:
        """Build the report for however this attempt ended."""
        return RepairReport(
            run=run,
            outcome=outcome,
            stopped_at=stage,
            reason=reason,
            command=command,
            classification=classification,
            reproduction=reproduction,
            diagnosis=diagnosis,
            patch=patch,
            decision=decision,
            proof=proof,
            duration_seconds=round(time.monotonic() - started, 3),
            agent=getattr(self.agent, "name", "unknown"),
            runner=getattr(self.runner, "name", "unknown"),
            trace=list(trace),
        )

    def _finish(self, report: RepairReport, source: Path) -> RepairReport:
        """Publish the evidence package and record where it went.

        Every outcome except an internal error is published. An abstention that
        nobody sees is the same as no abstention at all.

        The kill switch is asked again here. A repair takes minutes, and a human
        who reached for the switch in that time meant this one too.
        """
        if report.outcome is Outcome.ERROR:
            return report
        halt = self._halt_reason()
        if halt is not None:
            report.trace.append(f"halted: {halt} Nothing was published.")
            report.outcome = Outcome.HALTED
            report.stopped_at = Stage.SHIP
            report.reason = halt
            return report
        try:
            report.url = self.publisher.publish(report, render(report), workspace=source)
        except ShipError as exc:
            report.trace.append(f"ship: failed — {exc}")
        else:
            report.trace.append(f"ship: {report.url}")
        return report
