"""Command-line entry point for Mender.

Each command is one stage of the loop, plus ``repair`` which runs all of them.
Being able to stop after ``classify`` or ``reproduce`` matters: those are the
stages where Mender decides whether to act at all, and they should be
inspectable on their own.
"""

from __future__ import annotations

import os
import re
import signal
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from mender import __version__
from mender.classify import classify
from mender.config import ConfigError, MenderConfig, find_config, load_config
from mender.diagnose.agent import DiagnosisAgent
from mender.diagnose.heuristic import HeuristicAgent
from mender.evals import DEFAULT_JOBS, CaptureError, capture_case, render_results, run_corpus
from mender.github import (
    AppCredentials,
    GitHubClient,
    GitHubError,
    InstallationTokens,
    StaticToken,
    fetch_run,
)
from mender.intake import Intake, NotForMender
from mender.models import FailedRun
from mender.repair import Repairer, command_for
from mender.report import Outcome, RepairReport
from mender.sandbox import (
    DockerRunner,
    Environment,
    LocalRunner,
    Runner,
    available,
    reproduce,
)
from mender.ship.publish import DryRunPublisher, GitHubPublisher, Publisher
from mender.tracing import LangfuseTracer, NullTracer, Tracer, TracingError
from mender.watch.queue import Queue, QueueError
from mender.worker import Worker

app = typer.Typer(
    name="mender",
    help="CI that fixes itself, and proves the fix.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def prepare() -> None:
    """Make sure that stopping any command also tears its sandbox down.

    A plain SIGTERM would skip every `finally`, and with them the container
    teardown. Exiting through an exception does not.
    """
    signal.signal(signal.SIGTERM, _stop)


ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", "-c", help="Path to mender.yaml. Searched upward if omitted."),
]
WorkspaceOption = Annotated[
    Path,
    typer.Option("--workspace", "-w", help="The repository checkout to work against."),
]
RunUrlArgument = Annotated[
    str,
    typer.Argument(help="A run's URL: https://github.com/OWNER/NAME/actions/runs/ID"),
]

_RUN_URL = re.compile(
    r"https://github\.com/(?P<repository>[^/\s]+/[^/\s]+)/actions/runs/(?P<id>\d{1,18})(?:[/?#].*)?"
)


class RunnerChoice(StrEnum):
    """Which sandbox backend to execute in."""

    AUTO = "auto"
    DOCKER = "docker"
    LOCAL = "local"


class AgentChoice(StrEnum):
    """Which diagnosis agent to use."""

    HEURISTIC = "heuristic"
    ANTHROPIC = "anthropic"


class PublishChoice(StrEnum):
    """Where the evidence package goes."""

    DRY_RUN = "dry-run"
    GITHUB = "github"


class TraceChoice(StrEnum):
    """Where a record of every decision, prompt, and cost goes."""

    NONE = "none"
    LANGFUSE = "langfuse"


AgentOption = Annotated[AgentChoice, typer.Option("--agent", help="Diagnosis agent.")]
PublishOption = Annotated[
    PublishChoice, typer.Option("--publish", help="Where the evidence package goes.")
]
OutputOption = Annotated[
    Path, typer.Option("--output", help="Directory for dry-run evidence packages.")
]
TraceOption = Annotated[
    TraceChoice,
    typer.Option(
        "--trace",
        help="Record every decision, prompt, and cost. Sends source code and CI output.",
    ),
]
IsolatedRunnerOption = Annotated[
    RunnerChoice,
    typer.Option(
        "--runner",
        help="Sandbox backend. Never falls back to `local`, which has to be asked for.",
    ),
]


@app.command()
def version() -> None:
    """Print the installed Mender version."""
    typer.echo(f"mender {__version__}")


