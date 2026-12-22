"""The quantic-agent command.

It still has no scheduled tasks. What it can do so far: --check reports the
model server and its models, --ask sends one prompt and prints the reply, and
--research answers a question in two phases: research, where the model calls
Quantic's tools (each call traced to stderr as it completes), then writing,
where it answers from what they returned and nothing else. Given several
times, it answers the questions at once: their model calls take turns at the
GPU, and their tool calls share one pace under Quantic's rate limit. Every research run
is stored with its tool calls in a SQLite database: --runs lists them, --run N
shows one and re-checks its answer against the data it was given, and
--resume N carries on with a run that stopped, from the phase it had reached.
--approve N and --reject N record a reviewer's verdict on a run's answer.
Approved answers are style memory: a writer is shown the most similar ones as
examples of the house voice, and --recall shows which those would be.
--week-ahead researches next week's ex-dividend dates the same way, looks up
the week's earnings and recent dividend changes itself, then writes the
Dividend Week Ahead in every locale into --out, in YEAR/week-ahead-WNN as on
Quantic: the data from the tool results, the prose by the model, with no
figures in it, translated and checked locale by locale. --pr N opens a pull
request with a Week Ahead run's files on Quantic's repository, as a GitHub
App; the agent never merges. --sync reads back what became of its pull
requests: a merge records the run as approved, a close as rejected.

Exit status: 0 success, 1 failure (including --timeout running out), 2 wrong
usage, 3 the model server or the MCP server wasn't there to answer (or
Quantic's rate limit didn't clear), 4 a --research answer contains figures no
tool returned (design N1), 5 research gathered no data, so nothing was
written, 6 a Week Ahead was written but some locales were held, 130 stopped
by Ctrl-C or SIGTERM. For several questions, the status is the first one that
isn't 0, in the order the questions were given. After 3, 5 or 130, --resume
continues the run (design §3.6). On 130 the request in flight was cancelled,
and Ollama stops working on it too.
"""

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from collections.abc import Coroutine, Sequence
from datetime import date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from typing import Any, TextIO

from quantic_agent import (
    agent,
    corrections,
    daily,
    github,
    gpu,
    llm,
    logs,
    memory,
    provenance,
    publish,
    quantic,
    store,
    weekahead,
    wording,
)
from quantic_agent.tools import DIVIDEND_CALENDAR, GET_STOCK, Tool

# Chosen by measurement on the agent's own tasks (decision 0005, update of
# 2026-12-22), with the thinking level it was measured at. A mixture of
# experts, it runs with about half of itself in system RAM. Development
# happens on a different machine, so both options below read an environment
# variable first and nothing is baked in.
DEFAULT_MODEL = "qwen4:35b-a3b-q4_K_M"

# How much the model reasons before each reply, by the names --think takes.
THINK: dict[str, llm.Think] = {
    "off": False,
    "on": True,
    "low": "low",
    "medium": "medium",
    "high": "high",
}
# The default model's level. Any other model doesn't think unless asked:
# Qwen3.8 reads a level as "on", and took 173s for the prose alone.
DEFAULT_THINK = "low"

# Exit statuses, as documented at the top of this file. 2 is argparse's.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_UNAVAILABLE = 3
EXIT_UNVERIFIED = 4
EXIT_NO_DATA = 5
EXIT_HELD = 6
EXIT_INTERRUPTED = 130  # 128 + SIGINT, the shell's convention for Ctrl-C

# Bounds one run, in seconds. The slowest request measured on the target
# machine took 94s (a 27B partly in system RAM, 64K context) and the slowest
# cold load 64s (Qwen4, from disk); a whole Week Ahead (research, prose and
# six translations) took up to 255s. Ten minutes leaves more than double. It must
# never be short enough to cut off a load: cancelling a load aborts it, and
# the next attempt starts from zero.
DEFAULT_TIMEOUT = 600.0

# The context window research and writing ask Ollama for. Its own default,
# 4096 tokens, is silently exceeded by a handful of get_stock results, and
# Ollama then drops the start of the conversation. 32K kept the default model
# wholly on a 16GB GPU (docs/benchmarks); see lesson 09 for the measurement.
DEFAULT_NUM_CTX = 32768

# The model that turns text into vectors for style memory, chosen by
# measurement (lesson 10), and how many approved answers a writer is shown.
DEFAULT_EMBED_MODEL = "qwen3-embedding:0.6b"
EXAMPLES = 2


def _think(value: str) -> llm.Think:
    """--think's value. A type, not choices: argparse checks a default taken
    from the environment against the first, never against the second."""
    if value not in THINK:
        raise argparse.ArgumentTypeError(f"{value!r} is not one of {', '.join(THINK)}")
    return THINK[value]


def _client(args: argparse.Namespace, model: str) -> llm.Client:
    """The client for a run by model, which a resumed run names itself: how
    much it thinks, unless --think says, depends on which model it is."""
    think: llm.Think | None = args.think
    if think is None:
        think = THINK[DEFAULT_THINK] if model.lower() == DEFAULT_MODEL.lower() else False
    return llm.Client(args.ollama, model, think=think)


