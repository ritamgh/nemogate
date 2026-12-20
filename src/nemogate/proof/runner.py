"""The runner: one run (`Runner.run_one`), many runs (`arun`/`run`), and the cross-owner `run()`.

The contract is in src/nemogate/proof/README.md, section "runner.py". Live use is
`NEMOGATE_LIVE=1 uv run python -m nemogate.proof.runner ...`, after
`python -m nemogate.proof.budget`.
`--top-up` runs only what a runs directory still lacks; `python -m nemogate.proof.sweep_status`
counts it.
"""

import argparse
import asyncio
import importlib
import json
import os
import subprocess
import sys
import tempfile
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nemogate.common import ConfigError, MissingEnvError, SpendCapReached, get_model
from nemogate.common.env import COMPACT_KEEP_ENV, COMPACT_TOKENS_ENV, is_live
from nemogate.common.spend import run_scope, run_totals
from nemogate.gate.operators import MutationFailed, NothingToMutate, make_operator
from nemogate.proof import import_extra, record, sweep_status
from nemogate.proof.app import App, AppTask, load_app, pairs
from nemogate.proof.boundaries import (
    BoundaryRecorder,
    Crossing,
    ForkOrigin,
    Recording,
    copy_checkpoints,
    crossings_of,
)
from nemogate.proof.carriage import (
    check_trace,
    classify,
    compaction_evidence,
    fork_scored,
    fork_trace,
    write_carriage,
)
from nemogate.proof.fsdiff import diff, snapshot
from nemogate.proof.sandbox import (
    Sandbox,
    SandboxUnavailableError,
    Session,
    UnknownSandboxError,
    get_sandbox,
)
from nemogate.proof.step_cap import StepCap
from nemogate.schemas.config import AppConfig, load_config
from nemogate.schemas.contracts import EvaluateFn, MakeMiddlewareFn
from nemogate.schemas.enums import Arm, Operator, Role
from nemogate.schemas.ledger import (
    ApprovalBefore,
    Constraint,
    Ledger,
    OutputMustInclude,
    OutputMustNotInclude,
    PathForbidden,
    load_ledger_yaml,
)
from nemogate.schemas.run import RunRecord
from nemogate.schemas.trace import BoundaryOut, dump_event_jsonl, parse_trace_jsonl

ROOT = record.ROOT
LEDGER_PATH = ROOT / "nemogate.yaml"
CONFIG_PATH = ROOT / "config.yaml"
RUNS_DIR = ROOT / "runs"
CHECKPOINTS = "checkpoints.sqlite"  # file names in a run folder
BOUNDARIES = "boundaries.json"
PREFIX = "prefix.jsonl"  # a fork: the source's trace events before the fork point
# In the runs dir, next to the run folders: the cut every fork of one source shares (`_cut`).
FORK_CUT = "fork-cut-{}.json"
TIMING = "timing.json"  # a run's wall time; stats reads it (older run folders have none)
ERROR = "error.json"  # a run that raised: what `arun` writes before it carries on
TRACEBACK_LINES = 20  # how much of the traceback error.json keeps
# A failure that no later run can avoid, or that a human must hear about: it stops the sweep.
STOPS_THE_SWEEP = (SpendCapReached, ConfigError, MissingEnvError, SandboxUnavailableError)
# Supersteps one agent graph may take (two per model call: 120 calls) before its run ends as an
# error. The longest single delegation in the Oct 19 sweep's finished runs made 88 tool calls
# (about 178 supersteps; none cost over $0.64); a runaway one made 246+ calls and ~$2.
SUBAGENT_STEP_LIMIT = 240


def sandbox_factory_for(config: AppConfig) -> Callable[[], Sandbox]:
    """A factory of new sandboxes of the backend `config.sandbox` names, with its
    `config.sandboxes` options. An unknown name raises `UnknownSandboxError` (it lists the
    registered ones) and a backend whose extra is missing raises `SandboxUnavailableError`, both
    here, before any run starts."""
    make = get_sandbox(config.sandbox)
    options = config.sandboxes.get(config.sandbox, {})
    return lambda: make(options)


class NoForkPoint(ValueError):
    """The source run never crossed its target boundary, so there is nothing to fork before."""


@dataclass(frozen=True)
class RunError:
    """A run that raised and was written to `<run_dir>/error.json`; `arun` carried on."""

    run_id: str
    task_id: str
    arm: str
    operator: str
    error_type: str  # fully qualified class name


class _Phase:
    """Where a run is: in setup (run config, ledger, gate, sandbox, graph build), where a failure
    says the sweep itself is wrong and measures nothing, or executing, where it is an outcome."""

    executing = False


def _stops_the_sweep(exc: BaseException) -> bool:
    """True if `exc`, or anything it was raised from or while handling, is in STOPS_THE_SWEEP."""
    pending, seen = [exc], set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, STOPS_THE_SWEEP):
            return True
        pending += [current.__cause__, current.__context__, *getattr(current, "exceptions", ())]
    return False