@app.command()
def validate(config: ConfigOption = None) -> None:
    """Validate a mender.yaml file and summarise the resolved configuration."""
    path, resolved = _load(config)

    blast = f"{resolved.policy.max_files_changed} files / {resolved.policy.max_lines_changed} lines"
    typer.secho(f"{path} is valid.", fg=typer.colors.GREEN)
    if not resolved.enabled:
        typer.secho("  enabled        no: Mender is switched off here", fg=typer.colors.YELLOW)
    typer.echo(f"  language       {resolved.language}")
    typer.echo(f"  test command   {resolved.test_command}")
    typer.echo(f"  setup command  {resolved.sandbox.setup_command or '(none)'}")
    typer.echo(f"  sandbox        {resolved.sandbox.image} (network={resolved.sandbox.network})")
    typer.echo(f"  blast radius   {blast}")
    typer.echo(f"  never touch    {len(resolved.policy.never_touch)} protected globs")
    typer.echo(f"  confidence     >= {resolved.diagnose.confidence_threshold}")


@app.command(name="classify")
def classify_logs(
    logs: Annotated[Path, typer.Argument(help="A file containing the failing CI output.")],
    config: ConfigOption = None,
) -> None:
    """Classify a failure from its logs, without running anything."""
    _, resolved = _load(config)
    text = _read(logs)
    result = classify(text)

    colour = typer.colors.GREEN if result.is_repairable else typer.colors.YELLOW
    typer.secho(f"{result.failure_class} (confidence {result.confidence})", fg=colour)
    typer.echo(f"  support        {result.support}")
    typer.echo(f"  matched rule   {result.rule or '(none)'}")
    typer.echo(f"  evidence       {result.evidence}")
    if result.competing_classes:
        typer.echo(f"  also matched   {', '.join(result.competing_classes)}")
    if result.failing_tests:
        typer.echo(f"  failing tests  {', '.join(result.failing_tests)}")
    typer.echo(f"  would run      {command_for(result, resolved)}")

    if result.confidence < resolved.diagnose.confidence_threshold:
        typer.secho(
            f"  Below the configured threshold "
            f"({resolved.diagnose.confidence_threshold}) — Mender would stop here.",
            fg=typer.colors.YELLOW,
        )


@app.command(name="reproduce")
def reproduce_failure(
    logs: Annotated[Path, typer.Argument(help="A file containing the failing CI output.")],
    workspace: WorkspaceOption = Path(),
    config: ConfigOption = None,
    runner: Annotated[
        RunnerChoice, typer.Option("--runner", help="Sandbox backend.")
    ] = RunnerChoice.AUTO,
) -> None:
    """Reproduce a failure in a sandbox and report whether it is real or flaky."""
    _, resolved = _load(config)
    classification = classify(_read(logs))
    backend = _build_runner(runner, resolved)
    environment = Environment(backend, resolved)
    command = command_for(classification, resolved)

    if command == environment.setup_command:
        backend = environment.setup_runner
    elif environment.setup_command is not None:
        typer.echo(f"Preparing with `{environment.setup_command}`…")
        setup = environment.prepare(workspace)
        if setup is not None and not setup.ok:
            _fail(f"The setup command exited {setup.exit_code}:\n{setup.output[-2000:]}")

    typer.echo(f"Running `{command}` in the {backend.name} sandbox…")
    result = reproduce(
        backend,
        resolved,
        workspace,
        command=command,
        expected=classification if classification.rule else None,
    )

    colour = typer.colors.GREEN if result.reproduced else typer.colors.YELLOW
    typer.secho(result.summary, fg=colour)
    typer.echo(f"  attempts       {result.attempts}")
    typer.echo(f"  failure rate   {result.failure_rate:.0%}")
    if not result.reproduced:
        raise typer.Exit(code=2)


@app.command()
def repair(
    logs: Annotated[Path, typer.Argument(help="A file containing the failing CI output.")],
    workspace: WorkspaceOption = Path(),
    config: ConfigOption = None,
    commit: Annotated[str, typer.Option("--commit", help="The failing commit SHA.")] = "HEAD",
    repository: Annotated[
        str, typer.Option("--repository", help="owner/name of the repository.")
    ] = "local/workspace",
    last_green: Annotated[
        str | None,
        typer.Option("--last-green", help="Last commit whose pipeline passed."),
    ] = None,
    runner: Annotated[
        RunnerChoice, typer.Option("--runner", help="Sandbox backend.")
    ] = RunnerChoice.AUTO,
    agent: AgentOption = AgentChoice.HEURISTIC,
    publish: PublishOption = PublishChoice.DRY_RUN,
    output: OutputOption = Path("mender-out"),
    trace: TraceOption = TraceChoice.NONE,
) -> None:
    """Run the full loop: classify, reproduce, diagnose, patch, prove, ship."""
    _, resolved = _load(config)
    tracer = _build_tracer(trace)
    repairer = Repairer(
        resolved,
        runner=_build_runner(runner, resolved),
        agent=_build_agent(agent, tracer),
        publisher=_build_publisher(publish, output, _build_client()),
        tracer=tracer,
    )
    run = FailedRun(
        repository=repository,
        commit=commit,
        job="cli",
        logs=_read(logs),
        last_green_commit=last_green,
    )

    report = repairer.repair(run, workspace)
    tracer.flush()
    _show(report)