def main(argv: Sequence[str] | None = None) -> int:
    """Runs the command and returns its exit status.

    A usage mistake, --help and --version end the run from inside argparse by
    raising SystemExit (2 for a mistake, 0 for the others). Every other status
    is returned.
    """
    logs.setup()
    parser = argparse.ArgumentParser(
        prog="quantic-agent",
        description="Drafts data-grounded content for Quantic with a local model.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {version('quantic-agent')}",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--check", action="store_true", help="report the model server and its models"
    )
    action.add_argument("--ask", metavar="PROMPT", help="send one prompt and print the reply")
    action.add_argument(
        "--research",
        metavar="QUESTION",
        action="append",
        help="answer a question using Quantic's tools; give it several times to answer several "
        "questions at once",
    )
    action.add_argument(
        "--resume",
        type=int,
        metavar="N",
        help="carry on with run N, stopped or failed before answering, with its own model",
    )
    action.add_argument(
        "--approve", type=int, metavar="N", help="approve run N's answer: it becomes style memory"
    )
    action.add_argument(
        "--reject", type=int, metavar="N", help="reject run N's answer; it stops being style memory"
    )
    action.add_argument(
        "--recall",
        metavar="QUESTION",
        help="show the approved answers a writer would be shown for QUESTION",
    )
    action.add_argument(
        "--week-ahead",
        action="store_true",
        help="write the Dividend Week Ahead for next week, in every locale, into --out",
    )
    action.add_argument(
        "--pr",
        type=int,
        metavar="N",
        help="open a pull request with Week Ahead run N's files, for review (see --repo)",
    )
    action.add_argument(
        "--sync",
        action="store_true",
        help="record what became of the agent's pull requests: merged approves, closed rejects",
    )
    action.add_argument(
        "--weekly",
        action="store_true",
        help="the scheduled job: record pull request verdicts (--sync), write next week's "
        "Week Ahead unless it's written (resuming a run that stopped), and open its pull "
        "request; exit 3, to be tried later, when other programs hold the GPU",
    )
    action.add_argument(
        "--daily",
        action="store_true",
        help="the weekday job: record what was posted from earlier issues (--sync), draft "
        "today's X posts unless they're drafted, and open their issue for review; exit 3, to "
        "be tried later, when other programs hold the GPU",
    )
    action.add_argument("--runs", action="store_true", help="list recent research runs")
    action.add_argument(
        "--run",
        type=int,
        metavar="N",
        help="show one run, and re-check its answer against the tool results it was given",
    )
    parser.add_argument(
        "--ollama",
        default=os.environ.get("OLLAMA_HOST") or llm.DEFAULT_BASE_URL,
        help="model server URL (default: $OLLAMA_HOST, else %(default)s)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("QUANTIC_MODEL") or DEFAULT_MODEL,
        help="model to generate with (default: $QUANTIC_MODEL, else %(default)s)",
    )
    parser.add_argument(
        "--think",
        type=_think,
        default=os.environ.get("QUANTIC_THINK") or None,
        metavar="LEVEL",
        help=f"how much the model reasons before each reply: {', '.join(THINK)} "
        f"(default: $QUANTIC_THINK, else {DEFAULT_THINK} for the default model, off for others)",
    )
    parser.add_argument(
        "--mcp",
        default=os.environ.get("QUANTIC_MCP_URL") or quantic.DEFAULT_URL,
        help="Quantic's MCP server (default: $QUANTIC_MCP_URL, else %(default)s)",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=os.environ.get("QUANTIC_AGENT_DB") or default_db_path(),
        help="the database of runs and tool calls (default: $QUANTIC_AGENT_DB, else %(default)s)",
    )
    parser.add_argument(
        "--gpu-max-others",
        type=int,
        default=int(os.environ.get("QUANTIC_GPU_MAX_OTHERS") or gpu.DEFAULT_MAX_OTHERS),
        metavar="MIB",
        help="--weekly steps aside when programs other than Ollama hold more video memory "
        "than this (default: $QUANTIC_GPU_MAX_OTHERS, else %(default)s)",
    )
    parser.add_argument(
        "--week",
        type=_week,
        metavar="YYYY-Www",
        help="with --week-ahead: the week to write, such as 2026-W44, starting today or later "
        "(default: next week)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=os.environ.get("QUANTIC_AGENT_OUT") or "insights",
        metavar="DIR",
        help="where --week-ahead writes its files (default: $QUANTIC_AGENT_OUT, else %(default)s)",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("QUANTIC_AGENT_REPO") or "",
        metavar="OWNER/NAME",
        help="the repository --pr opens pull requests on (default: $QUANTIC_AGENT_REPO)",
    )
    parser.add_argument(
        "--repo-path",
        default=os.environ.get("QUANTIC_AGENT_REPO_PATH") or "priv/insights",
        metavar="PATH",
        help="where in the repository a post's folder goes "
        "(default: $QUANTIC_AGENT_REPO_PATH, else %(default)s)",
    )
    parser.add_argument("--note", default="", help="a reviewer's note, with --approve or --reject")
    parser.add_argument(
        "--embed-model",
        default=os.environ.get("QUANTIC_EMBED_MODEL") or DEFAULT_EMBED_MODEL,
        help="the model that embeds text for style memory "
        "(default: $QUANTIC_EMBED_MODEL, else %(default)s)",
    )
    parser.add_argument(
        "--num-ctx",
        type=int,
        default=int(os.environ.get("QUANTIC_NUM_CTX") or DEFAULT_NUM_CTX),
        metavar="TOKENS",
        help="the model's context window for research and writing "
        "(default: $QUANTIC_NUM_CTX, else %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        metavar="SECONDS",
        help="give up on a run after this long; 0 for no limit (default: %(default)g)",
    )
    args = parser.parse_args(argv)
    if args.week is not None:
        if not args.week_ahead:
            parser.error("--week goes with --week-ahead")
        if not weekahead.can_write(args.week, today()):
            parser.error(
                f"{args.week.period} started on {args.week.start}: the calendar counts from "
                "today, so its first days would be missing. A week starting today or later"
            )

    # Reading the history needs neither the model nor Quantic.
    if args.runs:
        with store.Store(args.db) as db:
            return _show_runs(db)
    if args.run is not None:
        with store.Store(args.db) as db:
            return _show_run(db, args.run)
    if args.reject is not None:
        with store.Store(args.db) as db:
            try:
                db.reject(args.reject, args.note)
            except store.NotReviewableError as err:
                _error(str(err))
                return EXIT_FAILED
        _note(f"run {args.reject} rejected", run=args.reject, verdict="rejected")
        return EXIT_OK
    if args.pr is not None or args.sync:
        try:
            return asyncio.run(_github_task(args))
        except KeyboardInterrupt, asyncio.CancelledError:
            _warn("stopped; the request in flight was cancelled")
            return EXIT_INTERRUPTED
    if args.weekly or args.daily:
        try:
            return asyncio.run(_weekly(args) if args.weekly else _daily(args))
        except KeyboardInterrupt, asyncio.CancelledError:
            _warn("stopped; the request in flight was cancelled")
            return EXIT_INTERRUPTED
    wanted = (
        args.check,
        args.ask,
        args.research,
        args.week_ahead,
        args.resume,
        args.approve,
        args.recall,
    )
    if not any(w not in (None, False) for w in wanted):
        print("quantic-agent: no tasks defined yet")
        return EXIT_OK

    # asyncio.run turns Ctrl-C into a cancellation of _run, then re-raises it
    # here as KeyboardInterrupt once _run has unwound. SIGTERM cancels _run
    # too (cancel_on_sigterm), and arrives as the CancelledError itself.
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt, asyncio.CancelledError:
        _warn("stopped; the request in flight was cancelled")
        return EXIT_INTERRUPTED


async def _run(args: argparse.Namespace) -> int:
    cancel_on_sigterm()
    if args.resume is not None:
        with store.Store(args.db) as db:
            try:
                run = db.resume(args.resume)
            except store.NotResumableError as err:
                _error(str(err))
                return EXIT_FAILED
            _note(
                f"resuming run {run.id} in its {run.phase} phase, "
                f"with {len(run.calls)} tool call(s) recorded"
            )
            # A resumed run goes on with the model it started with, which is
            # the one its record names.
            async with _client(args, run.model) as client:
                if run.kind == weekahead.KIND:
                    return await _week_ahead(client, db, args, _pace(), run=run)
                return await _research(client, db, args, _pace(), run=run)
    if args.week_ahead:
        with store.Store(args.db) as db:
            async with _client(args, args.model) as client:
                return await _week_ahead(client, db, args, _pace())
    if args.research is not None:
        with store.Store(args.db) as db:
            async with _client(args, args.model) as client:
                return await _research_all(client, db, args)
    if args.approve is not None or args.recall is not None:
        with store.Store(args.db) as db:
            async with _client(args, args.model) as client:
                try:
                    async with asyncio.timeout(args.timeout or None):
                        if args.approve is not None:
                            return await _approve(client, db, args)
                        return await _show_recall(client, db, args)
                except TimeoutError:
                    return _gave_up(args.timeout)
                except llm.LLMError as err:
                    return _fail(err, args)
    async with _client(args, args.model) as client:
        try:
            # One deadline for the whole run, whatever it does inside; None
            # means no limit.
            async with asyncio.timeout(args.timeout or None):
                if args.check:
                    return await _check(client, args.ollama)
                return await _ask(client, args.ask)
        except TimeoutError:
            return _gave_up(args.timeout)
        except llm.LLMError as err:
            return _fail(err, args)


def _gave_up(timeout: float) -> int:
    _error(
        f"gave up after {timeout:g}s (--timeout). A cold model can take "
        "half a minute to load, and a long generation longer."
    )
    return EXIT_FAILED


def _week(text: str) -> weekahead.Week:
    try:
        return weekahead.parse_week(text)
    except ValueError as err:
        raise argparse.ArgumentTypeError(str(err)) from None


def today() -> date:
    """The local date: what "next week" counts from. Tests replace it."""
    return datetime.now().astimezone().date()


def default_db_path() -> Path:
    """Where the run history lives by default. It follows the XDG base
    directory convention: history is "state", data that persists between runs
    but isn't configuration."""
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "quantic-agent" / "agent.db"


def cancel_on_sigterm() -> None:
    """Makes SIGTERM, what systemd sends to stop a service, cancel the running
    task the way Ctrl-C does. Only the first one: after it, SIGTERM is back to
    its default, so a second one ends the process at once instead of waiting
    for a clean stop."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    if task is None:
        return

    def stop() -> None:
        loop.remove_signal_handler(signal.SIGTERM)
        task.cancel()

    loop.add_signal_handler(signal.SIGTERM, stop)


def _fail(err: Exception, args: argparse.Namespace) -> int:
    """Reports err and chooses the exit status, by the kind of error: its
    class, never its message, which is for people and can change."""
    match err:
        case llm.ServerUnavailableError():
            _error(f"no model server answering at {args.ollama}. Is Ollama running?")
            _error(str(err))
            return EXIT_UNAVAILABLE
        case quantic.ToolServerUnavailableError():
            _error(f"no MCP server answering at {args.mcp}.")
            _error(str(err))
            return EXIT_UNAVAILABLE
        case quantic.RateLimitedError():
            _error("Quantic's rate limit didn't clear; resume the run later.")
            _error(str(err))
            return EXIT_UNAVAILABLE
        case llm.ModelNotFoundError():
            _not_pulled(args.model)
        case llm.APIError(status_code=status) if status >= 500:
            # The server itself failed, such as a model it couldn't load. The
            # reason is in its log, not in the reply.
            _error(str(err))
            _error("the model server failed; its log has the cause (journalctl -u ollama)")
        case _:
            _error(str(err))
    return EXIT_FAILED


def _not_pulled(model: str) -> None:
    _error(f"{model} is not on this server. Pull it with: ollama pull {model}")


def _error(message: str, **values: Any) -> None:
    """Something that failed, on stderr (logs): an error to the journal."""
    logs.LOGGER.error(message, extra=logs.fields(**values))


def _warn(message: str, **values: Any) -> None:
    """Something a person should know about that isn't a failure."""
    logs.LOGGER.warning(message, extra=logs.fields(**values))