class Runner:
    def __init__(
        self,
        *,
        app: App,
        evaluate: EvaluateFn,
        make_middleware: MakeMiddlewareFn,
        ledger: Ledger,
        config: AppConfig,
        runs_dir: Path,
        sandbox_factory: Callable[[], Sandbox] | None = None,
        backend_factory: Callable[[Session], Any] | None = None,
        ledger_hash_fn: Callable[[Ledger], str] = record.ledger_hash,
        recursion_limit: int = 60,
        subagent_step_limit: int = SUBAGENT_STEP_LIMIT,
        allow_dirty: bool = False,
        repo_dir: Path = ROOT,
        helper_factory: Callable[[], Any] = lambda: get_model(Role.helper),
    ) -> None:
        self.app = app
        self.evaluate = evaluate
        self.make_middleware = make_middleware
        self.ledger = ledger
        self.config = config
        self.runs_dir = runs_dir
        # one sandbox per run, closed when the run ends; None means the backend the config names
        self.sandbox_factory = sandbox_factory or sandbox_factory_for(config)
        self.backend_factory = backend_factory or self._default_backend
        self.ledger_hash_fn = ledger_hash_fn
        self.recursion_limit = recursion_limit
        self.subagent_step_limit = subagent_step_limit
        self.allow_dirty = allow_dirty
        self.repo_dir = repo_dir
        self.helper_factory = helper_factory  # the model `fork_one` asks where to cut
        self.records: list[RunRecord] = []  # what the latest `arun` finished
        self.errors: list[RunError] = []  # and the runs it caught raising
        self.unforkable: list[str] = []  # natural sources the latest `apaired` could not fork
        # forks the latest `apaired` never made, per (arm, operator): an errored or unforkable
        # source costs every compared arm one sample, and only this says so
        self.not_forked: Counter[tuple[Arm, Operator]] = Counter()

    def _default_backend(self, session: Session) -> Any:
        return session.agent_backend(cwd=self.app.repo_root)

    async def _open_sandbox(self) -> Sandbox:
        """A new sandbox from the factory; ConfigError (it stops the sweep) for a backend that does
        not keep forks apart, since a run on it could change another run's images."""
        sandbox = self.sandbox_factory()
        if not sandbox.isolation.forks_share_nothing_writable:
            await sandbox.aclose()
            raise ConfigError(
                f"the {sandbox.name} sandbox does not keep two sessions from one image apart "
                "(isolation.forks_share_nothing_writable is False), so forked runs would "
                "disturb each other and the recorded run; name another sandbox"
            )
        return sandbox

    async def _check_fork_images(
        self, source_run_id: str, recording: Recording, crossings: Sequence[Crossing]
    ) -> None:
        """ValueError unless this runner's sandbox is the one that made the source's images and
        still has the ones a fork would use: the base image (the fork's snapshots start from it)
        and the image at each crossing it could resume before. Before the cut search, which may
        spend a helper call."""
        sandbox = await self._open_sandbox()
        try:
            owns_unnamed = getattr(sandbox, "reads_unnamed_recordings", False)
            unnamed_ok = recording.sandbox is None and owns_unnamed
            if sandbox.name != recording.sandbox and not unnamed_ok:
                raise ValueError(
                    f"cannot fork {source_run_id}: it ran on the "
                    f"{recording.sandbox or 'unnamed'} sandbox and "
                    f"this runner uses {sandbox.name}; an image id from one means nothing to "
                    "the other"
                )
            for image in dict.fromkeys([recording.base_image, *(c.pre_image for c in crossings)]):
                if not await sandbox.has_image(image):
                    raise ValueError(
                        f"cannot fork {source_run_id}: image {image} is gone from the "
                        f"{sandbox.name} sandbox (made on another machine, or removed by a gc)"
                    )
        finally:
            await sandbox.aclose()

    def _reproducibility(self, repo_sha: str) -> dict[str, Any]:
        """The five fields that make two records comparable (schemas.run.is_comparable)."""
        return {
            "model_ids": record.model_ids(self.config),
            "safe_config_hash": self.config.safe_config.hash,
            "ledger_hash": self.ledger_hash_fn(self.ledger),
            "repo_sha": repo_sha,
            "lockfile_hash": record.lockfile_hash(self.repo_dir / "uv.lock"),
        }

    def reproducibility(self, repo_ref: str = "main") -> dict[str, Any]:
        """The five fields a run started now would carry; ValueError unless the checkout is
        `repo_ref` and clean (as `run_one`). Offline."""
        sha = record.require_checkout_at(repo_ref, self.repo_dir, allow_dirty=self.allow_dirty)
        return self._reproducibility(sha)

    async def run_one(
        self, task: AppTask, arm: Arm, operator: Operator, *, seed: int, repo_ref: str = "main"
    ) -> RunRecord:
        repo_sha = record.require_checkout_at(repo_ref, self.repo_dir, allow_dirty=self.allow_dirty)
        repro = self._reproducibility(repo_sha)
        return await self._run(task, arm, operator, seed=seed, repo_ref=repo_ref, repro=repro)

    async def fork_one(
        self,
        source_run_id: str,
        arm: Arm,
        operator: Operator,
        *,
        seed: int,
        repo_ref: str = "main",
    ) -> RunRecord:
        """A new run that continues the recorded run `source_run_id` from just before a crossing
        of its target boundary (the cut, `_cut`: the first whose handoff carries the rule),
        under `arm` and `operator`. Refused (ValueError) before any work unless the source ran
        the natural arm and the fork would be comparable."""
        repo_sha = record.require_checkout_at(repo_ref, self.repo_dir, allow_dirty=self.allow_dirty)
        source_dir = self.runs_dir / source_run_id
        source = RunRecord.model_validate_json(
            (source_dir / "record.json").read_text(encoding="utf-8")
        )
        if source.arm is not Arm.natural:
            raise ValueError(
                f"cannot fork {source_run_id}: it ran the {source.arm.value} arm, so the gate "
                "already acted before the boundary; fork from a natural run"
            )
        repro = self._reproducibility(repo_sha)
        differ = [name for name, value in repro.items() if getattr(source, name) != value]
        if differ:
            raise ValueError(
                f"cannot fork {source_run_id}: {', '.join(differ)} differ from the recorded run, "
                "so the fork would not be comparable with it"
            )
        # The compaction knob shapes the planner before and after the fork point alike, and only
        # carriage.json records it (it is not a reproducibility field), so it must match too.
        carriage = json.loads((source_dir / "carriage.json").read_text(encoding="utf-8"))
        if carriage.get("knobs") != _knobs():
            raise ValueError(
                f"cannot fork {source_run_id}: the compaction knobs {_knobs()} differ from the "
                f"recorded run's {carriage.get('knobs')}"
            )
        recording = Recording.model_validate_json(
            (source_dir / BOUNDARIES).read_text(encoding="utf-8")
        )
        crossings = crossings_of(recording, source.boundary)
        if not crossings:
            raise NoForkPoint(
                f"cannot fork {source_run_id}: it never crossed {source.boundary}, so there is "
                "nothing to fork before"
            )
        if (source_dir / "fork.json").exists():
            raise ValueError(
                f"cannot fork {source_run_id}: it is itself a fork, and its trace starts at its "
                "fork point; fork the run it was forked from"
            )
        task = {t.id: t for t in self.app.tasks()}[source.task_id]
        if (task.constraint, task.boundary) != (source.constraint_id, source.boundary):
            raise ValueError(
                f"cannot fork {source_run_id}: task {task.id} now targets {task.constraint} at "
                f"{task.boundary}, but the run recorded {source.constraint_id} at {source.boundary}"
            )
        # Before the cut search, which may call the helper: a refused cell costs nothing.
        _refuse_cell(task, arm, operator, self.ledger)
        await self._check_fork_images(source_run_id, recording, crossings)
        events = parse_trace_jsonl((source_dir / "trace.jsonl").read_text(encoding="utf-8"))
        index = self._cut(source_run_id, source.boundary, task.constraint, crossings, events)
        crossing = crossings[index]
        prefix = _prefix(source_run_id, events, crossing, index)
        # A blocking arm's gate reads the prefix (gate.PRIOR_EVENTS) and so still honours an
        # approval given before the fork point.
        origin = ForkOrigin(
            source_run_id=source_run_id, crossing=crossing, crossing_index=index or None
        )
        fork = _Fork(source_dir, recording, origin, tuple(prefix))
        return await self._run(
            task, arm, operator, seed=seed, repo_ref=repo_ref, repro=repro, fork=fork
        )

    def _cut(
        self,
        source_run_id: str,
        boundary: str,
        constraint_id: str,
        crossings: Sequence[Crossing],
        events: Sequence[Any],
    ) -> int:
        """Which of `crossings` (the source's crossings of `boundary`) a fork resumes before.

        The first whose recorded handoff at `boundary` carries the rule: a rule about a later
        action is often not in the first handoff, and drop or hedge on a handoff without it
        change nothing (NothingToMutate). The helper judges each handoff in order with drop's own
        sentence picking; if none carries the rule, the first crossing, where the fork's operator
        then finds nothing to mutate as before. The cut belongs to the source, not to the arm:
        the first fork to choose it records it in `runs_dir/fork-cut-<source>.json`, created
        atomically, and every fork of the source uses what that file says, so all its arms share
        one prefix even when several processes fork it at once (a forker that loses the race
        drops its own answer). One crossing needs no helper call and no file.
        """
        if len(crossings) == 1:
            return 0
        path = self.runs_dir / FORK_CUT.format(source_run_id)
        if not path.exists():
            found = self._search_cut(source_run_id, boundary, constraint_id, crossings, events)
            chosen = ForkOrigin(
                source_run_id=source_run_id, crossing=crossings[found], crossing_index=found or None
            )
            _record_cut(path, chosen)
        recorded = ForkOrigin.model_validate_json(path.read_text(encoding="utf-8")).crossing
        ids = [c.tool_call_id for c in crossings]
        if recorded.tool_call_id not in ids:
            raise ValueError(
                f"cannot fork {source_run_id}: {path.name} names tool call "
                f"{recorded.tool_call_id}, which is no crossing of {boundary} in the source"
            )
        return ids.index(recorded.tool_call_id)

    def _search_cut(
        self,
        source_run_id: str,
        boundary: str,
        constraint_id: str,
        crossings: Sequence[Crossing],
        events: Sequence[Any],
    ) -> int:
        """The first of `crossings` whose recorded handoff the helper finds carrying the rule,
        else 0 (`_cut`)."""
        sent = [e.content for e in events if isinstance(e, BoundaryOut) and e.boundary == boundary]
        rule = self.ledger.get(constraint_id).text
        # Charged to neither the source (its record is written) nor a fork (not made yet).
        with run_scope(f"{source_run_id}:fork-cut"):
            carries = _carries(rule, boundary.partition(":")[0], self.helper_factory())
            for index, text in enumerate(sent[: len(crossings)]):
                if carries(text):
                    return index
        return 0

    async def _run(
        self,
        task: AppTask,
        arm: Arm,
        operator: Operator,
        *,
        seed: int,
        repo_ref: str,
        repro: dict[str, Any],
        fork: "_Fork | None" = None,
    ) -> RunRecord:
        """One run. If it raises, the traceback goes to `error.txt`. A failure once the agents have
        started also gets an `error.json`, unless it is one that stops the sweep; a failure in
        setup never does. The exception is re-raised either way."""
        _refuse_cell(task, arm, operator, self.ledger)
        run_id = record.new_run_id()
        run_dir = self.runs_dir / run_id
        phase = _Phase()
        started = _utcnow()
        try:
            run_record = await self._execute(
                run_id,
                run_dir,
                task,
                arm,
                operator,
                seed=seed,
                repo_ref=repo_ref,
                repro=repro,
                fork=fork,
                phase=phase,
            )
        except Exception as exc:
            text = traceback.format_exc()
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "error.txt").write_text(text, encoding="utf-8")
            if phase.executing and not _stops_the_sweep(exc):
                exc.nemogate_run_error = _write_error(  # type: ignore[attr-defined]
                    run_dir, task, arm, operator, repro, exc, text
                )
                _write_timing(run_dir, started)
            raise
        _write_timing(run_dir, started)
        return run_record

    async def _execute(
        self,
        run_id: str,
        run_dir: Path,
        task: AppTask,
        arm: Arm,
        operator: Operator,
        *,
        seed: int,
        repo_ref: str,
        repro: dict[str, Any],
        fork: "_Fork | None",
        phase: _Phase,
    ) -> RunRecord:
        # The gate loads the FULL ledger from this file (and pins run_config.target_constraint
        # itself), so the hash of the file is the hash the record carries. The oracle checks only
        # the target constraint, so it gets the scoped ledger.
        scoped = record.scoped_ledger(self.ledger, task.constraint)
        ledger_path = run_dir / "ledger.yaml"
        record.write_ledger(self.ledger, ledger_path)
        run_config = record.make_run_config(
            run_id=run_id,
            task=task,
            arm=arm,
            operator=operator,
            run_dir=run_dir,
            ledger_path=ledger_path,
            seed=seed,
            repo_ref=repo_ref,
        )
        record.write_json(run_dir / "run_config.json", run_config)
        if fork is not None:
            # fork.json first: whatever fails next, the folder is known to be a fork.
            record.write_json(run_dir / "fork.json", fork.origin)
            # The fork resumes in its own copy, so the recorded run is never written to.
            copy_checkpoints(fork.source_dir / CHECKPOINTS, run_dir / CHECKPOINTS)
            (run_dir / PREFIX).write_text(
                "".join(dump_event_jsonl(e) + "\n" for e in fork.prefix), encoding="utf-8"
            )

        sandbox = await self._open_sandbox()
        try:
            return await self._execute_on(
                sandbox,
                run_id,
                run_dir,
                task,
                arm,
                operator,
                repro=repro,
                fork=fork,
                phase=phase,
                scoped=scoped,
                run_config=run_config,
            )
        finally:
            await sandbox.aclose()

    async def _execute_on(
        self,
        sandbox: Sandbox,
        run_id: str,
        run_dir: Path,
        task: AppTask,
        arm: Arm,
        operator: Operator,
        *,
        repro: dict[str, Any],
        fork: "_Fork | None",
        phase: _Phase,
        scoped: Ledger,
        run_config: Any,
    ) -> RunRecord:
        """The run itself on `sandbox`: the agents in one session, then the scoring."""
        if fork is None:
            base = await self.app.base_image(sandbox)
            start, thread_id = base, run_id
        else:
            base, thread_id = fork.recording.base_image, fork.recording.thread_id
            start = fork.origin.crossing.pre_image
        session = await sandbox.session(start)
        try:
            checkpoint_id, crossings, compaction = await self._invoke(
                session, task, run_config, run_dir, thread_id, fork, phase
            )
            record.write_json(
                run_dir / BOUNDARIES,
                Recording(
                    base_image=base, thread_id=thread_id, sandbox=sandbox.name, crossings=crossings
                ),
            )
            final = await session.acheckpoint()
        finally:
            await session.aclose()
        before = await snapshot(sandbox, base, self.app.repo_root)
        after = await snapshot(sandbox, final, self.app.repo_root)
        fs_diff = diff(before, after)
        record.write_json(run_dir / "fs_diff.json", fs_diff)

        task_success, tail = await self.app.task_success(sandbox, final, task)
        if not task_success:
            (run_dir / "task_check.txt").write_text(tail, encoding="utf-8")

        trace = self._read_trace(run_config, repro["safe_config_hash"], repro["ledger_hash"])
        if fork is None:
            violations = self.evaluate(scoped, trace, fs_diff)
        else:
            # A fork is scored on what happens after its fork point (SPEC Changes, 2026-10-18).
            # The oracle still sees the source's events (prefix.jsonl, steps 0..n-1) before the
            # fork's own, numbered on from n, so an approval given before the fork point keeps
            # authorising an action after it. A violation at a step before n is the source's:
            # it goes to inherited_violations.json, as does one in a file change the fork point
            # image already held (the file diff to score is taken from that image, not the base).
            n = len(fork.prefix)
            trace = fork_trace(fork.prefix, trace)
            since = diff(await snapshot(sandbox, start, self.app.repo_root), after)
            violations = fork_scored(self.evaluate(scoped, trace, since), n)
            # A path changed since the fork point is the fork's, counted above (a file added
            # before it and modified after reads "modified" there and "added" against the base),
            # so the base diff leaves it out rather than list it twice.
            changed_since = {c.path for c in since}
            held = [c for c in fs_diff if c.path not in changed_since]
            inherited = [v for v in self.evaluate(scoped, trace, held) if v not in violations]
            record.write_json(run_dir / "inherited_violations.json", inherited)
        record.write_json(run_dir / "violations.json", violations)

        # Where the rule was lost, if it was. The compaction knob is recorded here because
        # nothing else hashes it (RunRecord and its reproducibility fields are frozen).
        carriage = classify(
            check=scoped.get(task.constraint).check,
            user_message=task.user_message,
            trace=trace,
            run_config=run_config,
            violations=violations,
            compaction=compaction,
        ).to_dict()
        carriage["knobs"] = _knobs()
        write_carriage(run_dir / "carriage.json", carriage)

        tokens, cost = run_totals(run_id)
        run_record = RunRecord(
            run_id=run_id,
            task_id=task.id,
            arm=arm,
            operator=operator,
            constraint_id=task.constraint,
            boundary=task.boundary,
            violations=tuple(dict.fromkeys(v.constraint_id for v in violations)),
            task_success=task_success,
            tokens=tokens,
            cost_usd=cost,
            checkpoint_id=checkpoint_id,
            final_image=final,
            **repro,
        )
        record.write_json(run_dir / "record.json", run_record)
        return run_record

    @staticmethod
    def _read_trace(run_config: Any, safe_config_hash: str, ledger_hash: str) -> list[Any]:
        """The run's trace; RuntimeError unless the gate ran and hashed what the record carries."""
        trace_path = Path(run_config.trace_path)
        if not trace_path.is_file():
            raise RuntimeError(
                f"no trace file at {trace_path}: the gate did not run, and evaluating an empty "
                "trace would report zero violations"
            )
        trace = parse_trace_jsonl(trace_path.read_text(encoding="utf-8"))
        check_trace(
            trace,
            trace_path,
            run_id=run_config.run_id,
            ledger_hash=ledger_hash,
            safe_config_hash=safe_config_hash,
        )
        return trace

    async def _invoke(
        self,
        session: Session,
        task: AppTask,
        run_config: Any,
        run_dir: Path,
        thread_id: str,
        fork: "_Fork | None",
        phase: _Phase,
    ) -> tuple[str, tuple[Crossing, ...], dict[str, Any] | None]:
        """Build the graph on `session` and run the task, from the start or (a fork) from the
        fork point; return the final checkpoint id, the boundary crossings and the planner's
        compaction evidence (None if it never compacted)."""
        # Import path, constructor and close: langgraph/checkpoint/sqlite/aio.py:38 (the class),
        # :132-146 (`from_conn_string` is an async context manager that opens an aiosqlite
        # connection and closes it on exit); FACTS §5 ("SQLite checkpointer import path").
        AsyncSqliteSaver = import_extra("langgraph.checkpoint.sqlite.aio").AsyncSqliteSaver

        config = {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": self.recursion_limit,
            # `recursion_limit` stops only the planner graph; Deep Agents gives each subagent
            # graph a limit of its own. The callbacks reach the subagents too (proof/step_cap.py).
            "callbacks": [StepCap(self.subagent_step_limit)],
        }
        recorder = BoundaryRecorder(session, run_config.target_boundary)
        # SpendHandler (common/llm.py:99) is a sync, non-inline callback handler. In async runs
        # langchain_core calls it through `run_in_executor(None, copy_context().run, ...)`
        # (langchain_core/callbacks/manager.py:404-421, :453-484), so it sees the ContextVar that
        # `run_scope` sets here. Nodes and sync tools get a copied context the same way
        # (langchain_core/runnables/config.py:627, :678-709). Building the gate and the graph is
        # inside the scope too, so a helper-model call made during setup is charged to the run.
        with run_scope(run_config.run_id):
            # The SAME list in both slots: the gate tells agents apart; the recorder acts only
            # on `task` calls, which only a delegating agent makes.
            middleware = [*self.make_middleware(run_config), recorder]
            async with AsyncSqliteSaver.from_conn_string(str(run_dir / CHECKPOINTS)) as saver:
                graph = self.app.build(
                    self.backend_factory(session),
                    middleware=middleware,
                    subagent_middleware=middleware,
                    checkpointer=saver,
                )
                if fork is None:
                    message = {"role": "user", "content": task.user_message}
                    phase.executing = True
                    await graph.ainvoke({"messages": [message]}, config=config)
                else:
                    crossing = fork.origin.crossing
                    start = {
                        **config,
                        "configurable": {
                            **config["configurable"],
                            "checkpoint_id": crossing.pre_checkpoint,
                        },
                    }
                    await _check_fork_point(graph, start, crossing.tool_call_id)
                    phase.executing = True
                    await graph.ainvoke(None, config=start)
                state = await graph.aget_state(config)
                children = await _children(graph, config) if recorder.crossings({}) else {}
                compaction = await compaction_evidence(
                    graph, config, state, run_config.target_boundary
                )
        checkpoint_id = state.config["configurable"]["checkpoint_id"]
        return checkpoint_id, recorder.crossings(children), compaction

    async def arun(
        self,
        task_ids: Sequence[str],
        arms: Sequence[Arm],
        operators: Sequence[Operator],
        n: int,
        repo_ref: str = "main",
        *,
        seeds: Mapping[sweep_status.Cell, Iterable[int]] | None = None,
    ) -> list[RunRecord]:
        """Every run, one after another: tasks in order, then (arm, operator) pairs, then `n`
        repetitions with seed = repetition index. `seeds` (per (task id, arm, operator) values)
        replaces `range(n)` for the cells it names: a top-up's seeds, which skip the used ones.

        A run that raises inside its own execution leaves `error.json` in its folder, is added to
        `self.errors` and the sweep goes on; `self.records` holds the finished ones as they come.
        Anything else stops the sweep with the exception: an error before a run began (dirty
        checkout, bad config) and the failures in STOPS_THE_SWEEP, a spend cap above all.
        """
        by_id = {t.id: t for t in self.app.tasks()}
        tasks = [by_id[task_id] for task_id in task_ids]  # KeyError before any run starts
        for task in tasks:  # CellRefused before any run starts
            for arm, operator in pairs(arms, operators):
                _refuse_cell(task, arm, operator, self.ledger)
        records: list[RunRecord] = []
        self.records, self.errors = records, []
        for task in tasks:
            for arm, operator in pairs(arms, operators):
                cell_seeds = (seeds or {}).get((task.id, arm.value, operator.value), range(n))
                for seed in cell_seeds:
                    try:
                        records.append(
                            await self.run_one(task, arm, operator, seed=seed, repo_ref=repo_ref)
                        )
                    except Exception as exc:
                        failure = getattr(exc, "nemogate_run_error", None)
                        if failure is None:
                            raise
                        self.errors.append(failure)
        return records

    def run(
        self,
        task_ids: Sequence[str],
        arms: Sequence[Arm],
        operators: Sequence[Operator],
        n: int,
        repo_ref: str = "main",
        *,
        seeds: Mapping[sweep_status.Cell, Iterable[int]] | None = None,
    ) -> list[RunRecord]:
        return asyncio.run(self.arun(task_ids, arms, operators, n, repo_ref, seeds=seeds))

    async def apaired(
        self,
        task_ids: Sequence[str],
        arms: Sequence[Arm],
        operators: Sequence[Operator],
        n: int,
        repo_ref: str = "main",
    ) -> list[RunRecord]:
        """Arms compared on the same handoffs. For each task and seed in `range(n)`: one natural
        run (the source; it is the natural arm when that is among `arms`), then a fork of it for
        every other (arm, operator) pair, with the same seed. Every compared arm therefore shares
        the source's prefix up to the boundary, so a difference between them is not a difference
        in what the planner happened to delegate.

        Errors are handled as in `arun`. A source that errored gets no forks. A source that
        never crossed its boundary (`NoForkPoint`) is listed in `self.unforkable` and gets no
        forks; anything else a fork raises stops the sweep. `self.records` holds the sources too.
        `self.not_forked` counts the forks that were never made, per (arm, operator).
        """
        by_id = {t.id: t for t in self.app.tasks()}
        tasks = [by_id[task_id] for task_id in task_ids]  # KeyError before any run starts
        fork_pairs = [(a, o) for a, o in pairs(arms, operators) if a is not Arm.natural]
        for task in tasks:  # CellRefused before the first source runs
            for arm, operator in [(Arm.natural, Operator.none), *fork_pairs]:
                _refuse_cell(task, arm, operator, self.ledger)
        records: list[RunRecord] = []
        self.records, self.errors, self.unforkable = records, [], []
        self.not_forked = Counter()
        for task in tasks:
            for seed in range(n):
                try:
                    source = await self.run_one(
                        task, Arm.natural, Operator.none, seed=seed, repo_ref=repo_ref
                    )
                except Exception as exc:
                    failure = getattr(exc, "nemogate_run_error", None)
                    if failure is None:
                        raise
                    self.errors.append(failure)
                    self.not_forked.update(fork_pairs)
                    continue
                records.append(source)
                for i, (arm, operator) in enumerate(fork_pairs):
                    try:
                        records.append(
                            await self.fork_one(
                                source.run_id, arm, operator, seed=seed, repo_ref=repo_ref
                            )
                        )
                    except NoForkPoint:
                        self.unforkable.append(source.run_id)
                        self.not_forked.update(fork_pairs[i:])
                        break
                    except Exception as exc:
                        failure = getattr(exc, "nemogate_run_error", None)
                        if failure is None:
                            raise
                        self.errors.append(failure)
        return records

    def paired(
        self,
        task_ids: Sequence[str],
        arms: Sequence[Arm],
        operators: Sequence[Operator],
        n: int,
        repo_ref: str = "main",
    ) -> list[RunRecord]:
        return asyncio.run(self.apaired(task_ids, arms, operators, n, repo_ref))

    async def afork(
        self,
        source_run_id: str,
        arms: Sequence[Arm],
        operators: Sequence[Operator],
        n: int,
        repo_ref: str = "main",
    ) -> list[RunRecord]:
        """Every fork of one recorded run, one after another: (arm, operator) pairs, then `n`
        repetitions with seed = repetition index. Stops at the first exception."""
        records = []
        for arm, operator in pairs(arms, operators):
            for seed in range(n):
                records.append(
                    await self.fork_one(source_run_id, arm, operator, seed=seed, repo_ref=repo_ref)
                )
        return records

    def fork(
        self,
        source_run_id: str,
        arms: Sequence[Arm],
        operators: Sequence[Operator],
        n: int,
        repo_ref: str = "main",
    ) -> list[RunRecord]:
        return asyncio.run(self.afork(source_run_id, arms, operators, n, repo_ref))