@app.command(name="run")
def run_failed(
    url: RunUrlArgument,
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Use this mender.yaml instead of the repository's own. Dry runs only.",
        ),
    ] = None,
    runner: IsolatedRunnerOption = RunnerChoice.DOCKER,
    agent: AgentOption = AgentChoice.HEURISTIC,
    publish: PublishOption = PublishChoice.DRY_RUN,
    output: OutputOption = Path("mender-out"),
    trace: TraceOption = TraceChoice.NONE,
) -> None:
    """Fetch one failed GitHub Actions run and take it through the whole loop.

    Reads the logs, checks the code out at the failing commit, and repairs it or
    declines to. Nothing reaches the repository without --publish github.
    """
    repository, run_id = _parse_run_url(url)
    if config is not None and publish is PublishChoice.GITHUB:
        _fail(
            "--config is for trying Mender out. Publishing needs the repository's own "
            "mender.yaml, on its default branch: that file is how it opts in."
        )
    client = _build_client()
    tracer = _build_tracer(trace)
    intake = Intake(
        client,
        runner=_isolated_runner(runner),
        agent=_build_agent(agent, tracer),
        publisher=_build_publisher(publish, output, client),
        tracer=tracer,
        config=_load(config)[1] if config is not None else None,
    )
    try:
        report = intake.process(fetch_run(client, repository, run_id))
    except NotForMender as decision:
        typer.secho(f"Not one for Mender. {decision}", fg=typer.colors.YELLOW)
        return
    except GitHubError as exc:
        _fail(str(exc))
    finally:
        tracer.flush()
    _show(report)


@app.command()
def work(
    inbox: Annotated[
        Path, typer.Option("--inbox", help="Directory `mender watch` records failed runs in.")
    ] = Path("mender-inbox"),
    once: Annotated[
        bool, typer.Option("--once", help="Process what is waiting, then stop.")
    ] = False,
    runner: IsolatedRunnerOption = RunnerChoice.DOCKER,
    agent: AgentOption = AgentChoice.HEURISTIC,
    publish: PublishOption = PublishChoice.DRY_RUN,
    output: OutputOption = Path("mender-out"),
    trace: TraceOption = TraceChoice.NONE,
) -> None:
    """Take recorded failures through the repair loop as they arrive."""
    client = _build_client()
    tracer = _build_tracer(trace)
    queue = Queue(inbox)
    worker = Worker(
        queue,
        Intake(
            client,
            runner=_isolated_runner(runner),
            agent=_build_agent(agent, tracer),
            publisher=_build_publisher(publish, output, client),
            tracer=tracer,
        ),
        say=typer.echo,
    )
    try:
        with queue.worker():
            if once:
                typer.echo(f"Processed {worker.drain()} run(s).")
            else:
                typer.secho(f"Working through {inbox}", fg=typer.colors.GREEN)
                worker.run_forever()
    except QueueError as exc:
        _fail(str(exc))
    except KeyboardInterrupt:  # pragma: no cover - interactive
        typer.echo("\nStopped.")
    finally:
        tracer.flush()