def _note(message: str, **values: Any) -> None:
    """Progress: what was done."""
    logs.LOGGER.info(message, extra=logs.fields(**values))


def _outcome(run_id: int, state: store.State) -> None:
    """How a run ended, at the level its state calls for."""
    level = {
        store.State.ANSWERED: logging.INFO,
        store.State.FAILED: logging.ERROR,
    }.get(state, logging.WARNING)
    logs.LOGGER.log(level, f"run {run_id} {state}", extra=logs.fields(run=run_id, state=state))


async def _check(client: llm.Client, base_url: str) -> int:
    print(f"ollama {await client.version()} at {base_url}")
    selected = False
    for m in await client.models():
        # Names compare case-insensitively because that is how Ollama
        # resolves them.
        marker = " "
        if m.name.casefold() == client.model.casefold():
            marker, selected = "*", True
        print(
            f"{marker} {m.name:<26} {m.size / 1e9:5.1f} GB  {m.details.parameter_size:<6} "
            f"{m.details.quantization_level:<7} ctx {short_count(m.details.context_length):<5} "
            f"{' '.join(m.capabilities)}"
        )
    # The agent runs where its developer isn't sitting, so a model that was
    # never pulled has to be loud now rather than a 404 mid-task.
    if not selected:
        _not_pulled(client.model)
        return EXIT_FAILED
    return EXIT_OK


async def _approve(client: llm.Client, db: store.Store, args: argparse.Namespace) -> int:
    """Approves a run's answer: embeds it, then records the verdict and the
    vector together."""
    try:
        run = db.run(args.approve)
    except store.NotFoundError:
        _error(f"there is no run {args.approve}")
        return EXIT_FAILED
    if run.draft is None:
        _error(f"run {run.id} has no answer to review")
        return EXIT_FAILED
    if run.kind != "research":
        # A post's review is its pull request (milestone 12), and a post is
        # not an example for answering questions.
        _error(f"run {run.id} is a {run.kind}: only research answers can be approved")
        return EXIT_FAILED
    usage = memory.documented(args.embed_model) or memory.PLAIN
    embedded = await client.embed([usage.document + run.draft.content], model=args.embed_model)
    try:
        db.approve(run.id, args.note, args.embed_model, embedded.embeddings[0], run.draft.content)
    except store.NotReviewableError as err:
        _error(str(err))
        return EXIT_FAILED
    _note(f"run {run.id} approved: style memory now", run=run.id, verdict="approved")
    return EXIT_OK


async def _recall(
    client: llm.Client, db: store.Store, question: str, model: str, exclude: int = 0
) -> list[memory.Match]:
    """The approved answers most similar to question. With none approved, it
    asks nothing of the GPU. The question is embedded as the model's
    documentation asks for a query, and as it was measured."""
    memories = [m for m in db.memories(model) if m.run_id != exclude]
    if not memories:
        return []
    usage = memory.documented(model) or memory.PLAIN
    embedded = await client.embed([usage.query + question], model=model)
    return memory.nearest(embedded.embeddings[0], memories, EXAMPLES)


async def _show_recall(client: llm.Client, db: store.Store, args: argparse.Namespace) -> int:
    matches = await _recall(client, db, args.recall, args.embed_model)
    if not matches:
        print(f"no approved answers embedded with {args.embed_model}")
    for m in matches:
        print(f"run {m.memory.run_id} · {m.score:.3f}\n{m.memory.text}\n")
    return EXIT_OK


def _pace() -> quantic.Pace:
    """The pace every MCP session in this process shares."""

    def on_wait(seconds: float) -> None:
        _note(f"pacing: waiting {seconds:.1f}s to stay under Quantic's rate limit")

    return quantic.Pace(on_wait=on_wait)


async def _research_all(client: llm.Client, db: store.Store, args: argparse.Namespace) -> int:
    """Answers every --research question at once, each its own run. They
    share the model client, whose semaphore makes their model calls take
    turns at the GPU, and one pace for Quantic. The status is the first that
    isn't 0, in question order: a scheduler reads one number."""
    pace = _pace()
    questions: list[str] = args.research
    if len(questions) == 1:
        return await _research(client, db, args, pace, question=questions[0])
    async with asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(_research(client, db, args, pace, question=q, batch=True))
            for q in questions
        ]
    return next((code for t in tasks if (code := t.result()) != EXIT_OK), EXIT_OK)


async def _research(
    client: llm.Client,
    db: store.Store,
    args: argparse.Namespace,
    pace: quantic.Pace,
    *,
    question: str = "",
    run: store.Run | None = None,
    batch: bool = False,
) -> int:
    """Answers one question in two phases, research then write (design §3.1),
    recording the run as it goes: the run when it starts, each tool call as it
    completes, a checkpoint when research is done, and the outcome and draft
    when it ends. A resumed run, passed as run, starts at the phase it had
    reached: one stopped while writing doesn't call a single tool again.

    A new run is recorded here, in the task that answers it, before its first
    await. A task cancelled before it starts never runs a line, so it leaves
    no run behind; one recorded before the task started would stay "running"
    for ever. In a batch, each line on stderr names its run."""
    if run is None:
        run = db.run(db.start_run("research", question, client.model))
    label = f"run {run.id}: " if batch else ""
    options = llm.Options(num_ctx=args.num_ctx)

    def say(message: str, level: int = logging.WARNING) -> None:
        logs.LOGGER.log(level, label + message, extra=logs.fields(run=run.id))

    # The record's calls, continued in place by the research phase.
    gathered = agent.Research(calls=run.calls, tokens=run.tokens, exhausted=run.exhausted)
    written = 0  # tokens the writer used, if it got that far

    def finish(
        state: store.State, error: str | None = None, draft: store.Draft | None = None
    ) -> None:
        db.finish(run.id, state, error, draft, tokens=gathered.tokens + written)
        _outcome(run.id, state)
        if draft is None:
            say(f"to carry on from where it stopped: quantic-agent --resume {run.id}", logging.INFO)

    # "Today" is the day the run started, when its data was fetched, even for
    # a run resumed later: the answer describes that data.
    today = run.started_at.astimezone().date()
    try:
        # The deadline covers the handshake, every model turn, every tool
        # call and the writing. It sits inside this try, so running out of
        # time arrives as TimeoutError and a signal as CancelledError: two
        # different outcomes.
        async with asyncio.timeout(args.timeout or None):
            if run.phase is store.Phase.RESEARCH:
                await _research_phase(client, db, run, gathered, args, pace, options, label)
                if not gathered.has_data:
                    # Nothing to write from. Writing anyway produced "no data
                    # was retrieved" answers that counted as answered. The run
                    # stays in research, so resuming tries again.
                    say("research gathered no data (no tool call succeeded); nothing to write")
                    finish(store.State.NO_DATA, "research gathered no data")
                    return EXIT_NO_DATA
                if gathered.exhausted is not None:
                    say(
                        f"research stopped when its {gathered.exhausted} budget ran out; "
                        "writing from what it gathered"
                    )
                db.checkpoint(run.id, store.Phase.WRITE, gathered.tokens, gathered.exhausted)
            # Style memory: approved answers like this question, as examples.
            # Recorded before the writer sees them (N3).
            matches = await _recall(client, db, run.input, args.embed_model, exclude=run.id)
            if matches:
                db.record_examples(run.id, matches)
            examples = [m.memory.text for m in matches]
            writer = agent.Writer(client, today=today, options=options, examples=examples)
            draft = await writer.write(run.input, gathered)
            written = draft.tokens
    except asyncio.CancelledError:
        # Recorded, then passed on. finish() is synchronous, so it runs to the
        # end even in a cancelled task: cancellation only lands at an await.
        finish(store.State.INTERRUPTED)
        raise
    except TimeoutError:
        finish(store.State.FAILED, f"gave up after {args.timeout:g}s")
        return _gave_up(args.timeout)
    except agent.NothingWrittenError as err:
        written = err.tokens
        finish(store.State.FAILED, str(err))
        say(str(err), logging.ERROR)
        return EXIT_FAILED
    except (llm.LLMError, quantic.ToolServerError) as err:
        finish(store.State.FAILED, str(err))
        return _fail(err, args)

    if batch:
        print(f"=== run {run.id}: {run.input}")
    print(draft.text)
    if draft.truncated:
        say("the answer was truncated: the model hit its token limit")
    try:
        findings = _check_figures(run, draft.text, gathered.calls)
    except provenance.ProvenanceError as err:
        finish(store.State.FAILED, str(err))
        say(str(err), logging.ERROR)
        return EXIT_FAILED
    saved = store.Draft(content=draft.text, truncated=draft.truncated, findings=findings)
    if findings:
        _report_findings(findings, sys.stderr, label)
        finish(store.State.UNVERIFIED, draft=saved)
        return EXIT_UNVERIFIED
    finish(store.State.ANSWERED, draft=saved)
    return EXIT_OK