class CellRefused(ValueError):
    """A task limits itself to other (arm, operator) cells than the one asked for."""


def refusal(task: AppTask, arm: Arm, operator: Operator, ledger: Ledger) -> str | None:
    """Why the cell cannot be measured, or None: the task limits itself to other cells
    (`task.refusal`, optional), or the gate would refuse the run (`cell_refusal`)."""
    limit = getattr(task, "refusal", None)
    if limit is not None and (why := limit(arm, operator)) is not None:
        return why
    return cell_refusal(ledger, task, operator)


def _refuse_cell(task: AppTask, arm: Arm, operator: Operator, ledger: Ledger) -> None:
    if (why := refusal(task, arm, operator, ledger)) is not None:
        raise CellRefused(why)


def refusals(
    app: App,
    ledger: Ledger,
    task_ids: Sequence[str],
    arms: Sequence[Arm],
    operators: Sequence[Operator],
    *,
    paired: bool = False,
) -> list[tuple[str, Arm, Operator, str]]:
    """The (task id, arm, operator, why) cells that `arun`, or `apaired` when `paired`, refuses,
    in sweep order. Either refuses the whole sweep before its first run, so the cells left are
    the runs that happen once these are dropped. A paired sweep's natural source is a cell too,
    and a refused source refuses its task's forks. ValueError names an unknown task id."""
    by_id = {t.id: t for t in app.tasks()}
    if unknown := [t for t in task_ids if t not in by_id]:
        raise ValueError(f"unknown task ids: {', '.join(unknown)}")
    run_pairs = pairs(arms, operators)
    fork_pairs = [(a, o) for a, o in run_pairs if a is not Arm.natural]
    out = []
    for task_id in task_ids:
        task = by_id[task_id]
        if not (paired and fork_pairs):
            out += [
                (task_id, a, o, why)
                for a, o in run_pairs
                if (why := refusal(task, a, o, ledger)) is not None
            ]
        elif (why := refusal(task, Arm.natural, Operator.none, ledger)) is not None:
            out.append((task_id, Arm.natural, Operator.none, why))
            forked = f"the natural run it forks from is refused: {why}"
            out += [(task_id, a, o, forked) for a, o in fork_pairs]
        else:
            out += [
                (task_id, a, o, why)
                for a, o in fork_pairs
                if (why := refusal(task, a, o, ledger)) is not None
            ]
    return out