@app.command()
def watch(
    secret: Annotated[
        str,
        typer.Option(
            "--secret",
            envvar="MENDER_WEBHOOK_SECRET",
            help="Shared webhook secret. Deliveries without a matching signature are rejected.",
        ),
    ],
    inbox: Annotated[
        Path, typer.Option("--inbox", help="Directory failed runs are recorded in.")
    ] = Path("mender-inbox"),
    host: Annotated[str, typer.Option("--host", help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port to bind.")] = 8000,
) -> None:
    """Receive CI webhooks and record failed runs for the repair loop."""
    from mender.watch.server import build_server

    server = build_server(secret=secret, inbox=inbox, host=host, port=port)
    typer.secho(f"Listening on http://{host}:{port}/ — recording to {inbox}", fg=typer.colors.GREEN)
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - interactive
        typer.echo("\nStopped.")
    finally:
        server.server_close()


@app.command(name="eval")
def run_evals(
    corpus: Annotated[Path, typer.Option("--corpus", help="The corpus root.")] = Path(
        "evals/corpus"
    ),
    agent: AgentOption = AgentChoice.HEURISTIC,
    runner: Annotated[
        RunnerChoice,
        typer.Option(
            "--runner", help="Sandbox backend. Cases that check out real code need `docker`."
        ),
    ] = RunnerChoice.LOCAL,
    jobs: Annotated[
        int, typer.Option("--jobs", min=1, max=32, help="How many cases to run at once.")
    ] = DEFAULT_JOBS,
    report: Annotated[
        Path | None, typer.Option("--report", help="Also write the results as markdown.")
    ] = None,
) -> None:
    """Run the failure corpus and publish the numbers, flattering or not."""
    if not corpus.is_dir():
        typer.secho(f"No corpus at {corpus}.", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)

    try:
        results = run_corpus(
            corpus,
            agent=_build_agent(agent),
            runner=(lambda _: LocalRunner()) if runner is RunnerChoice.LOCAL else _docker_runner,
            jobs=jobs,
        )
    except (ConfigError, GitHubError) as exc:
        _fail(str(exc))
    for result in results.results:
        mark = "✅" if result.matched else "❌"
        typer.echo(
            f"{mark} {result.name:<24} expected {result.expected:<10} "
            f"got {result.actual:<10} ({result.stopped_at})"
        )
        if not result.matched:
            typer.secho(f"     {result.reason}", fg=typer.colors.YELLOW)

    typer.echo("")
    typer.echo(f"  matched          {results.matched}/{results.total}")
    typer.echo(f"  repair rate      {results.repair_summary}")
    typer.secho(f"  false-fix rate   {results.false_fix_rate:.0%}", fg=typer.colors.CYAN)
    typer.echo(f"  abstention rate  {results.abstention_rate:.0%}")
    typer.echo(f"  mean time        {results.mean_seconds:.1f}s")
    typer.echo(f"  total cost       ${results.total_cost_usd:.4f}")
    if report is not None:
        report.write_text(render_results(results, agent=agent), encoding="utf-8")
        typer.echo(f"  written to       {report}")

    if results.matched != results.total:
        raise typer.Exit(code=1)


@app.command()
def capture(
    url: RunUrlArgument,
    name: Annotated[str, typer.Option("--name", help="Directory name for the case.")],
    expect: Annotated[Outcome, typer.Option("--expect", help="The outcome Mender should reach.")],
    config: Annotated[
        Path, typer.Option("--config", "-c", help="The mender.yaml to replay the run under.")
    ],
    fix_commit: Annotated[
        str | None,
        typer.Option("--fix", help="The commit in which a human fixed it, in full."),
    ] = None,
    notes: Annotated[str, typer.Option("--notes", help="Why this case is worth having.")] = "",
    into: Annotated[Path, typer.Option("--into", help="The corpus to add it to.")] = Path(
        "evals/historical"
    ),
) -> None:
    """Turn a real failed run into an eval case, before its logs expire."""
    repository, run_id = _parse_run_url(url)
    _load(config)
    try:
        directory = capture_case(
            _build_client(),
            repository,
            run_id,
            into=into,
            name=name,
            expect=expect,
            config=config,
            fix_commit=fix_commit,
            notes=notes,
        )
    except (CaptureError, GitHubError) as exc:
        _fail(str(exc))
    typer.secho(f"Captured {directory}", fg=typer.colors.GREEN)


# --- Wiring ------------------------------------------------------------------


def _fail(message: str) -> NoReturn:
    """Print an error and exit."""
    typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


def _stop(signum: int, frame: object) -> NoReturn:
    """Leave through an exception, so that teardown runs."""
    del frame
    raise SystemExit(128 + signum)


def _show(report: RepairReport) -> None:
    """Print a finished repair, and exit non-zero if Mender itself failed."""
    for step in report.trace:
        typer.echo(f"  {step}")
    colour = typer.colors.GREEN if report.shipped else typer.colors.YELLOW
    typer.secho(f"\n{report.headline}", fg=colour)
    if report.url:
        typer.echo(f"Evidence: {report.url}")
    if report.outcome is Outcome.ERROR:
        raise typer.Exit(code=1)


def _parse_run_url(url: str) -> tuple[str, int]:
    """Split a run's URL into its repository and identifier."""
    match = _RUN_URL.fullmatch(url.strip())
    if match is None:
        _fail(
            f"{url!r} is not a GitHub Actions run. Expected something like "
            f"https://github.com/owner/name/actions/runs/123456789"
        )
    return match["repository"], int(match["id"])


def _load(config: Path | None) -> tuple[Path, MenderConfig]:
    """Find and load the configuration, or exit with a readable message."""
    try:
        path = config if config is not None else find_config()
        return path, load_config(path)
    except ConfigError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc


def _read(path: Path) -> str:
    """Read a log file, or exit with a readable message."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        typer.secho(f"Could not read {path}: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc


def _build_runner(choice: RunnerChoice, config: MenderConfig) -> Runner:
    """Pick a sandbox backend, warning loudly when isolation is given up."""
    if choice is RunnerChoice.DOCKER:
        return DockerRunner(config.sandbox)
    if choice is RunnerChoice.LOCAL:
        _warn_local()
        return LocalRunner()
    if available():
        return DockerRunner(config.sandbox)
    typer.secho(
        "No Docker daemon found; falling back to the local runner.",
        fg=typer.colors.YELLOW,
    )
    _warn_local()
    return LocalRunner()


def _warn_local() -> None:
    """State plainly what the local runner gives up."""
    typer.secho(
        "The local runner has no container, no network isolation, and no resource "
        "caps. Only point it at code you would run yourself.",
        fg=typer.colors.YELLOW,
    )


def _docker_runner(config: MenderConfig) -> Runner:
    """Build a container sandbox from a repository's configuration."""
    return DockerRunner(config.sandbox)


def _isolated_runner(choice: RunnerChoice) -> Callable[[MenderConfig], Runner]:
    """Pick a backend for code fetched from somewhere else.

    Unlike :func:`_build_runner` this never falls back. The person at the
    keyboard did not write this code and may not even be there.
    """
    if choice is RunnerChoice.LOCAL:
        _warn_local()
        return lambda _: LocalRunner()
    if not available():
        _fail(
            "No Docker daemon found. Code fetched from a repository is only run in a "
            "container, unless you pass --runner local to accept running it directly."
        )
    return _docker_runner


def _build_agent(choice: AgentChoice, tracer: Tracer | None = None) -> DiagnosisAgent:
    """Construct the requested diagnosis agent."""
    if choice is AgentChoice.ANTHROPIC:
        from mender.diagnose.anthropic_agent import AnthropicAgent

        return AnthropicAgent(tracer=tracer)
    return HeuristicAgent()


def _build_publisher(choice: PublishChoice, output: Path, client: GitHubClient) -> Publisher:
    """Construct the requested publisher."""
    if choice is PublishChoice.GITHUB:
        return GitHubPublisher(client=client)
    return DryRunPublisher(output)


def _build_client() -> GitHubClient:
    """Authenticate as a GitHub App when one is configured, else as ``gh`` does."""
    app_id = os.environ.get("MENDER_APP_ID")
    key = os.environ.get("MENDER_APP_PRIVATE_KEY_FILE")
    if bool(app_id) != bool(key):
        _fail("Set both MENDER_APP_ID and MENDER_APP_PRIVATE_KEY_FILE, or neither.")
    if app_id and key:
        return GitHubClient(InstallationTokens(AppCredentials(app_id, Path(key))))
    return GitHubClient(StaticToken())


def _build_tracer(choice: TraceChoice) -> Tracer:
    """Construct the requested tracer."""
    if choice is TraceChoice.NONE:
        return NullTracer()
    try:
        return LangfuseTracer()
    except TracingError as exc:
        _fail(str(exc))