async def _research_phase(
    client: llm.Client,
    db: store.Store,
    run: store.Run,
    gathered: agent.Research,
    args: argparse.Namespace,
    pace: quantic.Pace,
    options: llm.Options,
    label: str,
    tools: Sequence[Tool[Any]] = (DIVIDEND_CALENDAR, GET_STOCK),
) -> None:
    """Lets the model call Quantic's tools (all of them unless given),
    recording each call as it completes, and carrying on from what gathered
    already holds."""

    def on_call(seq: int, call: agent.Call) -> None:
        _trace(call, label)
        db.record_call(run.id, seq, call)

    async with quantic.Server(args.mcp, on_retry=_on_retry(label), pace=pace) as server:
        researcher = agent.Researcher(
            model=client, server=server, tools=list(tools), options=options
        )
        await researcher.research(run.input, gathered, on_call=on_call)


def _on_retry(label: str) -> quantic.OnRetry:
    def on_retry(method: str, retry: int, wait: float) -> None:
        _warn(f"{label}Quantic's rate limit; retry {retry} of {method} in {wait:.1f}s")

    return on_retry


async def _look_up(
    db: store.Store,
    run: store.Run,
    gathered: agent.Research,
    week: weekahead.Week,
    args: argparse.Namespace,
    pace: quantic.Pace,
) -> None:
    """The Week Ahead's calls that code makes (weekahead.look_up), recorded
    with the run's calls, after the model's."""

    def record(call: agent.Call) -> None:
        gathered.calls.append(call)
        _trace(call, "")
        db.record_call(run.id, len(gathered.calls) - 1, call)

    async with quantic.Server(args.mcp, on_retry=_on_retry(""), pace=pace) as server:
        await weekahead.look_up(server, week, today(), gathered.calls, record)


async def _week_ahead(
    client: llm.Client,
    db: store.Store,
    args: argparse.Namespace,
    pace: quantic.Pace,
    *,
    run: store.Run | None = None,
    show: bool = True,
) -> int:
    """The Dividend Week Ahead for the week after today: research as for any
    question, then the post in every locale (weekahead), recorded with the
    run. A run stopped after research resumes without calling a tool: its
    data is rebuilt from the calls it recorded, and the prose written again.

    Research must have gathered the whole week (weekahead.gather), or the
    run fails in its research phase, to be resumed. The English prose must
    have no figures, or nothing is published. A translation that fails its
    check is held, and the rest are written."""
    # The week asked for (--week), or else the week after today, recorded with
    # the run, so that a run resumed later, its pull request and --weekly all
    # read back the same week: weekahead.week_of.
    if run is None:
        started = today()
        asked: weekahead.Week | None = getattr(args, "week", None)
        week = asked or weekahead.week_after(started)
        run = db.run(
            db.start_run(
                weekahead.KIND,
                weekahead.question(started, week),
                client.model,
                week_start=week.start,
            )
        )
    week = weekahead.week_of(run)
    options = llm.Options(num_ctx=args.num_ctx)
    gathered = agent.Research(calls=run.calls, tokens=run.tokens, exhausted=run.exhausted)
    spent = 0  # tokens the writer and the translators used

    def finish(
        state: store.State,
        error: str | None = None,
        draft: store.Draft | None = None,
        posts: Sequence[store.Post] = (),
    ) -> None:
        db.finish(run.id, state, error, draft, tokens=gathered.tokens + spent, posts=posts)
        _outcome(run.id, state)
        if draft is None:
            _note(f"to carry on from where it stopped: quantic-agent --resume {run.id}")

    try:
        async with asyncio.timeout(args.timeout or None):
            if run.phase is store.Phase.RESEARCH:
                # Only the calendar: code looks its companies up (weekahead.look_ups).
                await _research_phase(
                    client, db, run, gathered, args, pace, options, "", tools=[DIVIDEND_CALENDAR]
                )
                if not gathered.has_data:
                    _warn("research gathered no data (no tool call succeeded); nothing to write")
                    finish(store.State.NO_DATA, "research gathered no data")
                    return EXIT_NO_DATA
                # Checked before code's own calls: a run that has to go back
                # to research would replay them to the model on --resume.
                if not weekahead.listed(week, gathered.calls):
                    _warn(f"no company goes ex-dividend from {week.start} to {week.end}")
                    finish(store.State.NO_DATA, "no company goes ex-dividend that week")
                    return EXIT_NO_DATA
                await _look_up(db, run, gathered, week, args, pace)
            data = weekahead.gather(week, gathered.calls)
            if run.phase is store.Phase.RESEARCH:
                db.checkpoint(run.id, store.Phase.WRITE, gathered.tokens, gathered.exhausted)
            # Built by code from the tool results, so this finds nothing
            # unless that code is wrong. It is the check the format exists
            # for (docs/rendering.md), and it runs on what is published.
            unsourced = provenance.check_data(
                weekahead.data_block(data),
                _manifest(gathered.calls),
                percentages=weekahead.PERCENTAGES,
            )
            if unsourced:
                raise provenance.ProvenanceError(
                    f"data no tool returned: {', '.join(map(str, unsourced))}"
                )
            written = await weekahead.write(client, week, data, options=options)
            spent += written.tokens
            _note(f"prose written in {written.attempts} attempt(s)", attempts=written.attempts)
            translations: list[weekahead.Translation] = []
            if not written.findings:
                for locale in weekahead.TRANSLATED:
                    translations.append(
                        await weekahead.translate(client, written.prose, locale, options=options)
                    )
                    spent += translations[-1].tokens
    except asyncio.CancelledError:
        finish(store.State.INTERRUPTED)
        raise
    except TimeoutError:
        finish(store.State.FAILED, f"gave up after {args.timeout:g}s")
        return _gave_up(args.timeout)
    except weekahead.NotProseError as err:
        spent += err.tokens
        finish(store.State.FAILED, str(err))
        _error(str(err))
        return EXIT_FAILED
    except weekahead.IncompleteError as err:
        finish(store.State.FAILED, str(err))
        _error(f"research didn't gather the whole week: {err}")
        return EXIT_FAILED
    except provenance.ProvenanceError as err:
        finish(store.State.FAILED, str(err))
        _error(str(err))
        return EXIT_FAILED
    except (llm.LLMError, quantic.ToolServerError) as err:
        finish(store.State.FAILED, str(err))
        return _fail(err, args)

    block = weekahead.data_yaml(data)
    english = weekahead.render(week, run.id, weekahead.SOURCE, block, written.prose)
    if show:  # not under the timer: the files are the post, not the journal
        print(english)
    if written.findings:
        _error(
            f"after {written.attempts} attempts the prose still has figures or wording it "
            "can't use: nothing written"
        )
        for finding in written.findings:
            print(f"  {finding}", file=sys.stderr)
        draft = store.Draft(content=english, truncated=False, findings=written.findings)
        finish(store.State.UNVERIFIED, draft=draft)
        return EXIT_UNVERIFIED
    problems = weekahead.check_file(english, weekahead.SOURCE, data, written.prose)
    if problems:
        finish(store.State.FAILED, "; ".join(problems))
        _error(f"the English file: {'; '.join(problems)}")
        return EXIT_FAILED

    posts = [store.Post(weekahead.SOURCE, True, english)]
    for t in translations:
        if t.prose is None:
            posts.append(store.Post(t.locale, False, t.raw, t.problems))
            continue
        content = weekahead.render(week, run.id, t.locale, block, t.prose)
        problems = t.problems + weekahead.check_file(content, t.locale, data, t.prose)
        posts.append(store.Post(t.locale, not problems, content, problems))
    draft = store.Draft(content=english, truncated=False, findings=[])
    finish(store.State.ANSWERED, draft=draft, posts=posts)

    # Recorded first, then written: a file on disk always has its run.
    folder = args.out / week.path
    try:
        _save_post(folder, posts)
    except OSError as err:
        _error(f"writing {folder}: {err}")
        return EXIT_FAILED
    for post in posts:
        if post.ready:
            _note(f"{post.locale}: {folder / (post.locale + '.md')}", locale=post.locale)
        else:
            _warn(f"{post.locale}: held: {'; '.join(post.problems)}", locale=post.locale)
    return EXIT_OK if all(p.ready for p in posts) else EXIT_HELD