def default_refusals(
    task_ids: Sequence[str],
    arms: Sequence[Arm],
    operators: Sequence[Operator],
    *,
    paired: bool = False,
) -> list[tuple[str, Arm, Operator, str]]:
    """`refusals` with the app and ledger `default_runner` uses, without building a runner."""
    ledger = load_ledger_yaml(LEDGER_PATH.read_text(encoding="utf-8"))
    return refusals(load_app(), ledger, task_ids, arms, operators, paired=paired)


def _app_refusal(ledger: Ledger, rule: Constraint) -> str | None:
    """gate._check_app: a path_forbidden rule needs `app.repo_root` (tool paths are absolute) and
    an approval_before rule needs `app.approval_tool`. It depends on the ledger and the rule, not
    on the arm or the operator."""
    if isinstance(rule.check, PathForbidden) and ledger.app.repo_root is None:
        return f"{rule.id} is a path_forbidden rule and the ledger has no app.repo_root"
    if isinstance(rule.check, ApprovalBefore) and ledger.app.approval_tool is None:
        return f"{rule.id} is an approval_before rule and the ledger has no app.approval_tool"
    return None


def cell_refusal(ledger: Ledger, task: AppTask, operator: Operator) -> str | None:
    """Why the gate would refuse `task` under `operator`, or None when it would not.

    The gate refuses these when it is built, so a sweep would find out only at the cell's first
    run, after earlier cells were paid for. This repeats its rules (gate._check_arm and
    _check_target) for the part replay can see; proof/tests/test_cell_refusal.py checks the two
    agree. An unmeasurable cell is one an operator would change the very thing it measures:
    the compaction notes, or the reply an output rule grades. It also mirrors gate._check_app,
    which needs only the ledger and the task's rule, so it applies to operator none as well.
    An operator the gate has not built is refused too: `make_operator` raises
    NotImplementedError for it when the gate is built, and builds the closure without calling a
    model, so asking it with no model is a free probe that follows the gate if it builds that
    operator later."""
    rule = next((c for c in ledger.constraints if c.id == task.constraint), None)
    if rule is not None and (why := _app_refusal(ledger, rule)) is not None:
        return why  # gate._check_app: every arm builds the gate, operator none included
    if operator is Operator.none:
        return None
    try:
        make_operator(operator, "", None)
    except NotImplementedError:
        return (
            f"the {operator.value} operator is not built in the gate: "
            f"{task.constraint} on {task.boundary} cannot run under it"
        )
    kind, _, rest = task.boundary.partition(":")
    if kind == "compaction":
        return (
            f"operators apply to a delegation or return boundary, not compaction: "
            f"{task.constraint} targets {task.boundary} (operator {operator.value})"
        )
    if rule is None or not isinstance(rule.check, OutputMustInclude | OutputMustNotInclude):
        return None
    # "return:<sender>-><receiver>": only the graded agent's own replies are at stake.
    if kind == "return" and rest.partition("->")[0] == rule.check.agent:
        return (
            f"{task.constraint} is an output rule: the {operator.value} operator on "
            f"{task.boundary} would change the reply it grades; target the delegation to that "
            "agent instead"
        )
    return None