def _save_post(folder: Path, posts: Sequence[store.Post]) -> None:
    """Writes each ready locale's file into folder. A held locale's file is
    removed, if an earlier run left one: it would be another run's post."""
    folder.mkdir(parents=True, exist_ok=True)
    for post in posts:
        path = folder / f"{post.locale}.md"
        if post.ready:
            path.write_text(post.content, encoding="utf-8")
        else:
            path.unlink(missing_ok=True)


def default_key_path() -> Path:
    """Where the GitHub App's private key lives by default: configuration,
    by the XDG convention, readable by its owner alone."""
    config = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config) / "quantic-agent" / "github-app.pem"


class SettingsError(Exception):
    """A setting --pr or --sync needs is missing or unsafe."""


def github_client(repo: str) -> github.Client:
    """A client for repo, as the App. Its ID comes from
    $QUANTIC_AGENT_GITHUB_APP_ID, its private key from the file named by
    $QUANTIC_AGENT_GITHUB_KEY (default: default_key_path()). A key anyone but
    its owner can read is refused, as ssh refuses one."""
    if not repo:
        raise SettingsError("no repository: give --repo OWNER/NAME or set QUANTIC_AGENT_REPO")
    app_id = os.environ.get("QUANTIC_AGENT_GITHUB_APP_ID", "")
    if not app_id:
        raise SettingsError("no GitHub App: set QUANTIC_AGENT_GITHUB_APP_ID (runbook §8b)")
    path = Path(os.environ.get("QUANTIC_AGENT_GITHUB_KEY") or default_key_path())
    try:
        if path.stat().st_mode & 0o077:
            raise SettingsError(f"{path} is readable by others: chmod 600 {path}")
        key = path.read_text()
    except OSError as err:
        raise SettingsError(f"the GitHub App's private key: {err}") from err
    return github.Client(
        repo, app_id, key, base_url=os.environ.get("QUANTIC_AGENT_GITHUB_API") or github.API_URL
    )


async def _github_task(args: argparse.Namespace) -> int:
    """--pr or --sync: the store and GitHub, no model."""
    cancel_on_sigterm()
    with store.Store(args.db) as db:
        if args.pr is not None:
            return await _with_github(args, _open_pr(db, args, args.pr))
        return await _with_github(args, _sync(db, args))


async def _with_github(args: argparse.Namespace, step: Coroutine[Any, Any, int]) -> int:
    """Runs a step that talks to GitHub, within --timeout, and turns what
    can go wrong into an exit status."""
    try:
        async with asyncio.timeout(args.timeout or None):
            return await step
    except SettingsError as err:
        _error(str(err))
        return EXIT_FAILED
    except TimeoutError:
        return _gave_up(args.timeout)
    except github.UnavailableError as err:
        _error(f"GitHub didn't answer: {err}")
        return EXIT_UNAVAILABLE
    except github.GitHubError as err:
        _error(str(err))
        return EXIT_FAILED


async def _open_pr(db: store.Store, args: argparse.Namespace, run_id: int) -> int:
    """Opens a pull request with a Week Ahead run's ready files. One per run,
    and one open at a time per week: a second for the same week waits until
    the first is merged or closed, and --sync has seen it."""
    try:
        run = db.run(run_id)
    except store.NotFoundError:
        _error(f"there is no run {run_id}")
        return EXIT_FAILED
    if run.pull_request is not None:
        _error(f"run {run.id} already has a pull request: {run.pull_request.url}")
        return EXIT_FAILED
    try:
        proposal = publish.proposal(run, args.repo_path)
    except publish.NotPublishableError as err:
        _error(str(err))
        return EXIT_FAILED
    for other in db.open_pull_requests(proposal.period):
        _error(
            f"{proposal.period} already has an open pull request, {other.url} (run "
            f"{other.run_id}). Merge or close it, then: quantic-agent --sync"
        )
        return EXIT_FAILED
    async with github_client(args.repo) as gh:
        pr = await gh.open_pull_request(
            proposal.branch,
            proposal.files,
            message=proposal.message,
            title=proposal.title,
            body=proposal.body,
        )
    db.record_pull_request(
        run.id,
        store.PullRequest(
            args.repo, pr.number, pr.html_url, proposal.branch, proposal.period, "open"
        ),
    )
    print(pr.html_url)
    _note(
        f"run {run.id}: pull request #{pr.number}, {len(proposal.files)} file(s), for review",
        run=run.id,
        pull_request=pr.html_url,
    )
    return EXIT_OK


async def _sync(db: store.Store, args: argparse.Namespace) -> int:
    """Looks at every pull request last seen open and records what became of
    it. A merge approves its run and a close rejects it, which is the accept
    rate of design open question 3."""
    waiting = db.open_pull_requests()
    issues = db.open_issues()
    if not waiting and not issues and not db.unread_merges() and not db.unread_closed_issues():
        print("no open pull requests or issues")
        return EXIT_OK
    clients: dict[str, github.Client] = {}

    def client(repo: str) -> github.Client:
        if repo not in clients:
            clients[repo] = github_client(repo)
        return clients[repo]

    try:
        for pr in waiting:
            now = await client(pr.repo).pull_request(pr.number)
            if now.state == "open":
                print(f"run {pr.run_id}: {pr.url} still open")
                continue
            db.decide_pull_request(pr.run_id, now.merged)
            outcome = "merged: approved" if now.merged else "closed: rejected"
            print(f"run {pr.run_id}: {pr.url} {outcome}")
        # Merged just now, or before this version could read them.
        for pr in db.unread_merges():
            await _read_corrections(db, client(pr.repo), pr, args.repo_path)
        for issue in issues:
            await _read_ticks(db, client(issue.repo), issue)
        # Closed just now, or before this version read comments.
        for issue in db.unread_closed_issues():
            await _read_comments(db, client(issue.repo), issue, closed=True)
    finally:
        for gh in clients.values():
            await gh.aclose()
    return EXIT_OK


async def _read_ticks(db: store.Store, gh: github.Client, issue: store.Issue) -> None:
    """Records which versions in a daily issue are ticked as posted, and
    whether it was closed (milestone 16)."""
    now = await gh.issue(issue.number)
    for p in db.record_ticks(issue.run_id, daily.ticks(now.body or "")):
        print(f"run {issue.run_id}: {p.symbol} version {p.version} posted")
    if now.state == "closed":
        db.close_issue(issue.run_id)
        print(f"run {issue.run_id}: {issue.url} closed")
    else:
        await _read_comments(db, gh, issue, closed=False)
        print(f"run {issue.run_id}: {issue.url} still open")


async def _read_comments(
    db: store.Store, gh: github.Client, issue: store.Issue, *, closed: bool
) -> None:
    """Records what a daily issue's comments say was posted, and the review
    (milestone 18). A comment that starts as a post's but isn't in the form
    is named, not recorded; so is one naming a version the issue didn't
    propose."""
    proposed = {(p.symbol, p.version) for p in db.run(issue.run_id).proposals if p.ready}
    kept: list[store.IssueComment] = []
    for c in await gh.issue_comments(issue.number):
        try:
            found = daily.read_comment(c.body)
        except daily.NotRead as err:
            print(f"run {issue.run_id}: comment not read, {err}: {c.html_url}")
            continue
        if found is None:
            continue
        if found.version is not None and (found.symbol, found.version) not in proposed:
            print(
                f"run {issue.run_id}: comment not read, the issue has no {found.symbol} "
                f"version {found.version}: {c.html_url}"
            )
            continue
        kept.append(
            store.IssueComment(
                c.id, c.html_url, found.kind, found.text, c.updated_at, found.symbol, found.version
            )
        )
    for c in db.record_comments(issue.run_id, kept, closed=closed):
        what = "the review" if c.kind == "review" else f"posted {c.symbol}"
        if c.version is not None:
            what += f" from version {c.version}"
        elif c.kind == "posted":
            what += ", written from scratch"
        print(f"run {issue.run_id}: {what}, read: {c.url}")


async def _read_corrections(
    db: store.Store, gh: github.Client, pr: store.PullRequest, repo_path: str
) -> None:
    """Reads a merged post's files from its merge commit and records what
    the reviewer changed in each, section by section (milestone 14)."""
    merge = (await gh.pull_request(pr.number)).merge_commit_sha
    if merge is None:
        raise github.GitHubError(f"{pr.url} is merged but GitHub names no merge commit")
    run = db.run(pr.run_id)
    found: list[store.Correction] = []
    for post, path in publish.locations(run, repo_path):
        found += corrections.compare(post.locale, post.content, await gh.file(path, merge))
    db.record_corrections(run.id, merge, found)
    if not found:
        print(f"run {run.id}: published as written")
        return
    changed = dict.fromkeys(c.locale for c in found)
    where = ", ".join(
        f"{locale} ({', '.join(c.section for c in found if c.locale == locale)})"
        for locale in changed
    )
    print(f"run {run.id}: corrected before merging: {where}")


# ---- the scheduled job --------------------------------------------------------


async def _weekly(args: argparse.Namespace) -> int:
    """What the systemd timer runs every Sunday (docs/target-machine.md §8c),
    and safe to run again at any time: it never writes a second post for a
    week (design open question 4).

    First, the verdicts on earlier pull requests (--sync). Then next week's
    post: written already, it is left alone; stopped or failed, its run is
    resumed; not started, a run starts. Writing needs the GPU, so it is the
    only step that checks it, and steps aside with exit 3 when it's in use.
    Last, an answered post with no pull request gets one. Without a GitHub
    App configured, the post stays in --out.
    """
    cancel_on_sigterm()
    publishing = bool(args.repo) and bool(os.environ.get("QUANTIC_AGENT_GITHUB_APP_ID"))
    with store.Store(args.db) as db:
        if publishing:
            await _with_github(args, _sync(db, args))
        else:
            _warn(
                "no GitHub App configured (QUANTIC_AGENT_REPO, QUANTIC_AGENT_GITHUB_APP_ID): "
                "the post stays in --out"
            )
        week = weekahead.week_after(today())
        run = _this_week(db, week)
        status = EXIT_OK
        if run is not None and run.pull_request is not None:
            _note(
                f"run {run.id}, {week.period}'s, has its pull request: {run.pull_request.url}",
                run=run.id,
                period=week.period,
            )
            return EXIT_OK
        if run is not None and run.state is store.State.RUNNING:
            _error(
                f"run {run.id}, {week.period}'s, is still running, or was killed without "
                "a chance to record it; nothing started",
                run=run.id,
                period=week.period,
            )
            return EXIT_FAILED
        if run is not None and run.state is store.State.UNVERIFIED:
            _warn(
                f"run {run.id}, {week.period}'s, kept figures in its prose and wasn't "
                "published; write it again with --week-ahead",
                run=run.id,
                period=week.period,
            )
            return EXIT_UNVERIFIED
        if run is None or run.state in store.RESUMABLE:
            if _gpu_busy(args):
                return EXIT_UNAVAILABLE
            status = await _write_week(db, args, run)
            run = _this_week(db, week)
        if run is None or run.state is not store.State.ANSWERED:
            return status
        if publishing:
            opened = await _with_github(args, _open_pr(db, args, run.id))
            status = status or opened
        else:
            _note(f"run {run.id}, {week.period}'s, is written", run=run.id, period=week.period)
        return status


def _this_week(db: store.Store, week: weekahead.Week) -> store.Run | None:
    """The Week Ahead run that stands for week, newest first among: the runs
    with a pull request (a week reviewed is done, whatever the verdict), the
    merged one first, then an open one, then a closed one; then the answered
    runs; then any. A run's week is its post's (weekahead.week_of). The last
    fifty runs are plenty: one a week, and the odd retry."""
    runs = [
        db.run(r.id) for r in db.runs(limit=50, kind=weekahead.KIND) if weekahead.week_of(r) == week
    ]
    # sorted() is stable: within each state, the newest stays first.
    rank = {"merged": 0, "open": 1, "closed": 2}
    reviewed = sorted(
        (r for r in runs if r.pull_request is not None),
        key=lambda r: rank.get(r.pull_request.state if r.pull_request else "", 3),
    )
    answered = [r for r in runs if r.state is store.State.ANSWERED]
    return next(iter(reviewed or answered or runs), None)


async def _write_week(db: store.Store, args: argparse.Namespace, run: store.Run | None) -> int:
    """Writes the week's post: run resumed if given, else a new run."""
    if run is not None:
        try:
            run = db.resume(run.id)
        except store.NotResumableError as err:
            _error(str(err))
            return EXIT_FAILED
        _note(f"resuming run {run.id} in its {run.phase} phase", run=run.id, phase=run.phase)
    async with _client(args, run.model if run else args.model) as client:
        return await _week_ahead(client, db, args, _pace(), run=run, show=False)


async def _daily(args: argparse.Namespace) -> int:
    """What the weekday timer runs (docs/target-machine.md §8d), and safe to
    run again at any time: it never drafts a second batch for a day.

    First, what was posted from earlier issues (--sync). Then today's posts:
    drafted already, they are left alone, whatever came of them; stopped or
    failed, a new run drafts them, since a day's data is cheap to fetch
    again. Drafting needs the GPU, so it is the only step that checks it,
    and steps aside with exit 3 when it's in use. Last, drafted posts with
    no issue get one. Without a GitHub App configured, the issue's text is
    printed instead.
    """
    cancel_on_sigterm()
    publishing = bool(args.repo) and bool(os.environ.get("QUANTIC_AGENT_GITHUB_APP_ID"))
    day = today()
    with store.Store(args.db) as db:
        if publishing:
            await _with_github(args, _sync(db, args))
        else:
            _warn(
                "no GitHub App configured (QUANTIC_AGENT_REPO, QUANTIC_AGENT_GITHUB_APP_ID): "
                "the posts are printed, not opened as an issue"
            )
        run = _todays(db, day)
        if run is not None and run.issue is not None:
            _note(f"run {run.id}, {day}'s posts, has its issue: {run.issue.url}", run=run.id)
            return EXIT_OK
        if run is not None and run.state is store.State.RUNNING:
            _error(
                f"run {run.id}, {day}'s posts, is still running, or was killed without a "
                "chance to record it; nothing started",
                run=run.id,
            )
            return EXIT_FAILED
        if run is not None and run.state is store.State.NO_DATA:
            _note(f"run {run.id}: nothing to post about on {day}", run=run.id)
            return EXIT_NO_DATA
        if run is not None and run.state is store.State.UNVERIFIED:
            _warn(f"run {run.id}: no version passed its checks on {day}", run=run.id)
            return EXIT_UNVERIFIED
        status = EXIT_OK
        if run is None or run.state is not store.State.ANSWERED:
            if _gpu_busy(args):
                return EXIT_UNAVAILABLE
            status = await _draft_posts(db, args, day)
            run = _todays(db, day)
            if run is None or run.state is not store.State.ANSWERED:
                return status
        if publishing:
            opened = await _with_github(args, _open_issue(db, args, run.id))
            return status or opened
        if run.draft is not None:
            print(run.draft.content)
        return status