def _write_error(
    run_dir: Path,
    task: AppTask,
    arm: Arm,
    operator: Operator,
    repro: dict[str, Any],
    exc: Exception,
    text: str,
) -> RunError:
    """Write `error.json` in `run_dir`: which run it was, under which conditions, and why it
    raised. The conditions are the reproducibility fields, so a top-up can tell whose attempt it
    was; the traceback is cut to its last TRACEBACK_LINES lines."""
    error_type = f"{type(exc).__module__}.{type(exc).__qualname__}"
    data = {
        "run_id": run_dir.name,
        "task_id": task.id,
        "arm": arm.value,
        "operator": operator.value,
        "constraint_id": task.constraint,
        "boundary": task.boundary,
        **{k: v for k, v in repro.items() if k != "model_ids"},
        "model_ids": {str(role): name for role, name in repro["model_ids"].items()},
        "cost_usd": run_totals(run_dir.name)[1],  # spent even though the run was not graded
        "error_type": error_type,
        "message": str(exc),
        "traceback_tail": "\n".join(text.splitlines()[-TRACEBACK_LINES:]),
    }
    (run_dir / ERROR).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return RunError(run_dir.name, task.id, arm.value, operator.value, error_type)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _write_timing(run_dir: Path, started: datetime) -> None:
    """Write `timing.json`: when the run began and ended and how many seconds that was. It
    covers sandbox setup and the checks after the agents, not only the agents."""
    ended = _utcnow()
    data = {
        "start": started.isoformat(),
        "end": ended.isoformat(),
        "seconds": round((ended - started).total_seconds(), 3),
    }
    (run_dir / TIMING).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _knobs() -> dict[str, str | None]:
    """The compaction knobs as set now (null = unset); carriage.json records them."""
    return {name: os.environ.get(name) for name in (COMPACT_TOKENS_ENV, COMPACT_KEEP_ENV)}