def _todays(db: store.Store, day: date) -> store.Run | None:
    """The daily run that stands for day: the newest answered one started
    that day, else the newest one. A day's runs are a few at most."""
    runs = [
        db.run(r.id)
        for r in db.runs(limit=20, kind=daily.KIND)
        if r.started_at.astimezone().date() == day
    ]
    answered = [r for r in runs if r.state is store.State.ANSWERED]
    return next(iter(answered or runs), None)


async def _draft_posts(db: store.Store, args: argparse.Namespace, day: date) -> int:
    """Drafts day's posts in a new run (daily): the data gathered and the
    companies chosen and looked up by code, each call recorded; the facts
    checked against the calls; then each company's versions written and
    checked. Recorded with the run: every version, proposed or held, and the
    issue's text as its draft."""
    async with _client(args, args.model) as client:
        run_id = db.start_run(daily.KIND, f"X posts for {day.isoformat()}", client.model)
        calls: list[agent.Call] = []
        spent = 0

        def record(call: agent.Call) -> None:
            db.record_call(run_id, len(calls), call)
            calls.append(call)
            _trace(call, "")

        def finish(
            state: store.State,
            error: str | None = None,
            draft: store.Draft | None = None,
            proposals: Sequence[store.Proposal] = (),
        ) -> None:
            shown = {w.facts.symbol: w.examples for w in written if w.examples}
            db.finish(
                run_id,
                state,
                error,
                draft,
                tokens=spent,
                proposals=proposals,
                examples=shown,
            )
            _outcome(run_id, state)

        options = llm.Options(num_ctx=args.num_ctx)
        written: list[daily.Written] = []
        try:
            async with asyncio.timeout(args.timeout or None):
                async with quantic.Server(args.mcp, on_retry=_on_retry(""), pace=_pace()) as server:
                    await daily.gather(server, record)
                    # From the day being drafted, at local midnight: not the clock.
                    start = day - timedelta(days=daily.REPEAT_DAYS)
                    since = datetime.combine(start, datetime.min.time()).astimezone()
                    chosen = daily.candidates(calls, day, db.proposed_since(since))
                    accepted, rejected = await daily.look_up(server, chosen, record)
                if not accepted:
                    _warn(f"no company to post about on {day}")
                    finish(store.State.NO_DATA, "no company to post about")
                    return EXIT_NO_DATA
                found = [daily.facts(candidate, stock, day) for candidate, stock in accepted]
                # Copied by code from the tool results, so this finds nothing
                # unless that code is wrong.
                unsourced = [
                    f"{f.symbol}: {d}"
                    for f in found
                    for d in provenance.check_data(f.copied, _manifest(calls))
                ]
                if unsourced:
                    raise provenance.ProvenanceError(
                        f"data no tool returned: {', '.join(unsourced)}"
                    )
                posted = db.posted_texts()
                for f in found:
                    shown = daily.pick_examples(posted, f)
                    w = await daily.write(client, f, day, options=options, examples=shown)
                    spent += w.tokens
                    written.append(w)
                    _note(
                        f"{f.symbol}: {len(w.ready)} version(s) proposed in {w.attempts} "
                        "attempt(s)",
                        symbol=f.symbol,
                        proposed=len(w.ready),
                    )
        except asyncio.CancelledError:
            finish(store.State.INTERRUPTED)
            raise
        except TimeoutError:
            finish(store.State.FAILED, f"gave up after {args.timeout:g}s")
            return _gave_up(args.timeout)
        except daily.NotPostsError as err:
            spent += err.tokens
            finish(store.State.FAILED, str(err))
            _error(str(err))
            return EXIT_FAILED
        except (daily.IncompleteError, provenance.ProvenanceError) as err:
            finish(store.State.FAILED, str(err))
            _error(str(err))
            return EXIT_FAILED
        except (llm.LLMError, quantic.ToolServerError) as err:
            finish(store.State.FAILED, str(err))
            return _fail(err, args)
    proposals = [
        store.Proposal(
            w.facts.symbol, w.facts.angle.value, i, v.text, w.facts.as_json(), v.problems
        )
        for w in written
        for i, v in enumerate(w.versions, 1)
    ]
    body = daily.issue_body(day, run_id, written, rejected)
    draft = store.Draft(content=body, truncated=False, findings=[])
    if not any(w.ready for w in written):
        finish(store.State.UNVERIFIED, draft=draft, proposals=proposals)
        return EXIT_UNVERIFIED
    finish(store.State.ANSWERED, draft=draft, proposals=proposals)
    return EXIT_OK


async def _open_issue(db: store.Store, args: argparse.Namespace, run_id: int) -> int:
    """Opens the issue with a daily run's proposed posts, for the author."""
    run = db.run(run_id)
    if run.issue is not None:
        _error(f"run {run.id} already has an issue: {run.issue.url}")
        return EXIT_FAILED
    if run.draft is None:
        _error(f"run {run.id} has no posts")
        return EXIT_FAILED
    day = run.started_at.astimezone().date()
    async with github_client(args.repo) as gh:
        opened = await gh.open_issue(daily.title(day), run.draft.content)
    db.record_issue(run.id, store.Issue(args.repo, opened.number, opened.html_url, "open"))
    print(opened.html_url)
    _note(f"run {run.id}: issue #{opened.number}, for review", run=run.id, issue=opened.html_url)
    return EXIT_OK


def _gpu_busy(args: argparse.Namespace) -> bool:
    """Whether other programs hold more of the GPU than --gpu-max-others."""
    found = gpu.usage()
    if found is None:
        _note("no answer from nvidia-smi: no GPU to share, as far as the agent can tell")
        return False
    values = {"others_mib": found.others, "total_mib": found.total, "ollama_mib": found.ollama}
    if found.others > args.gpu_max_others:
        _warn(
            f"the GPU is in use: other programs hold {found.others} MiB of {found.total}, "
            f"more than {args.gpu_max_others}; try again later",
            **values,
        )
        return True
    _note(f"the GPU is free enough: other programs hold {found.others} MiB", **values)
    return False


def _manifest(calls: Sequence[agent.Call]) -> provenance.Manifest:
    """The successful calls' results, indexed: failed calls aren't data."""
    return provenance.Manifest(provenance.Record(c.tool, c.result) for c in calls if not c.failed)


def _check_figures(
    run: store.Run, text: str, calls: Sequence[agent.Call]
) -> list[provenance.Finding]:
    """Every figure in text that the successful calls' results don't account
    for (design N1). Failed calls aren't data: an error message is not a
    source. The run's question and the date it started count as sources:
    repeating the question's "six months", or the date the writer was told is
    today, invents nothing."""
    manifest = _manifest(calls)
    manifest.add_text("question", run.input)
    manifest.add_text("today", run.started_at.astimezone().date().isoformat())
    return provenance.check_prose(text, manifest)


def _report_findings(findings: Sequence[provenance.Finding], out: TextIO, label: str = "") -> None:
    print(
        f"quantic-agent: {label}{len(findings)} figure(s) in the answer came from no tool result:",
        file=out,
    )
    for finding in findings:
        print(f"  {finding}", file=out)


def _show_runs(db: store.Store) -> int:
    """The most recent runs, newest first."""
    rows = [("RUN", "STARTED", "STATE", "PHASE", "CALLS", "TOKENS", "QUESTION")]
    for run in db.runs(20):
        started = run.started_at.astimezone().strftime("%Y-%m-%d %H:%M")
        rows.append(
            (
                str(run.id),
                started,
                run.state,
                run.phase,
                str(run.call_count),
                str(run.tokens),
                _shorten(run.input, 60),
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True)).rstrip())
    return EXIT_OK