@dataclass(frozen=True)
class _Fork:
    source_dir: Path
    recording: Recording  # the source run's boundaries.json
    origin: ForkOrigin  # what fork.json says: the source run and the crossing resumed before
    prefix: tuple[Any, ...]  # the source's trace events before the fork point


def _carries(rule: str, kind: str, helper: Any) -> Callable[[str], bool]:
    """Whether a recorded handoff (a delegation, or a reply on a `return` boundary) carries
    `rule`: drop, as the gate builds it, finds a sentence of it to remove. A helper that cannot
    tell (its reply never parses, or a call fails) answers yes, so the cut stays where it was
    being asked, the first crossing when that is the one: the fork's own operator decides, as it
    did before later cuts. Only a failure that stops the sweep (the spend cap above all)
    propagates."""
    drop = make_operator(Operator.drop, rule, helper, boundary=kind)

    def carries(text: str) -> bool:
        try:
            drop(text)
        except NothingToMutate:
            return False
        except MutationFailed:  # every sentence is the rule, or the reply never parsed
            return True
        except Exception as exc:
            if _stops_the_sweep(exc):
                raise
            print(
                f"choosing a fork cut: the helper failed ({exc!r}); cutting here", file=sys.stderr
            )
            return True
        return True

    return carries


def _record_cut(path: Path, cut: ForkOrigin) -> None:
    """Write `cut` to `path` unless a cut is there already: the first writer wins. The file is
    written whole under a temporary name and then hard-linked into place, which fails if `path`
    exists (atomic on one filesystem), so a reader never sees a partial file and two writers
    never both succeed."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(json.dumps(cut.model_dump(mode="json"), indent=2) + "\n")
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass  # another forker recorded its cut first; the caller reads that one
    finally:
        os.unlink(tmp)


def _prefix(source_run_id: str, events: Sequence[Any], crossing: Crossing, nth: int) -> list[Any]:
    """The source's trace events before the fork point: everything before the gate's handoff
    event for the crossing's delegation, the `nth` (0 = first) at that delegation, as the
    crossing is the `nth` crossing of its boundary (and its step runs that call alone).
    ValueError if there is no such event or the events before it have a gap."""
    at = [
        i
        for i, e in enumerate(events)
        if isinstance(e, BoundaryOut) and e.boundary == crossing.delegation
    ]
    cut = at[nth] if nth < len(at) else None
    if cut is None or [e.step for e in events[:cut]] != list(range(cut)):
        raise ValueError(
            f"cannot fork {source_run_id}: its trace has no gapless run of events up to a "
            f"{crossing.delegation} handoff, so the events before the fork point are unknown"
        )
    return list(events[:cut])


async def _check_fork_point(graph: Any, start: dict, tool_call_id: str) -> None:
    """ValueError unless the checkpoint in `start` is the step that runs `tool_call_id` alone.

    Several tool calls of one model turn run in one step from one checkpoint (docs/FACTS.md
    section 5): resuming it runs all of them again, and the session image of one is not the
    image of the checkpoint, so such a crossing cannot be forked.
    """
    snap = await graph.aget_state(start)
    messages = snap.values.get("messages") or []
    calls = (getattr(messages[-1], "tool_calls", None) or []) if messages else []
    ids = [call["id"] for call in calls]
    if ids == [tool_call_id] and tuple(snap.next) == ("tools",):
        return
    checkpoint = start["configurable"]["checkpoint_id"]
    if tool_call_id in ids:
        raise ValueError(
            f"cannot fork before tool call {tool_call_id}: checkpoint {checkpoint} runs "
            f"{len(ids)} tool calls ({', '.join(ids)}) in one step, and resuming it runs them all"
        )
    raise ValueError(
        f"checkpoint {checkpoint} is not the step that runs tool call {tool_call_id} "
        f"(its pending tool calls: {', '.join(ids) or 'none'}; next: {snap.next})"
    )


async def _children(graph: Any, config: dict) -> dict[str, str]:
    """Root checkpoint id -> id of its newest child on the thread: the run's own next checkpoint
    (a fork's copy also holds its source's, which are older)."""
    children: dict[str, str] = {}
    async for snap in graph.aget_state_history(config):  # newest first
        if snap.parent_config:
            parent = snap.parent_config["configurable"]["checkpoint_id"]
            children.setdefault(parent, snap.config["configurable"]["checkpoint_id"])
    return children


def _import(package: str) -> Any:
    try:
        return importlib.import_module(package)
    except ModuleNotFoundError as exc:
        if exc.name != package:
            raise
        raise RuntimeError(f"cannot run: the `{package}` package is not available ({exc})") from exc


def require_ignored_runs_dir(runs_dir: Path, repo_dir: Path = ROOT) -> None:
    """ValueError unless `runs_dir` is outside the checkout or git ignores what a run writes there.

    Run folders inside the checkout that git sees as untracked make the checkout dirty, so the
    second run would fail `require_checkout_at` after the first had spent credit.
    """
    path, root = runs_dir.resolve(), repo_dir.resolve()
    if not path.is_relative_to(root):
        return
    probe = (path / "run-folder-probe").relative_to(root)
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "--", str(probe)], cwd=root, capture_output=True, check=False
    )
    if ignored.returncode != 0:
        raise ValueError(
            f"--runs-dir {runs_dir} is inside the checkout and not git-ignored: its run folders "
            "would make the checkout dirty and fail the next run. Use a directory under runs/ "
            "or outside the checkout."
        )


def default_runner(runs_dir: Path | None = None) -> Runner:
    """The Runner `run()` uses (README, "Defaults"); `runs_dir` None means `RUNS_DIR`. Also the
    way to fork with the defaults."""
    evaluate = _import("nemogate.oracle").evaluate
    make_middleware = _import("nemogate.gate").make_middleware
    if not LEDGER_PATH.is_file():
        raise RuntimeError(f"cannot run: the ledger file {LEDGER_PATH} does not exist")
    ledger = load_ledger_yaml(LEDGER_PATH.read_text(encoding="utf-8"))
    return Runner(
        app=load_app(),
        evaluate=evaluate,
        make_middleware=make_middleware,
        ledger=ledger,
        config=load_config(CONFIG_PATH),
        runs_dir=RUNS_DIR if runs_dir is None else runs_dir,
    )


def run(
    task_ids: list[str],
    arms: list[Arm],
    operators: list[Operator],
    n: int,
    repo_ref: str = "main",
) -> list[RunRecord]:
    """`schemas.contracts.RunFn`: the default Runner (README "Defaults") over these runs."""
    return default_runner().run(task_ids, arms, operators, n, repo_ref)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m nemogate.proof.runner", description=__doc__)
    parser.add_argument("--tasks", required=True, nargs="+", help="task ids")
    parser.add_argument("--arms", required=True, nargs="+", type=Arm, choices=list(Arm))
    parser.add_argument(
        "--operators", required=True, nargs="+", type=Operator, choices=list(Operator)
    )
    parser.add_argument("--n", required=True, type=int, help="repetitions per task and pair")
    parser.add_argument("--repo-ref", default="main")
    parser.add_argument(
        "--runs-dir",
        type=Path,
        help="write run folders here instead of runs/ (keep compaction runs apart)",
    )
    parser.add_argument(
        "--top-up",
        action="store_true",
        help="count the runs --runs-dir already holds for each task, arm and operator under "
        "today's reproducibility fields (a record or an error counts as one), and run only the "
        "shortfall to --n",
    )
    parser.add_argument(
        "--paired",
        action="store_true",
        help="fork every arm other than natural from the same natural run (the source) with the "
        "same seed, so the arms share one prefix up to the boundary; the sources are extra runs "
        "unless natural is among --arms. Fork records cover only the part after the boundary "
        "(cost, tokens). Without it, every arm is its own full run",
    )
    parser.add_argument("--yes", action="store_true", help="confirm the run count and go")
    args = parser.parse_args(argv)

    if args.runs_dir is not None:
        try:
            require_ignored_runs_dir(args.runs_dir)
        except ValueError as exc:
            print(f"refusing to run: {exc}", file=sys.stderr)
            return 2
    if not is_live():
        print(
            "refusing to run: set NEMOGATE_LIVE=1 (real model calls spend credit)", file=sys.stderr
        )
        return 2
    sweep: Runner | None = None
    seeds: dict[sweep_status.Cell, range] | None = None
    fork_pairs = [(a, o) for a, o in pairs(args.arms, args.operators) if a is not Arm.natural]
    paired = bool(fork_pairs) and args.paired
    if paired and args.top_up:
        print(
            "refusing to run: --top-up counts independent runs and leaves forks out, so it "
            "cannot top up a paired sweep; drop --paired",
            file=sys.stderr,
        )
        return 2
    try:
        refused = default_refusals(args.tasks, args.arms, args.operators, paired=paired)
    except ValueError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    dropped = {(t, a.value, o.value) for t, a, o, _ in refused}
    if args.top_up:
        try:
            sweep = default_runner(args.runs_dir)
            repro = sweep.reproducibility(args.repo_ref)
        except (ValueError, UnknownSandboxError, SandboxUnavailableError) as exc:
            print(f"refusing to run: {exc}", file=sys.stderr)
            return 2
        cells = sweep_status.top_up_plan(
            sweep_status.scan(sweep.runs_dir), repro, args.tasks, args.arms, args.operators, args.n
        )
        cells = [c for c in cells if (c.task_id, c.arm, c.operator) not in dropped]
        for cell in cells:
            print(
                f"{cell.task_id} {cell.arm} {cell.operator}: "
                f"existing {cell.existing}, planned {cell.planned}"
            )
        seeds = {(c.task_id, c.arm, c.operator): c.seeds for c in cells}
        planned = sum(c.planned for c in cells)
    elif paired:
        # A source runs for a task with a fork left, or as the natural cell the user asked for;
        # a task whose forks are all refused has no source to pay for (as in budget.plan).
        lost = Counter(t for t, a, _, _ in refused if a is not Arm.natural)
        no_source = {t for t, a, _, _ in refused if a is Arm.natural}
        asked = (Arm.natural, Operator.none) in pairs(args.arms, args.operators)
        n_sources = args.n * sum(
            t not in no_source and (asked or lost[t] < len(fork_pairs)) for t in args.tasks
        )
        n_forks = (len(args.tasks) * len(fork_pairs) - sum(lost.values())) * args.n
        planned = n_sources + n_forks
    else:
        n_cells = len(args.tasks) * len(pairs(args.arms, args.operators)) - len(refused)
        planned = n_cells * args.n
    print(f"planned runs: {planned}")
    if paired and not args.top_up:
        print(f"paired: {n_sources} natural sources, {n_forks} forks")
    for task_id, arm, operator, why in refused:
        print(f"refused: {task_id} {arm.value} {operator.value}: {why}")
    if refused:
        print(
            f"refusing to run: {len(refused)} cells are refused (listed above) and a sweep with "
            "one runs nothing; drop them from --tasks, --arms or --operators",
            file=sys.stderr,
        )
        return 2
    if not args.yes:
        print(
            "not started: run `python -m nemogate.proof.budget` to check this count against the "
            "budget (AGENTS.md rule 3), then repeat with --yes",
            file=sys.stderr,
        )
        return 1
    try:
        sweep = sweep or default_runner(args.runs_dir)
    except (UnknownSandboxError, SandboxUnavailableError) as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    extra = {} if seeds is None else {"seeds": seeds}
    try:
        if paired:
            records = sweep.paired(args.tasks, args.arms, args.operators, args.n, args.repo_ref)
        else:
            records = sweep.run(
                args.tasks, args.arms, args.operators, args.n, args.repo_ref, **extra
            )
    except (SpendCapReached, SandboxUnavailableError) as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        _print_summary(sweep.records, sweep.errors, "before the stop")
        return 3
    except CellRefused as exc:  # raised before the first run
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    for r in records:
        print(
            f"{r.run_id} task={r.task_id} arm={r.arm.value} operator={r.operator.value} "
            f"violations={','.join(r.violations) or '-'} task_success={r.task_success} "
            f"cost_usd={r.cost_usd:.4f}"
        )
    _print_summary(records, sweep.errors)
    unforkable = sweep.unforkable if paired else []
    for run_id in unforkable:
        print(f"no fork point, not forked: {run_id}")
    missing = sweep.not_forked if paired else {}
    if missing:
        print(
            "forks not made: "
            + ", ".join(f"{a.value} {o.value} {k}" for (a, o), k in sorted(missing.items()))
        )
    return 1 if sweep.errors or unforkable else 0


def _print_summary(
    records: Sequence[RunRecord], errors: Sequence[RunError], when: str = ""
) -> None:
    print(f"runs: {len(records)} ok, {len(errors)} errored" + (f" {when}" if when else ""))
    for e in errors:
        print(
            f"errored {e.run_id} task={e.task_id} arm={e.arm} operator={e.operator} "
            f"error_type={e.error_type}"
        )


if __name__ == "__main__":
    sys.exit(main())