def _show_run(db: store.Store, run_id: int) -> int:
    """One run, and its answer re-checked against the tool results it was
    given, as stored: the audit log answering "where did this come from?"
    after the fact (design N3)."""
    try:
        run = db.run(run_id)
    except store.NotFoundError:
        _error(f"there is no run {run_id}")
        return EXIT_FAILED
    started = run.started_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    print(f"run {run.id} · {run.state} · {run.model} · {started}")
    print(f"question: {run.input}")
    print(f"phase: {run.phase} · {run.tokens} tokens")
    if run.review is not None:
        note = f": {run.review.note}" if run.review.note else ""
        print(f"review: {run.review.verdict}{note}")
    if run.examples:
        shown = ", ".join(f"run {r} ({score:.3f})" for r, score in run.examples)
        print(f"examples shown to its writer: {shown}")
    if run.exhausted is not None:
        print(f"research stopped early: its {run.exhausted} budget ran out")
    if run.error:
        print(f"error: {run.error}")
    for i, call in enumerate(run.calls):
        outcome = call.result if call.failed else f"{len(call.result)} bytes"
        print(f"call {i}: {call.tool} {json.dumps(call.arguments)} → {outcome}")
    if run.kind == weekahead.KIND:
        return _show_post(run)
    if run.kind == daily.KIND:
        return _show_daily(run)
    if run.draft is None:
        return EXIT_OK
    print(f"\n{run.draft.content}\n")
    findings = _check_figures(run, run.draft.content, run.calls)
    if not findings:
        print("provenance, re-checked now: every figure traces to a stored tool result")
        return EXIT_OK
    _report_findings(findings, sys.stdout)
    return EXIT_UNVERIFIED


def _show_post(run: store.Run) -> int:
    """A Week Ahead run's post: each locale's status, the English file, and
    its provenance re-checked: the data against the stored tool results, and
    the prose for figures, which it must not have."""
    if run.pull_request is not None:
        print(f"pull request: {run.pull_request.url} ({run.pull_request.state})")
    _show_corrections(run)
    for post in run.posts:
        print(f"post {post.locale}: {'ready' if post.ready else 'held'}", end="")
        print(f": {'; '.join(post.problems)}" if post.problems else "")
    if run.draft is None:
        return EXIT_OK
    print(f"\n{run.draft.content}")
    try:
        front, sections = weekahead.read_back(run.draft.content, weekahead.SOURCE)
    except ValueError as err:
        print(f"the file doesn't read back: {err}")
        return EXIT_UNVERIFIED
    unsourced = provenance.check_data(
        front.get("data"), _manifest(run.calls), percentages=weekahead.PERCENTAGES
    )
    text = "\n\n".join(sections.values())
    figures = provenance.no_figures(text)
    data: dict[str, list[dict[str, Any]]] = front.get("data") or {}
    named = [row["name"] for rows in data.values() for row in rows if "name" in row]
    phrases = wording.check(text, names=named)
    if not unsourced and not figures and not phrases:
        print(
            "provenance, re-checked now: every value in the data traces to a stored tool "
            "result, and the prose has no figures and no wording a rule names"
        )
        return EXIT_OK
    for finding in unsourced:
        print(f"no tool returned: {finding}")
    for figure in figures:
        print(f"a figure in the prose: {figure}")
    for phrase in phrases:
        print(f"wording the post can't use: {phrase}")
    return EXIT_UNVERIFIED


def _show_daily(run: store.Run) -> int:
    """A daily run's posts: its issue, each version and whether it was
    proposed and posted, the issue's text, and each proposed version
    re-checked: its facts' copied values against the stored tool results,
    and its text against its facts, as on the day it was written."""
    if run.issue is not None:
        print(f"issue: {run.issue.url} ({run.issue.state})")
    day = run.started_at.astimezone().date()
    found: list[str] = []
    manifest = _manifest(run.calls)
    for symbol, shown in run.post_examples.items():
        examples = ", ".join(
            f"run {e.run_id} {e.symbol}{' (edited)' if e.drafted is not None else ''}"
            for e in shown
        )
        print(f"{symbol} was shown: {examples}")
    for p in run.proposals:
        posted = f" · posted {p.posted_at:%Y-%m-%d}" if p.posted_at else ""
        print(f"{p.symbol} version {p.version}: {'proposed' if p.ready else 'held'}{posted}")
        if not p.ready:
            continue
        facts = daily.Facts.from_json(p.facts)
        found += [
            f"{p.symbol}: no tool returned {d}"
            for d in provenance.check_data(facts.copied, manifest)
        ]
        found += [
            f"{p.symbol} version {p.version}: {x}" for x in daily.check_version(p.text, facts, day)
        ]
    _show_comments(run)
    if run.draft is not None:
        print(f"\n{run.draft.content}")
    if not run.proposals:
        return EXIT_OK
    if not found:
        print(
            "provenance, re-checked now: every copied value traces to a stored tool result, "
            "and every proposed version passes its checks"
        )
        return EXIT_OK
    for line in dict.fromkeys(found):
        print(line)
    return EXIT_UNVERIFIED


def _show_comments(run: store.Run) -> None:
    """What the author posted, read from the issue's comments: a word diff
    against the version it started from, as the issue showed it (text and
    link), or whole when written from scratch; and the review, whole."""
    versions = {(p.symbol, p.version): p for p in run.proposals}
    for c in run.comments:
        if c.kind == "review":
            print(f"\nthe review ({c.commented_at:%Y-%m-%d}, {c.url}):\n{c.text}")
            continue
        start = versions.get((c.symbol or "", c.version or 0))
        if start is None:
            print(f"\nposted {c.symbol}, written from scratch ({c.url}):\n{c.text}")
            continue
        shown = f"{start.text}\n\n{daily.Facts.from_json(start.facts).link}"
        print(
            f"\nposted {c.symbol} from version {c.version} ({c.url}):\n"
            f"{corrections.word_diff(shown, c.text)}"
        )


def _show_corrections(run: store.Run) -> None:
    """What the reviewer changed before merging, as a word diff: what the
    agent wrote, [-removed-] and {+added+}."""
    pr = run.pull_request
    if pr is None or pr.merge_commit is None:
        return
    if not run.corrections:
        print(f"published as written (read at {pr.merge_commit[:7]})")
        return
    print(f"corrected before merging (read at {pr.merge_commit[:7]}):")
    for c in run.corrections:
        if c.published is None:
            print(f"  {c.locale}: left out")
        elif c.section in ("file", "data", "frontmatter"):
            print(f"  {c.locale} {c.section}: changed")
        else:
            print(f"  {c.locale} {c.section}: {corrections.word_diff(c.drafted, c.published)}")


def _shorten(text: str, n: int) -> str:
    text = text.replace("\n", " ")
    return text if len(text) <= n else text[: n - 1] + "…"


def _trace(call: agent.Call, label: str = "") -> None:
    """One line per tool call on stderr: what was asked, and what came back."""
    outcome = call.result if call.failed else f"{len(call.result)} bytes"
    ms = round(call.duration.total_seconds() * 1000)
    line = f"{label}tool {call.tool} {json.dumps(call.arguments)} → {outcome} ({ms}ms)"
    values = logs.fields(bare=True, tool=call.tool, ms=ms, bytes=len(call.result))
    if call.failed:
        logs.LOGGER.warning(line, extra=values)
    else:
        logs.LOGGER.info(line, extra=values)


async def _ask(client: llm.Client, prompt: str) -> int:
    # Thinking is suppressed: the agent wants the answer, and a reasoning
    # trace is text nothing downstream is allowed to publish.
    resp = await client.generate(prompt, think=False)
    print(resp.response)
    # The run line goes to stderr so that stdout stays pipeable.
    note = " · truncated: hit the token limit" if resp.truncated else ""
    ms = round(resp.eval_duration.total_seconds() * 1000)
    logs.LOGGER.info(
        f"{resp.model} · {resp.eval_count} tokens · {ms}ms{note}",
        extra=logs.fields(bare=True, model=resp.model, tokens=resp.eval_count, ms=ms),
    )
    return EXIT_OK


def short_count(n: int) -> str:
    """A context length the way model cards write it: 262144 as 256K."""
    if n >= 1024 * 1024:
        return f"{n // (1024 * 1024)}M"
    if n >= 1024:
        return f"{n // 1024}K"
    return str(n)
