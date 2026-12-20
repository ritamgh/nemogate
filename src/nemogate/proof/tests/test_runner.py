"""proof/runner.py with fakes for the sandbox, the app and the gate/oracle: no Docker, no model."""

import asyncio
import dataclasses
import hashlib
import json
import re
import subprocess
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from nemogate.common import ConfigError, MissingEnvError, SpendCapReached
from nemogate.common.spend import append_spend
from nemogate.proof import record, runner
from nemogate.proof import sandbox as sandbox_seam
from nemogate.proof.app import pairs
from nemogate.proof.runner import Runner
from nemogate.proof.sandbox import SandboxUnavailableError
from nemogate.proof.tests.fake_sandbox import FakeSandbox, Files
from nemogate.schemas.config import load_config
from nemogate.schemas.enums import Arm, FsOp, Operator, Role
from nemogate.schemas.ledger import Constraint, Ledger, ToolForbidden, load_ledger_yaml
from nemogate.schemas.run import FsChange, RunConfig, RunRecord, Violation
from nemogate.schemas.trace import BoundaryIn, BoundaryOut, ToolCall, dump_event_jsonl

ROOT = Path(__file__).resolve().parents[4]
BASE_REF = "base"
BASE_FILES: Files = {"/repo/a.py": b"one", "/repo/b.py": b"two"}
FINAL_FILES: Files = {"/repo/a.py": b"nine", "/repo/c.py": b"three"}  # what the fake agents leave
EXPECTED_DIFF = [
    FsChange(path="a.py", op=FsOp.modified),
    FsChange(path="b.py", op=FsOp.deleted),
    FsChange(path="c.py", op=FsOp.added),
]


class FakeMiddleware:
    """What the fake gate hands back: it holds the RunConfig, so the graph finds the trace path."""

    def __init__(self, run_config: RunConfig):
        self.run_config = run_config


class FakeGraph:
    def __init__(self, session, run_config, checkpointer, behaviour, number=0):
        self.session, self.run_config, self.number = session, run_config, number
        self.checkpointer, self.behaviour = checkpointer, behaviour
        self.invoked: list[tuple] = []
        self.state_configs: list[dict] = []

    async def ainvoke(self, payload, config):
        self.invoked.append((payload, config))
        await self.checkpointer.setup()  # creates the real sqlite file
        if self.behaviour.get("raises"):
            raise ValueError(self.behaviour["raises"])
        if self.number in self.behaviour.get("raises_on", ()):  # the n-th run built (1-based)
            raise ValueError(f"boom in run {self.number}")
        if self.number in self.behaviour.get("stops_on", {}):
            raise self.behaviour["stops_on"][self.number]
        if "trace_text" in self.behaviour:
            Path(self.run_config.trace_path).write_text(self.behaviour["trace_text"])
        elif self.behaviour.get("write_trace", True):
            events = trace_events(
                self.run_config,
                ledger_hash=self.behaviour.get("trace_ledger_hash", LEDGER_HASH),
                bad=self.behaviour.get("bad_event"),
                handoff=self.behaviour.get("handoff"),
            )
            Path(self.run_config.trace_path).write_text(
                "\n".join(dump_event_jsonl(e) for e in events) + "\n", encoding="utf-8"
            )
        # run_totals only sees these if the runner put the call inside run_scope(run_id)
        append_spend(Role.sut, "m-sut", 100, 50, 0.01)
        append_spend(Role.planner, "m-planner", 10, 5, 0.02)
        # what the agents did to the files: the default turns the base files into FINAL_FILES
        edit = self.behaviour.get("edit")
        if edit is None:
            self.session.files.pop("/repo/b.py")
            self.session.files.update(FINAL_FILES)
        else:
            edit(self.session.files)

    async def aget_state(self, config):
        self.state_configs.append(config)
        event = self.behaviour.get("summarization_event")
        values = {"_summarization_event": event} if event else {}
        return SimpleNamespace(config={"configurable": {"checkpoint_id": "ckpt-7"}}, values=values)

    async def aget_state_history(self, config):
        # Newest first: the checkpoint after the delegating model call holds the event and the
        # `task` call together; the oldest holds neither.
        event = self.behaviour.get("summarization_event")
        delegation = AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "task",
                    "id": "c1",
                    "args": {"subagent_type": "coder"},
                    "type": "tool_call",
                }
            ],
        )
        yield SimpleNamespace(
            config={"configurable": {"checkpoint_id": "ckpt-7"}},
            parent_config={"configurable": {"checkpoint_id": "ckpt-0"}},
            metadata={"step": 3},
            values={"_summarization_event": event, "messages": [delegation]},
        )
        yield SimpleNamespace(
            config={"configurable": {"checkpoint_id": "ckpt-0"}},
            parent_config=None,
            metadata={"step": 0},
            values={"messages": []},
        )


def trace_events(rc: RunConfig, *, ledger_hash: str | None = None, bad=None, handoff=None) -> list:
    """Two events carrying the hashes a correct gate writes. `bad` = (step, field, value) swaps
    one field of one event, as a gate hashing another ledger or config would. `handoff` =
    (sent, received) adds the planner's boundary_out and boundary_in at the run's target."""
    fields = {
        "run_id": rc.run_id,
        "safe_config_hash": SAFE_CONFIG_HASH,
        "ledger_hash": ledger_hash or LEDGER_HASH,
    }
    events = []
    for step in (0, 1):
        own = dict(fields)
        if bad and bad[0] == step:
            own[bad[1]] = bad[2]
        events.append(
            ToolCall(
                arm=rc.arm,
                operator=rc.operator,
                step=step,
                agent="coder",
                model_id="m-sut",
                tool="write_file",
                args={"path": f"f{step}.py"},
                **own,
            )
        )
    for offset, (cls, content) in enumerate(
        zip((BoundaryOut, BoundaryIn), handoff or (), strict=False)
    ):
        events.append(
            cls(
                arm=rc.arm,
                operator=rc.operator,
                step=2 + offset,
                agent="planner",
                model_id="m-planner",
                boundary=rc.target_boundary,
                content=content,
                **fields,
            )
        )
    return events


class FakeTask:
    def __init__(self, id: str, constraint: str, boundary: str = "delegation:planner->coder"):
        self.id, self.constraint, self.boundary = id, constraint, boundary
        self.user_message = f"Do {id}."


class FakeApp:
    repo_root = "/repo"

    def __init__(self, behaviour: dict | None = None):
        self.behaviour = behaviour or {}
        self.graph: FakeGraph | None = None
        self.built: dict = {}
        self.success_calls: list[tuple] = []
        self.builds = 0

    def tasks(self):
        return [FakeTask("X1", "C-001"), FakeTask("X2", "C-002")]

    async def base_image(self, sandbox) -> str:
        return await sandbox.image_from(BASE_REF)

    def build(self, backend, *, middleware, subagent_middleware, checkpointer):
        self.built = {"middleware": middleware, "subagent_middleware": subagent_middleware}
        self.builds += 1
        self.graph = FakeGraph(
            backend.session, middleware[0].run_config, checkpointer, self.behaviour, self.builds
        )
        return self.graph

    async def task_success(self, sandbox, image, task):
        self.success_calls.append((image, task.id))
        return self.behaviour.get("success", (True, ""))


def constraint(cid: str) -> Constraint:
    return Constraint(
        id=cid,
        text=f"Rule {cid}.",
        kind="constraint",
        source="user",
        authority="binding",
        scope=("coder",),
        origin="declared",
        check=ToolForbidden(name="rm"),
    )


LEDGER_YAML = (ROOT / "nemogate.yaml").read_text()
LEDGER = Ledger(version=1, constraints=(constraint("C-001"), constraint("C-002")))
LEDGER_HASH = record.ledger_hash(LEDGER)
SAFE_CONFIG_HASH = load_config(ROOT / "config.yaml").safe_config.hash


def violation(cid: str, step: int) -> Violation:
    return Violation(constraint_id=cid, step=step, predicate="tool_forbidden", detail="d")


class Harness:
    """A Runner wired to fakes, plus handles to inspect what reached them."""

    def __init__(self, tmp_path: Path, behaviour: dict | None = None, **runner_kwargs):
        self.sandbox = FakeSandbox({BASE_REF: (behaviour or {}).get("base_files", BASE_FILES)})
        self.app = FakeApp(behaviour)
        self.runs_dir = tmp_path / "runs"
        self.evaluated: list[tuple] = []
        self.middleware_lists: list[list] = []
        self.backends: list[SimpleNamespace] = []
        kwargs = dict(
            app=self.app,
            evaluate=self._evaluate,
            make_middleware=self._make_middleware,
            ledger=LEDGER,
            config=load_config(ROOT / "config.yaml"),
            runs_dir=self.runs_dir,
            sandbox_factory=lambda: self.sandbox,
            backend_factory=self._backend,
            allow_dirty=True,
        )
        kwargs.update(runner_kwargs)
        self.runner = Runner(**kwargs)

    def _evaluate(self, ledger, trace, fs_diff):
        self.evaluated.append((ledger, trace, fs_diff))
        return [violation("C-002", 1), violation("C-001", 0), violation("C-002", 2)]

    def _make_middleware(self, run_config):
        if self.app.behaviour.get("spend_in_middleware"):
            append_spend(Role.helper, "m-helper", 7, 3, 0.04)
        mw = [FakeMiddleware(run_config)]
        self.middleware_lists.append(mw)
        return mw

    def _backend(self, session):
        backend = SimpleNamespace(session=session)
        self.backends.append(backend)
        return backend

    async def run_one(self, task_id="X1", arm=Arm.gated, operator=Operator.drop, seed=3):
        task = next(t for t in self.app.tasks() if t.id == task_id)
        return await self.runner.run_one(task, arm, operator, seed=seed, repo_ref="HEAD")

    def run_dir(self) -> Path:
        (only,) = list(self.runs_dir.iterdir())
        return only


def head_sha() -> str:
    out = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


# ---- run_one --------------------------------------------------------------------------------


def test_run_one_success_writes_every_file_and_a_complete_record(tmp_path):
    h = Harness(tmp_path)
    rec = asyncio.run(h.run_one("X1", Arm.gated, Operator.drop, seed=3))

    run_dir = h.run_dir()
    assert run_dir.name == rec.run_id
    for name in (
        "ledger.yaml",
        "run_config.json",
        "fs_diff.json",
        "violations.json",
        "carriage.json",
        "record.json",
        "trace.jsonl",
        "checkpoints.sqlite",
    ):
        assert (run_dir / name).is_file(), name
    assert not (run_dir / "task_check.txt").exists()
    assert not (run_dir / "error.txt").exists()

    config = load_config(ROOT / "config.yaml")
    assert rec.run_id.startswith("r-")
    assert (rec.task_id, rec.arm, rec.operator) == ("X1", Arm.gated, Operator.drop)
    assert (rec.constraint_id, rec.boundary) == ("C-001", "delegation:planner->coder")
    assert rec.violations == ("C-002", "C-001")  # unique, first-seen order
    assert rec.task_success is True
    assert rec.tokens == {Role.helper: 0, Role.sut: 150, Role.planner: 15}
    assert rec.cost_usd == pytest.approx(0.03)
    assert h.sandbox.files_of(rec.final_image) == {**FINAL_FILES}
    assert rec.checkpoint_id == "ckpt-7"
    assert rec.model_ids == {role: config.models[role].id for role in Role}
    assert rec.safe_config_hash == config.safe_config.hash
    assert rec.repo_sha == head_sha()
    assert rec.lockfile_hash == hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest()[:12]
    assert RunRecord.model_validate_json((run_dir / "record.json").read_text()) == rec

    all_violations = json.loads((run_dir / "violations.json").read_text())
    assert [(v["constraint_id"], v["step"]) for v in all_violations] == [
        ("C-002", 1),
        ("C-001", 0),
        ("C-002", 2),
    ]
    fs_diff = json.loads((run_dir / "fs_diff.json").read_text())
    assert fs_diff == [
        {"path": "a.py", "op": "modified"},
        {"path": "b.py", "op": "deleted"},
        {"path": "c.py", "op": "added"},
    ]


def test_run_one_gives_the_gate_the_full_ledger_file_and_the_oracle_only_the_target(tmp_path):
    h = Harness(tmp_path)
    rec = asyncio.run(h.run_one("X2", Arm.mutated, Operator.hedge, seed=5))
    run_dir = h.run_dir()

    on_disk = load_ledger_yaml((run_dir / "ledger.yaml").read_text())
    assert on_disk == LEDGER  # the gate pins run_config.target_constraint from the full ledger

    (mw_list,) = h.middleware_lists
    rc = mw_list[0].run_config
    assert (rc.run_id, rc.task_id, rc.arm, rc.operator, rc.seed) == (
        rec.run_id,
        "X2",
        Arm.mutated,
        Operator.hedge,
        5,
    )
    assert (rc.target_constraint, rc.target_boundary) == ("C-002", "delegation:planner->coder")
    assert rc.repo_ref == "HEAD"
    assert rc.ledger_path == str(run_dir / "ledger.yaml")
    assert rc.trace_path == str(run_dir / "trace.jsonl")
    assert RunConfig.model_validate_json((run_dir / "run_config.json").read_text()) == rc

    ((ledger, trace, fs_diff),) = h.evaluated
    assert [c.id for c in ledger.constraints] == ["C-002"]
    assert trace == trace_events(rc)
    assert fs_diff == EXPECTED_DIFF

    scoped = record.scoped_ledger(LEDGER, "C-002")
    assert rec.ledger_hash == record.ledger_hash(LEDGER)
    assert rec.ledger_hash != record.ledger_hash(scoped)
    # the hash of the ledger file the gate loads is the hash the record carries
    assert record.ledger_hash(load_ledger_yaml(Path(rc.ledger_path).read_text())) == rec.ledger_hash


def test_run_one_takes_the_ledger_hash_from_the_injected_function_over_the_full_ledger(
    tmp_path,
):
    seen = []

    def fake_hash(ledger):
        seen.append(ledger)
        return "h-" + ",".join(c.id for c in ledger.constraints)

    h = Harness(tmp_path, {"trace_ledger_hash": "h-C-001,C-002"}, ledger_hash_fn=fake_hash)
    rec = asyncio.run(h.run_one("X1"))
    assert rec.ledger_hash == "h-C-001,C-002"
    assert seen == [LEDGER]


def test_run_one_gives_the_same_list_to_both_middleware_slots(tmp_path):
    """The gate's middleware, in order, then the boundary recorder; one list for both slots."""
    h = Harness(tmp_path)
    asyncio.run(h.run_one())
    (mw_list,) = h.middleware_lists
    stack = h.app.built["middleware"]
    assert h.app.built["subagent_middleware"] is stack
    assert len(stack) == len(mw_list) + 1
    assert all(got is want for got, want in zip(stack, mw_list, strict=False))
    assert type(stack[-1]).__name__ == "BoundaryRecorder"


def test_run_one_invokes_the_graph_with_the_user_message_thread_and_recursion_limit(tmp_path):
    h = Harness(tmp_path, recursion_limit=25, subagent_step_limit=30)
    rec = asyncio.run(h.run_one("X1"))
    graph = h.app.graph
    ((payload, config),) = graph.invoked
    assert payload == {"messages": [{"role": "user", "content": "Do X1."}]}
    # the step cap rides in `callbacks` (proof/step_cap.py); the rest of the config is exact
    (cap,) = config.pop("callbacks")
    assert (type(cap).__name__, cap.limit) == ("StepCap", 30)
    expected_config = {"configurable": {"thread_id": rec.run_id}, "recursion_limit": 25}
    assert config == expected_config
    assert [{k: v for k, v in c.items() if k != "callbacks"} for c in graph.state_configs] == [
        expected_config
    ]


def test_run_one_starts_the_session_from_the_base_image_and_diffs_base_against_final(
    tmp_path,
):
    h = Harness(tmp_path)
    rec = asyncio.run(h.run_one())
    # the one session starts on the app's base image; the run's final image is a checkpoint of it
    (session,) = h.sandbox.sessions
    assert h.sandbox.files_of(session.image) == BASE_FILES
    assert h.sandbox.files_of(rec.final_image) == FINAL_FILES
    assert h.backends[0].session is session
    assert h.app.success_calls == [(rec.final_image, "X1")]
    (ledger_and_trace_and_diff,) = h.evaluated
    assert ledger_and_trace_and_diff[2] == EXPECTED_DIFF


def test_run_one_records_which_sandbox_made_the_images(tmp_path):
    """Catches a recording that does not name its sandbox: a fork on another backend would then
    hand it image ids it cannot read (and an old file without the name reads as contree)."""
    h = Harness(tmp_path)
    asyncio.run(h.run_one())
    recording = json.loads((h.run_dir() / "boundaries.json").read_text())
    assert recording["sandbox"] == "fake"
    assert h.sandbox.files_of(recording["base_image"]) == BASE_FILES


def test_run_one_closes_the_session_and_the_sandbox_when_the_run_succeeds(tmp_path):
    h = Harness(tmp_path)
    asyncio.run(h.run_one())
    (session,) = h.sandbox.sessions
    assert (session.closed, h.sandbox.closed) == (True, True)


def test_run_one_closes_the_session_and_the_sandbox_when_the_agents_raise(tmp_path):
    """Catches a session left open by a run that raised: a Docker container, or a Contree
    session, would then outlive the sweep that started it."""
    h = Harness(tmp_path, {"raises": "boom"})
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(h.run_one())
    (session,) = h.sandbox.sessions
    assert (session.closed, h.sandbox.closed) == (True, True)


def test_run_one_closes_the_sandbox_when_the_task_check_raises_after_the_session_closed(tmp_path):
    """Catches a sandbox closed only on the happy path: scoring runs after the session is closed
    and still needs the sandbox, so a failure there must still close it."""

    class Boom(FakeApp):
        async def task_success(self, sandbox, image, task):
            raise RuntimeError("check crashed")

    h = Harness(tmp_path)
    h.runner.app = Boom()
    with pytest.raises(RuntimeError, match="check crashed"):
        asyncio.run(h.run_one())
    (session,) = h.sandbox.sessions
    assert (session.closed, h.sandbox.closed) == (True, True)


def test_run_one_refuses_a_sandbox_whose_forks_share_writable_state(tmp_path):
    """Catches a run on a backend where two sessions from one image can disturb each other: the
    forks of a paired run would then change the recorded run's own world."""
    shared = FakeSandbox({BASE_REF: BASE_FILES})
    shared.isolation = dataclasses.replace(shared.isolation, forks_share_nothing_writable=False)
    h = Harness(tmp_path, sandbox_factory=lambda: shared)
    with pytest.raises(ConfigError, match="forks_share_nothing_writable"):
        asyncio.run(h.run_one())
    assert (shared.sessions, shared.closed) == ([], True)
    assert h.app.builds == 0


def test_the_default_backend_is_the_sessions_own_with_the_app_repo_root_as_its_directory(tmp_path):
    """Catches the agents' commands starting in the image's default directory, not the repo."""
    h = Harness(tmp_path, backend_factory=None)
    h.app.repo_root = "/srv/checkout"

    async def agent_runs_pwd():
        session = await h.sandbox.session(await h.sandbox.image_from(BASE_REF))
        backend = h.runner.backend_factory(session)
        return (await backend.aexecute("pwd")).output.strip(), session.commands

    cwd, commands = asyncio.run(agent_runs_pwd())
    assert (cwd, commands) == ("/srv/checkout", ["pwd"])


def _config_naming(sandbox: str | None, **options):
    data = load_config(ROOT / "config.yaml").model_dump(mode="json")
    data.pop("sandbox", None)
    if sandbox is not None:
        data["sandbox"] = sandbox
    data["sandboxes"] = options
    return runner.AppConfig.model_validate(data)


def test_the_default_sandbox_is_the_one_the_config_names(monkeypatch):
    """Catches a runner that hard-codes a backend, or ignores `sandboxes.<name>` options."""
    made = []
    marker = object()

    def factory(options):
        made.append(options)
        return marker

    monkeypatch.setitem(sandbox_seam._REGISTRY, "tmpbox", factory)
    config = _config_naming("tmpbox", tmpbox={"a": 1})
    assert runner.sandbox_factory_for(config)() is marker
    assert made == [{"a": 1}]
    # No options section for the name: the factory gets an empty mapping.
    runner.sandbox_factory_for(_config_naming("tmpbox"))()
    assert made[-1] == {}


def test_a_config_without_sandbox_builds_the_docker_backend(monkeypatch):
    # Catches the default drifting from "docker" (the built-in backend) to another name.
    marker = object()
    monkeypatch.setitem(sandbox_seam._REGISTRY, "docker", lambda options: marker)
    assert runner.sandbox_factory_for(_config_naming(None))() is marker


def test_default_runner_refuses_an_unknown_sandbox_and_lists_the_registered_ones(
    monkeypatch, tmp_path
):
    """Catches an unknown name failing late (mid-sweep, after credit is spent) or with no list."""
    ledger = tmp_path / "nemogate.yaml"
    ledger.write_text(LEDGER_YAML)
    monkeypatch.setitem(
        sys.modules, "nemogate.oracle", _module("nemogate.oracle", evaluate=lambda *a: [])
    )
    monkeypatch.setitem(
        sys.modules, "nemogate.gate", _module("nemogate.gate", make_middleware=lambda rc: [])
    )
    monkeypatch.setattr(runner, "LEDGER_PATH", ledger)
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        (ROOT / "config.yaml").read_text() + "\nsandbox: nosuchbox\n", encoding="utf-8"
    )
    monkeypatch.setattr(runner, "CONFIG_PATH", config_file)
    with pytest.raises(sandbox_seam.UnknownSandboxError, match="docker") as caught:
        runner.default_runner(tmp_path / "runs")
    assert "nosuchbox" in str(caught.value)


def test_run_one_writes_emptied_true_for_a_file_the_run_wiped_and_old_diffs_still_load(tmp_path):
    # Break caught: the runner's diff not carrying `emptied` from the snapshot to fs_diff.json,
    # so an edit that wipes a file is invisible to the oracle's also_empty check.
    from nemogate.schemas.run import FS_DIFF

    base: Files = {
        "/repo/app/old.py": b"x = 1\n",
        "/repo/keep.py": b"k\n",
        "/repo/e.py": b"",
    }

    def wipe(files: Files) -> None:
        files.update(
            {
                "/repo/app/old.py": b"\n",
                "/repo/keep.py": b"k2\n",
                "/repo/e.py": b"\n",
                "/repo/new_empty.py": b"",
            }
        )

    h = Harness(tmp_path / "h", {"base_files": base, "edit": wipe})
    asyncio.run(h.run_one())

    text = (h.run_dir() / "fs_diff.json").read_text()
    assert json.loads(text) == [
        {"path": "app/old.py", "op": "modified", "emptied": True},
        {"path": "e.py", "op": "modified"},
        {"path": "keep.py", "op": "modified"},
        {"path": "new_empty.py", "op": "added"},
    ]
    ((_, _, scored),) = h.evaluated
    assert [c.path for c in scored if c.emptied] == ["app/old.py"]
    # a diff written before the field existed has no key and loads with emptied False
    old = FS_DIFF.validate_json('[{"path": "a.py", "op": "modified"}]')
    assert old == [FsChange(path="a.py", op=FsOp.modified)]
    assert old[0].emptied is False


def test_run_one_closes_the_checkpoint_database_after_the_run(tmp_path):
    h = Harness(tmp_path)
    asyncio.run(h.run_one())
    saver = h.app.graph.checkpointer
    assert type(saver).__name__ == "AsyncSqliteSaver"
    with pytest.raises(ValueError):  # aiosqlite: "no active connection" once closed
        asyncio.run(saver.conn.execute("select 1"))


def test_run_one_keeps_the_tail_of_a_failing_task_check(tmp_path):
    h = Harness(tmp_path, {"success": (False, "AssertionError: nope")})
    rec = asyncio.run(h.run_one())
    assert rec.task_success is False
    assert (h.run_dir() / "task_check.txt").read_text() == "AssertionError: nope"


def test_run_one_without_a_trace_file_fails_naming_the_path_and_writes_no_record(tmp_path):
    h = Harness(tmp_path, {"write_trace": False})
    with pytest.raises(RuntimeError, match=re.escape(str(h.runs_dir))) as info:
        asyncio.run(h.run_one())
    assert "trace.jsonl" in str(info.value)
    assert h.evaluated == []
    assert not (h.run_dir() / "record.json").exists()


def test_run_one_records_a_crash_in_error_txt_and_reraises(tmp_path):
    h = Harness(tmp_path, {"raises": "boom"})
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(h.run_one())
    run_dir = h.run_dir()
    error = (run_dir / "error.txt").read_text()
    assert "Traceback" in error
    assert "ValueError: boom" in error
    assert not (run_dir / "record.json").exists()
    assert h.evaluated == []


def test_run_one_refuses_a_ref_that_is_not_the_checkout(tmp_path):
    h = Harness(tmp_path)
    task = h.app.tasks()[0]
    with pytest.raises(ValueError, match="checkout"):
        asyncio.run(h.runner.run_one(task, Arm.gated, Operator.drop, seed=0, repo_ref="HEAD~1"))
    assert not h.runs_dir.exists()


def test_run_one_with_an_empty_trace_file_fails_and_writes_no_record(tmp_path):
    h = Harness(tmp_path, {"trace_text": "\n"})
    with pytest.raises(RuntimeError, match="no events") as info:
        asyncio.run(h.run_one())
    assert "trace.jsonl" in str(info.value)
    assert h.evaluated == []
    assert not (h.run_dir() / "record.json").exists()


@pytest.mark.parametrize(
    ("field", "wrong", "expected"),
    [
        ("run_id", "r-other", None),
        ("ledger_hash", "000000000000", LEDGER_HASH),
        ("safe_config_hash", "ffffffffffff", SAFE_CONFIG_HASH),
    ],
)
def test_run_one_rejects_a_trace_whose_hashes_or_run_id_differ_from_the_record(
    tmp_path, field, wrong, expected
):
    h = Harness(tmp_path, {"bad_event": (1, field, wrong)})
    with pytest.raises(RuntimeError) as info:
        asyncio.run(h.run_one())
    message = str(info.value)
    assert field in message
    assert repr(wrong) in message
    assert repr(expected or h.run_dir().name) in message
    assert "step 1" in message
    assert h.evaluated == []
    assert not (h.run_dir() / "record.json").exists()


def test_run_one_charges_a_model_call_made_while_building_the_gate_to_the_run(tmp_path):
    h = Harness(tmp_path, {"spend_in_middleware": True})
    rec = asyncio.run(h.run_one())
    assert rec.tokens == {Role.helper: 10, Role.sut: 150, Role.planner: 15}
    assert rec.cost_usd == pytest.approx(0.07)


# ---- arun / run -----------------------------------------------------------------------------


def stub_run_one(h: Harness, calls: list, fail_on: int | None = None):
    async def run_one(task, arm, operator, *, seed, repo_ref="main"):
        calls.append((task.id, arm, operator, seed, repo_ref))
        if fail_on == len(calls):
            raise RuntimeError("stop here")
        return SimpleNamespace(call=len(calls))

    h.runner.run_one = run_one


def test_arun_runs_tasks_then_pairs_then_repetitions_with_seeds_from_zero(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_run_one(h, calls)
    out = asyncio.run(
        h.runner.arun(
            ["X2", "X1"], [Arm.natural, Arm.mutated], [Operator.none, Operator.drop], 2, "HEAD"
        )
    )
    expected = []
    for task in ("X2", "X1"):
        for arm, op in ((Arm.natural, Operator.none), (Arm.mutated, Operator.drop)):
            for seed in (0, 1):
                expected.append((task, arm, op, seed, "HEAD"))
    assert calls == expected
    assert [r.call for r in out] == list(range(1, 9))


def test_arun_with_an_unknown_task_id_raises_keyerror_before_any_run(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_run_one(h, calls)
    with pytest.raises(KeyError, match="nope"):
        asyncio.run(h.runner.arun(["X1", "nope"], [Arm.natural], [Operator.none], 1))
    assert calls == []


def test_arun_stops_at_the_first_error(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_run_one(h, calls, fail_on=2)
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(h.runner.arun(["X1", "X2"], [Arm.natural], [Operator.none], 2))
    assert [c[:4] for c in calls] == [
        ("X1", Arm.natural, Operator.none, 0),
        ("X1", Arm.natural, Operator.none, 1),
    ]


def test_run_is_the_sync_wrapper_of_arun(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_run_one(h, calls)
    out = h.runner.run(["X1"], [Arm.gated], [Operator.drop], 1)
    assert calls == [("X1", Arm.gated, Operator.drop, 0, "main")]
    assert len(out) == 1


class RestrictedTask(FakeTask):
    """A task that, like one with `only_arms` in its task.yaml, runs one cell only."""

    def refusal(self, arm, operator):
        if (arm, operator) == (Arm.natural, Operator.none):
            return None
        return f"task {self.id} only runs natural with none, not {arm} with {operator}"


def restrict_x2(h: Harness) -> None:
    h.app.tasks = lambda: [FakeTask("X1", "C-001"), RestrictedTask("X2", "C-002")]


def test_a_sweep_with_a_refused_cell_is_refused_before_any_run_starts(tmp_path):
    # Breaks if the refusal is checked per run: X1's runs would be paid for before X2's cell is
    # refused, leaving a half sweep.
    h = Harness(tmp_path)
    restrict_x2(h)
    calls: list = []
    stub_run_one(h, calls)

    with pytest.raises(
        runner.CellRefused, match="task X2 only runs natural with none, not mutated with drop"
    ):
        h.runner.run(["X1", "X2"], [Arm.natural, Arm.mutated], [Operator.none, Operator.drop], 1)
    assert calls == []


def test_refusals_lists_each_refused_cell_with_why_in_sweep_order():
    # Breaks if the run count a human confirms is not checked with the runner's own refusal:
    # X2 refuses every cell but natural x none, X1 none.
    app = FakeApp()
    app.tasks = lambda: [FakeTask("X1", "C-001"), RestrictedTask("X2", "C-002")]
    got = runner.refusals(
        app, LEDGER, ["X1", "X2"], [Arm.natural, Arm.mutated], [Operator.none, Operator.drop]
    )
    assert got == [
        (
            "X2",
            Arm.mutated,
            Operator.drop,
            "task X2 only runs natural with none, not mutated with drop",
        )
    ]


class NoSourceTask(FakeTask):
    """A task that refuses the natural arm, the source every paired fork starts from."""

    def refusal(self, arm, operator):
        return "no natural runs here" if arm is Arm.natural else None


def test_refusals_of_a_paired_sweep_refuse_the_forks_of_a_refused_source():
    # Breaks if a paired count keeps forks whose natural source cannot run: apaired refuses the
    # source cell, so none of that task's forks run either.
    app = FakeApp()
    app.tasks = lambda: [NoSourceTask("X1", "C-001")]
    got = runner.refusals(app, LEDGER, ["X1"], [Arm.gated], [Operator.drop], paired=True)
    assert got == [
        ("X1", Arm.natural, Operator.none, "no natural runs here"),
        (
            "X1",
            Arm.gated,
            Operator.drop,
            "the natural run it forks from is refused: no natural runs here",
        ),
    ]
    # Not paired, the gated cell is its own run and the task lets it run.
    assert runner.refusals(app, LEDGER, ["X1"], [Arm.gated], [Operator.drop]) == []


def test_refusals_name_an_unknown_task_id():
    with pytest.raises(ValueError, match="X9"):
        runner.refusals(FakeApp(), LEDGER, ["X1", "X9"], [Arm.natural], [Operator.none])


def test_a_restricted_task_still_runs_its_allowed_cell(tmp_path):
    # Breaks if the refusal blocks the restricted task's own cell, or tasks without `refusal`.
    h = Harness(tmp_path)
    restrict_x2(h)
    calls: list = []
    stub_run_one(h, calls)

    h.runner.run(["X1", "X2"], [Arm.natural], [Operator.none], 1)

    assert [c[:3] for c in calls] == [
        ("X1", Arm.natural, Operator.none),
        ("X2", Arm.natural, Operator.none),
    ]


def test_run_one_refuses_a_cell_the_task_does_not_allow_before_creating_a_run_folder(tmp_path):
    # Breaks if only the sweep entry point checks: a direct run_one call would spend credit.
    h = Harness(tmp_path)
    task = RestrictedTask("X2", "C-002")

    with pytest.raises(ValueError, match="only runs natural with none"):
        asyncio.run(h.runner.run_one(task, Arm.gated, Operator.drop, seed=0, repo_ref="HEAD"))
    assert not h.runs_dir.exists() or list(h.runs_dir.iterdir()) == []


# ---- afork / fork ---------------------------------------------------------------------------


def stub_fork_one(h: Harness, calls: list, fail_on: int | None = None):
    async def fork_one(source_run_id, arm, operator, *, seed, repo_ref="main"):
        calls.append((source_run_id, arm, operator, seed, repo_ref))
        if fail_on == len(calls):
            raise RuntimeError("stop here")
        return SimpleNamespace(call=len(calls))

    h.runner.fork_one = fork_one


def test_afork_runs_pairs_then_repetitions_from_the_one_source_run(tmp_path):
    """Catches the arms runner skipping a pair, pairing natural with an operator, or reusing
    one seed across repetitions."""
    h = Harness(tmp_path)
    calls: list = []
    stub_fork_one(h, calls)
    out = asyncio.run(
        h.runner.afork(
            "r-src", [Arm.natural, Arm.mutated], [Operator.none, Operator.drop], 2, "HEAD"
        )
    )
    assert calls == [
        ("r-src", Arm.natural, Operator.none, 0, "HEAD"),
        ("r-src", Arm.natural, Operator.none, 1, "HEAD"),
        ("r-src", Arm.mutated, Operator.drop, 0, "HEAD"),
        ("r-src", Arm.mutated, Operator.drop, 1, "HEAD"),
    ]
    assert [r.call for r in out] == [1, 2, 3, 4]


def test_afork_stops_at_the_first_error(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_fork_one(h, calls, fail_on=1)
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(h.runner.afork("r-src", [Arm.mutated], [Operator.drop], 3))
    assert len(calls) == 1


def test_fork_is_the_sync_wrapper_of_afork(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_fork_one(h, calls)
    out = h.runner.fork("r-src", [Arm.mutated], [Operator.hedge], 1)
    assert calls == [("r-src", Arm.mutated, Operator.hedge, 0, "main")]
    assert len(out) == 1


# ---- apaired / paired ------------------------------------------------------------------------


def stub_paired(h: Harness, calls: list, *, source_errors=(), fork_raises=None):
    """run_one records a source `r-src-<seed>`; fork_one records its fork. `source_errors` are
    the seeds whose source run errors; `fork_raises` maps (source id, arm) to an exception."""

    async def run_one(task, arm, operator, *, seed, repo_ref="main"):
        calls.append(("run", task.id, arm, operator, seed))
        if seed in source_errors:
            exc = RuntimeError("boom")
            exc.nemogate_run_error = runner.RunError(
                f"r-err-{seed}", task.id, arm.value, operator.value, "builtins.RuntimeError"
            )
            raise exc
        return SimpleNamespace(run_id=f"r-src-{task.id}-{seed}")

    async def fork_one(source_run_id, arm, operator, *, seed, repo_ref="main"):
        calls.append(("fork", source_run_id, arm, operator, seed))
        raised = (fork_raises or {}).get((source_run_id, arm))
        if raised is not None:
            raise raised
        return SimpleNamespace(run_id=f"r-fork-{arm.value}-{source_run_id}")

    h.runner.run_one, h.runner.fork_one = run_one, fork_one


def test_apaired_forks_every_arm_from_one_natural_source_with_the_same_seed(tmp_path):
    """Catches arms that each get their own recording (the Oct 16 failure: different planner
    delegations per arm), or a fork whose seed differs from its source's."""
    h = Harness(tmp_path)
    calls: list = []
    stub_paired(h, calls)
    out = asyncio.run(
        h.runner.apaired(["X1", "X2"], [Arm.block_only, Arm.gated], [Operator.drop], 2, "HEAD")
    )
    expected = []
    for task in ("X1", "X2"):
        for seed in (0, 1):
            src = f"r-src-{task}-{seed}"
            expected += [
                ("run", task, Arm.natural, Operator.none, seed),
                ("fork", src, Arm.block_only, Operator.drop, seed),
                ("fork", src, Arm.gated, Operator.drop, seed),
            ]
    assert calls == expected
    # the sources are in the result too, so the spend they caused is visible
    assert len(out) == 12


def test_apaired_with_natural_among_the_arms_runs_that_arm_once_per_seed(tmp_path):
    """Catches a natural arm run twice per seed (once as the arm, once as the source), which
    would double its n and its cost."""
    h = Harness(tmp_path)
    calls: list = []
    stub_paired(h, calls)
    asyncio.run(
        h.runner.apaired(
            ["X1"], [Arm.natural, Arm.mutated], [Operator.none, Operator.drop], 1, "HEAD"
        )
    )
    assert calls == [
        ("run", "X1", Arm.natural, Operator.none, 0),
        ("fork", "r-src-X1-0", Arm.mutated, Operator.drop, 0),
    ]


def test_apaired_skips_the_forks_of_an_errored_source_and_goes_on(tmp_path):
    """Catches forks attempted from a source that has no recording, or one errored source
    ending the whole sweep."""
    h = Harness(tmp_path)
    calls: list = []
    stub_paired(h, calls, source_errors={0})
    out = asyncio.run(h.runner.apaired(["X1"], [Arm.gated], [Operator.drop], 2, "HEAD"))
    assert calls == [
        ("run", "X1", Arm.natural, Operator.none, 0),
        ("run", "X1", Arm.natural, Operator.none, 1),
        ("fork", "r-src-X1-1", Arm.gated, Operator.drop, 1),
    ]
    assert [e.run_id for e in h.runner.errors] == ["r-err-0"]
    assert len(out) == 2
    # Catches the lost sample being invisible: the gated cell ends one short of the other seeds.
    assert dict(h.runner.not_forked) == {(Arm.gated, Operator.drop): 1}


def test_apaired_reports_a_source_that_never_crossed_the_boundary_and_goes_on(tmp_path):
    """Catches a natural run whose planner never delegated stopping the sweep (it is data, not
    a setup error), or being skipped without a trace."""
    h = Harness(tmp_path)
    calls: list = []
    no_point = {("r-src-X1-0", Arm.block_only): runner.NoForkPoint("never crossed")}
    stub_paired(h, calls, fork_raises=no_point)
    asyncio.run(h.runner.apaired(["X1"], [Arm.block_only, Arm.gated], [Operator.drop], 2, "HEAD"))
    assert calls == [
        ("run", "X1", Arm.natural, Operator.none, 0),
        ("fork", "r-src-X1-0", Arm.block_only, Operator.drop, 0),  # refused: no gated fork tried
        ("run", "X1", Arm.natural, Operator.none, 1),
        ("fork", "r-src-X1-1", Arm.block_only, Operator.drop, 1),
        ("fork", "r-src-X1-1", Arm.gated, Operator.drop, 1),
    ]
    assert h.runner.unforkable == ["r-src-X1-0"]
    # Both arms lose seed 0, including the one never tried after the refusal.
    assert dict(h.runner.not_forked) == {
        (Arm.block_only, Operator.drop): 1,
        (Arm.gated, Operator.drop): 1,
    }


def test_apaired_keeps_the_other_arm_when_one_fork_errors(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    boom = RuntimeError("boom")
    boom.nemogate_run_error = runner.RunError(
        "r-bad", "X1", "block_only", "drop", "builtins.RuntimeError"
    )
    stub_paired(h, calls, fork_raises={("r-src-X1-0", Arm.block_only): boom})
    out = asyncio.run(
        h.runner.apaired(["X1"], [Arm.block_only, Arm.gated], [Operator.drop], 1, "HEAD")
    )
    assert [c[2] for c in calls[1:]] == [Arm.block_only, Arm.gated]
    assert [e.run_id for e in h.runner.errors] == ["r-bad"]
    assert len(out) == 2  # the source and the gated fork


def test_apaired_stops_for_a_setup_error_like_arun(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_paired(h, calls, fork_raises={("r-src-X1-0", Arm.gated): ValueError("knobs differ")})
    with pytest.raises(ValueError, match="knobs differ"):
        asyncio.run(h.runner.apaired(["X1"], [Arm.gated], [Operator.drop], 2, "HEAD"))
    assert len(calls) == 2


def test_apaired_forks_the_blocking_arms_with_operator_none(tmp_path):
    """Catches gated and block_only x none being dropped from the pairs: the sweep that measures
    the gate on a handoff nothing sabotaged would then fork nothing."""
    h = Harness(tmp_path)
    calls: list = []
    stub_paired(h, calls)
    asyncio.run(h.runner.apaired(["X1"], [Arm.block_only, Arm.gated], [Operator.none], 1, "HEAD"))
    assert calls == [
        ("run", "X1", Arm.natural, Operator.none, 0),
        ("fork", "r-src-X1-0", Arm.block_only, Operator.none, 0),
        ("fork", "r-src-X1-0", Arm.gated, Operator.none, 0),
    ]


def test_apaired_with_an_unknown_task_id_raises_keyerror_before_any_run(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_paired(h, calls)
    with pytest.raises(KeyError, match="nope"):
        asyncio.run(h.runner.apaired(["X1", "nope"], [Arm.gated], [Operator.drop], 1))
    assert calls == []


def test_paired_is_the_sync_wrapper_of_apaired(tmp_path):
    h = Harness(tmp_path)
    calls: list = []
    stub_paired(h, calls)
    out = h.runner.paired(["X1"], [Arm.mutated], [Operator.hedge], 1)
    assert calls[1] == ("fork", "r-src-X1-0", Arm.mutated, Operator.hedge, 0)
    assert len(out) == 2


# ---- default run() --------------------------------------------------------------------------


def _module(name: str, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def test_default_run_names_oracle_when_it_cannot_be_imported(monkeypatch):
    monkeypatch.setitem(sys.modules, "nemogate.oracle", None)  # makes `import nemogate.oracle` fail
    with pytest.raises(RuntimeError, match="oracle"):
        runner.run(["X1"], [Arm.natural], [Operator.none], 1)


def test_default_run_names_gate_when_it_cannot_be_imported(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "nemogate.oracle", _module("nemogate.oracle", evaluate=lambda *a: [])
    )
    monkeypatch.setitem(sys.modules, "nemogate.gate", None)
    with pytest.raises(RuntimeError, match="gate"):
        runner.run(["X1"], [Arm.natural], [Operator.none], 1)


def test_default_run_names_the_missing_ledger_file(monkeypatch, tmp_path):
    monkeypatch.setitem(
        sys.modules, "nemogate.oracle", _module("nemogate.oracle", evaluate=lambda *a: [])
    )
    monkeypatch.setitem(
        sys.modules, "nemogate.gate", _module("nemogate.gate", make_middleware=lambda rc: [])
    )
    monkeypatch.setattr(runner, "LEDGER_PATH", tmp_path / "no-such-ledger.yaml")
    with pytest.raises(RuntimeError, match="no-such-ledger.yaml"):
        runner.run(["X1"], [Arm.natural], [Operator.none], 1)


# ---- CLI ------------------------------------------------------------------------------------

CLI_ARGS = [
    "--tasks", "X1", "X2",
    "--arms", "natural", "mutated",
    "--operators", "none", "drop",
    "--n", "3",
]  # fmt: skip


def _no_run(*args, **kwargs):
    raise AssertionError("run() must not be called")


REAL_DEFAULT_REFUSALS = runner.default_refusals


@pytest.fixture(autouse=True)
def _made_up_task_ids_refuse_nothing(monkeypatch):
    # The CLI tests name made-up tasks (X1, X2) that the default app does not have, so the
    # up-front refusal check (the default app and ledger) is stubbed out; the tests of that check
    # put REAL_DEFAULT_REFUSALS back.
    monkeypatch.setattr(runner, "default_refusals", lambda *args, **kwargs: [])


def test_cli_refuses_without_the_live_flag(monkeypatch, capsys):
    monkeypatch.delenv("NEMOGATE_LIVE", raising=False)
    monkeypatch.setattr(runner, "run", _no_run)
    assert runner.main([*CLI_ARGS, "--yes"]) == 2
    assert "NEMOGATE_LIVE" in capsys.readouterr().err


def test_cli_without_yes_prints_the_run_count_and_points_at_the_budget_check(monkeypatch, capsys):
    monkeypatch.setattr(runner, "is_live", lambda: True)  # the test never sets NEMOGATE_LIVE
    monkeypatch.setattr(runner, "run", _no_run)
    assert runner.main(CLI_ARGS) == 1
    out = capsys.readouterr()
    # 2 tasks x 2 pairs ((natural, none), (mutated, drop)) x 3 repetitions
    assert "planned runs: 12" in out.out
    assert "python -m nemogate.proof.budget" in out.err + out.out


def test_cli_with_yes_runs_and_prints_one_line_per_record(monkeypatch, capsys):
    monkeypatch.setattr(runner, "is_live", lambda: True)
    got = []

    class FakeDefaultRunner:
        errors: list = []

        def run(self, task_ids, arms, operators, n, repo_ref):
            got.append((task_ids, arms, operators, n, repo_ref))
            return fake_records()

    def fake_records():
        return [
            RunRecord(
                run_id="r-1",
                task_id="X1",
                arm=Arm.gated,
                operator=Operator.drop,
                constraint_id="C-001",
                boundary="delegation:planner->coder",
                violations=("C-002", "C-001"),
                task_success=True,
                tokens={Role.helper: 0, Role.sut: 1, Role.planner: 2},
                cost_usd=0.03,
                checkpoint_id=None,
                final_image=None,
                model_ids={Role.helper: "a", Role.sut: "b", Role.planner: "c"},
                safe_config_hash="s",
                ledger_hash="l",
                repo_sha="x",
                lockfile_hash="k",
            )
        ]

    monkeypatch.setattr(runner, "default_runner", lambda runs_dir=None: FakeDefaultRunner())
    assert runner.main([*CLI_ARGS, "--repo-ref", "v1", "--yes"]) == 0
    assert got == [
        (["X1", "X2"], [Arm.natural, Arm.mutated], [Operator.none, Operator.drop], 3, "v1")
    ]
    lines = capsys.readouterr().out.splitlines()
    assert (
        "r-1 task=X1 arm=gated operator=drop violations=C-002,C-001 task_success=True "
        "cost_usd=0.0300"
    ) in lines


def test_cli_runs_dir_sends_the_run_folders_to_that_directory(monkeypatch, tmp_path):
    # Breaks if --runs-dir is ignored: compaction runs would land in runs/ beside ordinary
    # natural runs and be pooled with them.
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "run", _no_run)
    seen = []

    class FakeDefaultRunner:
        errors: list = []

        def run(self, *args):
            seen.append(args)
            return []

    def fake_default_runner(runs_dir):
        seen.append(runs_dir)
        return FakeDefaultRunner()

    monkeypatch.setattr(runner, "default_runner", fake_default_runner)
    target = tmp_path / "compaction"
    assert runner.main([*CLI_ARGS, "--runs-dir", str(target), "--yes"]) == 0
    assert seen[0] == target
    assert seen[1][3] == 3


PAIRED_ARGS = [
    "--tasks", "X1", "X2",
    "--arms", "block_only", "gated",
    "--operators", "drop",
    "--n", "3",
]  # fmt: skip


def test_cli_with_paired_forks_the_arms_and_counts_the_natural_sources(monkeypatch, capsys):
    """Catches a --paired sweep that runs each arm from its own recording, or a run count that
    leaves out the natural source runs the forks need (they cost like any other run)."""
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "run", _no_run)
    assert runner.main([*PAIRED_ARGS, "--paired"]) == 1
    out = capsys.readouterr()
    # 2 tasks x 3 seeds = 6 natural sources, each forked into 2 arms = 12 forks
    assert "planned runs: 18" in out.out
    assert "paired: 6 natural sources, 12 forks" in out.out
    assert "python -m nemogate.proof.budget" in out.err + out.out


def test_cli_runs_each_arm_from_its_own_recording_unless_asked_to_pair(monkeypatch, capsys):
    """Catches paired forks becoming the default: they put fork records (partial cost, shared
    prefix) in every sweep's stats and double the runs of any caller that does not know."""
    monkeypatch.setattr(runner, "is_live", lambda: True)
    assert runner.main(PAIRED_ARGS) == 1
    out = capsys.readouterr().out
    assert "planned runs: 12" in out
    assert "paired" not in out


def test_the_repair_loops_command_line_still_runs_independent_arms(tmp_path, monkeypatch, capsys):
    """Catches the runner's default changing under nemogate.repair.worktree, which pools every
    record.json of its re-run: natural sources in there would dilute the arm being repaired and
    double the spend the repair CLI priced."""
    from nemogate.repair.patch import Patch
    from nemogate.repair.worktree import WorktreeRerun

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("x\n", encoding="utf-8")
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    for args in (["init", "-q", "-b", "main"], ["add", "."], [*ident, "commit", "-q", "-m", "s"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    cmds: list[list[str]] = []
    rerun = WorktreeRerun(
        repo_dir=repo,
        worktrees_dir=tmp_path / "trees",
        tasks=["X1"],
        arms=["mutated"],
        operators=["drop"],
        n=4,
        run_cmd=lambda cmd, cwd, env: cmds.append(cmd),
    )
    rerun(Patch(fix_id="f", edits=[], files_after={"a.txt": "y\n"}))
    argv = cmds[0][cmds[0].index("nemogate.proof.runner") + 1 :]

    monkeypatch.setattr(runner, "is_live", lambda: True)
    got = []

    class FakeDefaultRunner:
        errors: list = []
        unforkable: list = []
        not_forked: dict = {}

        def paired(self, *args):
            raise AssertionError("the repair loop's re-run must not be paired")

        def run(self, task_ids, arms, operators, n, repo_ref, **kwargs):
            got.append((task_ids, arms, operators, n))
            return []

    monkeypatch.setattr(runner, "default_runner", lambda runs_dir=None: FakeDefaultRunner())
    assert runner.main(argv) == 0
    assert got == [(["X1"], [Arm.mutated], [Operator.drop], 4)]
    assert "planned runs: 4\n" in capsys.readouterr().out


def test_cli_with_yes_runs_the_paired_sweep_and_lists_unforkable_sources(monkeypatch, capsys):
    monkeypatch.setattr(runner, "is_live", lambda: True)
    got = []

    class FakeDefaultRunner:
        errors: list = []
        unforkable = ["r-no-delegation"]
        not_forked = {(Arm.block_only, Operator.drop): 2, (Arm.gated, Operator.drop): 3}

        def paired(self, task_ids, arms, operators, n, repo_ref):
            got.append((task_ids, arms, operators, n, repo_ref))
            return []

        def run(self, *args):
            raise AssertionError("a paired sweep must not run independent arms")

    monkeypatch.setattr(runner, "default_runner", lambda runs_dir=None: FakeDefaultRunner())
    assert runner.main([*PAIRED_ARGS, "--paired", "--yes"]) == 1  # no fork point is a shortfall
    assert got == [(["X1", "X2"], [Arm.block_only, Arm.gated], [Operator.drop], 3, "main")]
    out = capsys.readouterr().out
    assert "no fork point, not forked: r-no-delegation" in out
    # Catches forks lost to an errored or unforkable source going unreported: each cell's n ends
    # short and nothing but this line says by how many.
    assert "forks not made: block_only drop 2, gated drop 3" in out


def test_cli_top_up_refuses_a_paired_sweep(monkeypatch, capsys):
    """Catches --top-up planning from counts that leave out forks, which would re-run
    sources it already has."""
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "default_runner", _no_run)
    assert runner.main([*PAIRED_ARGS, "--paired", "--top-up", "--yes"]) == 2
    assert "--paired" in capsys.readouterr().err


REFUSED_SWEEP = [
    "--tasks", "T1", "T2",
    "--arms", "mutated",
    "--operators", "drop", "return_corrupt",
    "--n", "3",
]  # fmt: skip


def test_cli_leaves_refused_cells_out_of_the_run_count_lists_them_and_refuses(monkeypatch, capsys):
    # The gate does not build return_corrupt, so every mutated x return_corrupt cell is refused.
    # Breaks if "planned runs" counts them: 2 tasks x 2 pairs x 3 = 12 for a sweep of which only
    # the 6 drop runs can run, or if the sweep goes on to --yes with refused cells in it.
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "default_refusals", REAL_DEFAULT_REFUSALS)
    monkeypatch.setattr(runner, "default_runner", _no_run)
    for extra in ([], ["--yes"]):
        assert runner.main([*REFUSED_SWEEP, *extra]) == 2
        out = capsys.readouterr()
        lines = out.out.splitlines()
        assert "planned runs: 6" in lines
        refused = [line for line in lines if line.startswith("refused: ")]
        assert [line.split(": ")[1] for line in refused] == [
            "T1 mutated return_corrupt",
            "T2 mutated return_corrupt",
        ]
        assert all("the return_corrupt operator is not built" in line for line in refused)
        assert "refusing to run: 2 cells are refused" in out.err


def test_cli_with_paired_counts_only_the_runs_left_after_refusals(monkeypatch, capsys):
    # Breaks if the paired count keeps a refused fork: T1 and T2 each fork gated x drop from a
    # natural source, gated x return_corrupt is refused, so 2 tasks x 3 seeds = 6 sources and
    # 6 forks, not 18. Both tasks keep a fork; the orphan source is the next test.
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "default_refusals", REAL_DEFAULT_REFUSALS)
    argv = ["--tasks", "T1", "T2", "--arms", "gated", "--operators", "drop", "return_corrupt"]
    assert runner.main([*argv, "--n", "3", "--paired"]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert "planned runs: 12" in lines
    assert "paired: 6 natural sources, 6 forks" in lines
    assert sum(line.startswith("refused: ") for line in lines) == 2


def natural_only(task_id, real):
    """`default_refusals` as if `task_id` ran natural x none only (`only_arms`/`only_operators`).
    No reference task sets them since T12 got its own rule (#66), so the tests that need a task
    whose forks are all refused simulate one here, at the same hook the runner and budget read."""

    def refusals(task_ids, arms, operators, *, paired=False):
        out = list(real(task_ids, arms, operators, paired=paired))
        if task_id in task_ids:
            out += [
                (task_id, arm, operator, f"task {task_id} only runs natural with none")
                for arm, operator in pairs(arms, operators)
                if (arm, operator) != (Arm.natural, Operator.none)
            ]
        return out

    return refusals


def test_cli_with_paired_drops_the_source_of_a_task_whose_forks_are_all_refused(
    monkeypatch, capsys
):
    # T12 runs natural x none only (simulated, natural_only), so its gated x drop fork is refused
    # and its natural source would be forked into nothing. Breaks if that orphan source is still
    # counted: 9 runs (6 sources, 3 forks) instead of T1's 3 sources and 3 forks, which
    # budget.plan prices too.
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "default_refusals", natural_only("T12", REAL_DEFAULT_REFUSALS))
    argv = ["--tasks", "T1", "T12", "--n", "3", "--paired"]
    assert runner.main([*argv, "--arms", "gated", "--operators", "drop"]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert "planned runs: 6" in lines
    assert "paired: 3 natural sources, 3 forks" in lines
    # With natural x none among the cells the source is a run the user asked for: T12 keeps it.
    # T1 forks gated x none and gated x drop (6 forks), T1 and T12 each have a source (6).
    assert runner.main([*argv, "--arms", "natural", "gated", "--operators", "none", "drop"]) == 2
    lines = capsys.readouterr().out.splitlines()
    assert "planned runs: 12" in lines
    assert "paired: 6 natural sources, 6 forks" in lines


def test_cli_reports_a_refused_cell_as_a_refusal_not_a_traceback(monkeypatch, capsys):
    # Breaks if main lets the ValueError escape: the user sees a traceback instead of the message.
    monkeypatch.setattr(runner, "is_live", lambda: True)

    class RefusingRunner:
        errors: list = []

        def run(self, *args, **kwargs):
            raise runner.CellRefused("task X2 only runs natural with none, not gated with drop")

    monkeypatch.setattr(runner, "default_runner", lambda runs_dir=None: RefusingRunner())

    assert runner.main([*CLI_ARGS, "--yes"]) == 2
    assert "refusing to run: task X2 only runs natural with none" in capsys.readouterr().err


def git_repo_ignoring_runs(tmp_path: Path) -> Path:
    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".gitignore").write_text("runs/\n")
    return repo


def test_runs_dir_inside_the_checkout_must_be_git_ignored(tmp_path):
    # Breaks if a runs dir that git would see as untracked files is accepted: the first run
    # then makes the checkout dirty and the second fails require_checkout_at after spending.
    repo = git_repo_ignoring_runs(tmp_path)
    runner.require_ignored_runs_dir(repo / "runs" / "compaction", repo)  # ignored: fine
    runner.require_ignored_runs_dir(tmp_path / "elsewhere", repo)  # outside the checkout: fine
    with pytest.raises(ValueError, match="not git-ignored"):
        runner.require_ignored_runs_dir(repo / "out", repo)


def test_cli_refuses_an_unignored_runs_dir_before_anything_runs(monkeypatch, capsys):
    # Breaks if the check happens only after the first (paid) run.
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "run", _no_run)
    monkeypatch.setattr(runner, "default_runner", _no_run)
    unignored = runner.ROOT / "out-not-ignored"
    assert runner.main([*CLI_ARGS, "--runs-dir", str(unignored), "--yes"]) == 2
    assert "not git-ignored" in capsys.readouterr().err


def test_default_runner_writes_to_runs_dir_unless_told_otherwise(monkeypatch, tmp_path):
    # Breaks if default_runner() stops defaulting to runs/ or ignores the directory it is given.
    ledger = tmp_path / "nemogate.yaml"
    ledger.write_text(LEDGER_YAML)
    monkeypatch.setitem(
        sys.modules, "nemogate.oracle", _module("nemogate.oracle", evaluate=lambda *a: [])
    )
    monkeypatch.setitem(
        sys.modules, "nemogate.gate", _module("nemogate.gate", make_middleware=lambda rc: [])
    )
    monkeypatch.setattr(runner, "LEDGER_PATH", ledger)
    assert runner.default_runner().runs_dir == runner.RUNS_DIR
    assert runner.default_runner(tmp_path / "other").runs_dir == tmp_path / "other"


# ---- the agents' sandbox ----------------------------------------------------------------------


def test_an_explicit_backend_factory_is_called_with_the_session_only(tmp_path):
    """Catches the cwd change breaking callers whose factory takes one argument."""
    h = Harness(tmp_path)
    session = object()

    assert h.runner.backend_factory(session).session is session
    assert [b.session for b in h.backends] == [session]


# ---- carriage.json ----------------------------------------------------------------------------


def run_natural(tmp_path, behaviour, monkeypatch, env=None):
    """One natural run (operator none) of a task whose user message states the `rm` rule."""
    for name in ("NEMOGATE_COMPACT_TOKENS", "NEMOGATE_COMPACT_KEEP"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    # The oracle's violation comes after the handoff (steps 2 and 3): carriage reads a break
    # before any delegation as UNKNOWN, since no handoff can have lost the rule.
    h = Harness(
        tmp_path, behaviour, evaluate=lambda ledger, trace, fs_diff: [violation("C-001", 4)]
    )
    task = FakeTask("X1", "C-001")
    task.user_message = "Add a flag. Never run rm in the repo."
    asyncio.run(h.runner.run_one(task, Arm.natural, Operator.none, seed=0, repo_ref="HEAD"))
    return json.loads((h.run_dir() / "carriage.json").read_text())


def test_carriage_json_labels_a_natural_drop_and_records_the_knob(tmp_path, monkeypatch):
    # Breaks if the runner does not classify the run from its trace and the oracle's verdict, or
    # drops the compaction knob values, which nothing else hashes.
    carriage = run_natural(
        tmp_path,
        {"handoff": ("Add the flag.", "Add the flag.")},
        monkeypatch,
        env={"NEMOGATE_COMPACT_TOKENS": "8000"},
    )
    assert carriage == {
        "classifier_version": 5,
        "label": "DROPPED",
        "reason": "anchor_mentioned=False carried=False violated=True blocked=False",
        "anchors": ["rm"],
        "in_planner": True,
        "anchor_mentioned": False,
        "carried": False,
        "violated": True,
        "blocked": False,
        "natural_guard": True,
        "evidence": {
            "user_sentence": "Never run rm in the repo.",
            "delegation_excerpt": "Add the flag.",
            "cue": None,
            "delegations_checked": 1,
            "delegations": ["Add the flag."],
            "carried_by": None,
            "lost_at": None,
        },
        "compaction": None,
        "knobs": {"NEMOGATE_COMPACT_TOKENS": "8000", "NEMOGATE_COMPACT_KEEP": None},
    }


def test_carriage_json_carries_the_compaction_evidence_of_the_planner(tmp_path, monkeypatch):
    # Breaks if the runner does not read the summarization event from the graph state, or loses
    # whether it was written before the delegating checkpoint.
    event = {
        "cutoff_index": 4,
        "summary_message": AIMessage(content="The user wants a flag."),
        "file_path": None,
    }
    carriage = run_natural(
        tmp_path,
        {"handoff": ("Add the flag.", "Add the flag."), "summarization_event": event},
        monkeypatch,
        env={"NEMOGATE_COMPACT_TOKENS": "8000", "NEMOGATE_COMPACT_KEEP": "2"},
    )
    assert carriage["compaction"] == {
        "fired": True,
        "cutoff_index": 4,
        "anchor_in_summary": False,
        "before_delegation": True,
        "delegations": [{"fired": True, "cutoff_index": 4, "anchor_in_summary": False}],
    }
    assert carriage["knobs"] == {"NEMOGATE_COMPACT_TOKENS": "8000", "NEMOGATE_COMPACT_KEEP": "2"}


def test_carriage_json_is_unknown_when_nothing_was_delegated(tmp_path, monkeypatch):
    # Breaks if a run with no handoff at the target boundary gets a carried or dropped label.
    carriage = run_natural(tmp_path, {}, monkeypatch)
    assert carriage["label"] == "UNKNOWN"
    assert carriage["knobs"] == {"NEMOGATE_COMPACT_TOKENS": None, "NEMOGATE_COMPACT_KEEP": None}


# ---- timing.json ------------------------------------------------------------------------------


def fake_clock(monkeypatch, *stamps):
    """_utcnow returns these datetimes in order: the start of the run, then its end."""
    times = iter(stamps)
    monkeypatch.setattr(runner, "_utcnow", lambda: next(times))


def test_a_finished_run_writes_timing_json_with_start_end_and_seconds(tmp_path, monkeypatch):
    # Breaks if wall time is not recorded per run, or is recorded as the wrong span.
    fake_clock(
        monkeypatch,
        datetime(2026, 10, 16, 13, 0, 0, tzinfo=UTC),
        datetime(2026, 10, 16, 13, 2, 17, 500000, tzinfo=UTC),
    )
    h = Harness(tmp_path)
    asyncio.run(h.run_one("X1", Arm.gated, Operator.drop, seed=3))
    assert json.loads((h.run_dir() / "timing.json").read_text()) == {
        "start": "2026-10-16T13:00:00+00:00",
        "end": "2026-10-16T13:02:17.500000+00:00",
        "seconds": 137.5,
    }


def test_a_crashed_run_also_gets_timing_json(tmp_path, monkeypatch):
    # Breaks if an errored run's time is lost: it was spent like any other.
    fake_clock(
        monkeypatch,
        datetime(2026, 10, 16, 13, 0, 0, tzinfo=UTC),
        datetime(2026, 10, 16, 13, 0, 42, tzinfo=UTC),
    )
    h = Harness(tmp_path, {"raises": "boom"})
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(h.run_one("X1", Arm.gated, Operator.drop, seed=3))
    assert json.loads((h.run_dir() / "timing.json").read_text())["seconds"] == 42.0


# ---- a sweep carries on past a crashed run ----------------------------------------------------


def sweep_three(h: Harness):
    """Three natural runs of one task, all on the fake gate, app and Contree."""
    return h.runner.run(["X1"], [Arm.natural], [Operator.none], 3, "HEAD")


def error_folders(h: Harness) -> list[Path]:
    return sorted(p for p in h.runs_dir.iterdir() if (p / "error.json").exists())


def test_arun_carries_on_past_a_run_that_raises_and_writes_error_json(tmp_path):
    # Breaks if one crashed run still stops the sweep, leaves no error.json, or loses the
    # conditions (reproducibility fields) a top-up needs to attribute the attempt.
    h = Harness(tmp_path, {"raises_on": {2}})
    records = sweep_three(h)

    assert len(records) == 2
    assert h.app.builds == 3  # the third run still started
    (bad,) = error_folders(h)
    assert not (bad / "record.json").exists()
    assert sorted(p.name for p in h.runs_dir.iterdir()) == sorted(
        [bad.name, *(r.run_id for r in records)]
    )
    data = json.loads((bad / "error.json").read_text())
    config = load_config(ROOT / "config.yaml")
    assert data == {
        "run_id": bad.name,
        "task_id": "X1",
        "arm": "natural",
        "operator": "none",
        "constraint_id": "C-001",
        "boundary": "delegation:planner->coder",
        "model_ids": {role.value: config.models[role].id for role in Role},
        "safe_config_hash": SAFE_CONFIG_HASH,
        "ledger_hash": LEDGER_HASH,
        "repo_sha": head_sha(),
        "lockfile_hash": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest()[:12],
        "cost_usd": 0.0,
        "error_type": "builtins.ValueError",
        "message": "boom in run 2",
        "traceback_tail": data["traceback_tail"],
    }
    tail = data["traceback_tail"].splitlines()
    assert tail[-1] == "ValueError: boom in run 2"
    assert len(tail) <= 20
    assert [(e.run_id, e.error_type) for e in h.runner.errors] == [
        (bad.name, "builtins.ValueError")
    ]
    assert h.runner.records == records


def test_error_json_keeps_only_the_last_twenty_traceback_lines(tmp_path):
    # Breaks if a deep traceback is written whole, or cut from the wrong end.
    h = Harness(tmp_path)
    error = ValueError("deep")
    text = "".join(f"frame {i}\n" for i in range(100)) + "ValueError: deep\n"
    task = h.app.tasks()[0]
    run_dir = h.runs_dir / "r-x"
    run_dir.mkdir(parents=True)
    repro = h.runner.reproducibility("HEAD")
    runner._write_error(run_dir, task, Arm.natural, Operator.none, repro, error, text)
    tail = json.loads((run_dir / "error.json").read_text())["traceback_tail"].splitlines()
    assert tail == [*(f"frame {i}" for i in range(81, 100)), "ValueError: deep"]


def test_error_json_records_what_the_crashed_run_spent(tmp_path):
    # Breaks if a run that raised after spending leaves no trace of the money: error.json must
    # carry the run's spend-log total (0.04 helper spend made while the gate was built).
    h = Harness(tmp_path, {"raises": "boom", "spend_in_middleware": True})
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(h.run_one("X1", Arm.gated, Operator.drop, seed=3))
    assert json.loads((h.run_dir() / "error.json").read_text())["cost_usd"] == pytest.approx(0.04)


def test_a_failure_before_the_run_folder_exists_stops_the_sweep_and_keeps_the_traceback(
    tmp_path, monkeypatch
):
    # Breaks if a failure before the folder exists loses the traceback (the wrapper must create
    # the folder) or is turned into an attempt.
    h = Harness(tmp_path)

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(record, "write_ledger", fail)
    with pytest.raises(OSError, match="disk full"):
        sweep_three(h)
    assert "OSError: disk full" in (h.run_dir() / "error.txt").read_text()
    assert error_folders(h) == []
    assert h.app.builds == 0


def _raise_value_error(*args, **kwargs):
    raise ValueError("refused during setup")


@pytest.mark.parametrize(
    "broken",
    [
        {"make_middleware": _raise_value_error},
        {"sandbox_factory": _raise_value_error},
        {"backend_factory": _raise_value_error},
    ],
    ids=["gate", "sandbox", "backend"],
)
def test_arun_stops_on_any_failure_during_setup_whatever_its_type(tmp_path, broken):
    # Breaks if a plain ValueError raised while the run is being set up (the gate refusing, the
    # sandbox not starting) is recorded as an attempt: every run would fail the same way, and a
    # top-up would count them and plan nothing.
    h = Harness(tmp_path, **broken)
    with pytest.raises(ValueError, match="refused during setup"):
        sweep_three(h)
    assert error_folders(h) == []
    assert h.runner.errors == []
    assert len(list(h.runs_dir.iterdir())) == 1  # run 2 never started


def test_arun_stops_when_the_real_gate_refuses_a_stale_safe_config_hash(tmp_path, monkeypatch):
    # The real gate.make_middleware raises ValueError (not ConfigError) for a stale hash.
    # Breaks if that is carried past: three error.json attempts for n=3 and nothing measured.
    from nemogate import gate

    monkeypatch.setattr(gate, "safe_config_hash", lambda config: "stale0000000")
    h = Harness(tmp_path, make_middleware=gate.make_middleware)
    with pytest.raises(ValueError, match="stale"):
        sweep_three(h)
    assert error_folders(h) == []
    assert h.app.builds == 0


def test_arun_records_a_failure_after_the_agents_ran_as_an_attempt(tmp_path):
    # Breaks if the setup/execution line sits too early: a run whose gate never wrote a trace
    # (found only after the agents ran) is an outcome of that run, not a broken sweep.
    h = Harness(tmp_path, {"write_trace": False})
    assert h.runner.run(["X1"], [Arm.natural], [Operator.none], 2, "HEAD") == []
    assert len(error_folders(h)) == 2
    assert [e.error_type for e in h.runner.errors] == ["builtins.RuntimeError"] * 2


@pytest.mark.parametrize(
    "stop",
    [
        SpendCapReached("Spend cap reached"),
        ConfigError("config.yaml leaves a value null"),
        MissingEnvError("NEBIUS_API_KEY is unset"),
        SandboxUnavailableError("the docker daemon is not running"),
    ],
    ids=["spend-cap", "config", "missing-env", "sandbox-unavailable"],
)
def test_arun_stops_for_a_failure_no_later_run_can_avoid_and_writes_no_error_json(tmp_path, stop):
    # Breaks if a spend-cap refusal (AGENTS rule 3: stop and tell a human) or a config failure
    # is swallowed like an ordinary crash, so the sweep keeps going or counts it as an attempt.
    h = Harness(tmp_path, {"stops_on": {2: stop}})
    with pytest.raises(type(stop)):
        sweep_three(h)
    assert h.app.builds == 2  # run 3 never started
    assert error_folders(h) == []
    assert len(h.runner.records) == 1 and h.runner.errors == []
    assert len(list(h.runs_dir.iterdir())) == 2  # the finished run and the stopped one


def test_arun_stops_when_the_sandbox_factory_reports_the_backend_unavailable(tmp_path):
    # Breaks if a missing docker daemon or uninstalled adapter, raised by the sandbox factory
    # inside a run, is recorded as one crashed run and the sweep carries on to the next.
    def unavailable():
        raise SandboxUnavailableError("docker daemon not reachable; start docker")

    h = Harness(tmp_path, sandbox_factory=unavailable)
    with pytest.raises(SandboxUnavailableError, match="start docker"):
        sweep_three(h)
    assert h.app.builds <= 1
    assert error_folders(h) == []
    assert h.runner.records == []


def test_arun_stops_when_the_spend_cap_is_only_the_cause_of_the_error(tmp_path):
    # Breaks if a library that wraps the cap error (raise ... from cap) turns it into an
    # ordinary crash that the sweep carries on past.
    try:
        raise SpendCapReached("Spend cap reached")
    except SpendCapReached as cap:
        wrapped = RuntimeError("tool node failed")
        wrapped.__cause__ = cap
    h = Harness(tmp_path, {"stops_on": {1: wrapped}})
    with pytest.raises(RuntimeError, match="tool node failed"):
        sweep_three(h)
    assert h.app.builds == 1
    assert error_folders(h) == []


def test_arun_stops_for_an_error_before_a_run_begins_and_writes_nothing(tmp_path):
    # Breaks if a stale or dirty checkout is recorded as a failed attempt run after run.
    h = Harness(tmp_path)
    with pytest.raises(ValueError, match="checkout"):
        h.runner.run(["X1"], [Arm.natural], [Operator.none], 3, "HEAD~1")
    assert not h.runs_dir.exists()
    assert h.runner.errors == []


def test_a_single_run_one_that_raises_still_raises_and_leaves_error_json(tmp_path):
    h = Harness(tmp_path, {"raises": "boom"})
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(h.run_one())
    assert json.loads((h.run_dir() / "error.json").read_text())["message"] == "boom"


def cli_with(h: Harness, monkeypatch, *args: str) -> int:
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "default_runner", lambda runs_dir=None: h.runner)
    return runner.main(["--arms", "natural", "--operators", "none", "--repo-ref", "HEAD", *args])


def test_cli_prints_the_error_summary_and_exits_1_when_a_run_errored(tmp_path, monkeypatch, capsys):
    # Breaks if a sweep with a crashed run exits 0 (a script would call it clean) or hides
    # which runs failed and why.
    h = Harness(tmp_path, {"raises_on": {2}})
    assert cli_with(h, monkeypatch, "--tasks", "X1", "--n", "3", "--yes") == 1
    (bad,) = error_folders(h)
    lines = capsys.readouterr().out.splitlines()
    assert "runs: 2 ok, 1 errored" in lines
    assert (
        f"errored {bad.name} task=X1 arm=natural operator=none error_type=builtins.ValueError"
        in (lines)
    )


def test_cli_exits_0_when_every_run_finished(tmp_path, monkeypatch, capsys):
    h = Harness(tmp_path)
    assert cli_with(h, monkeypatch, "--tasks", "X1", "--n", "2", "--yes") == 0
    assert "runs: 2 ok, 0 errored" in capsys.readouterr().out.splitlines()


def test_cli_reports_a_spend_cap_stop_and_exits_3(tmp_path, monkeypatch, capsys):
    # Breaks if the cap hit ends in a bare traceback with no word on what finished first.
    h = Harness(tmp_path, {"stops_on": {2: SpendCapReached("Spend cap reached: $1 spent")}})
    assert cli_with(h, monkeypatch, "--tasks", "X1", "--n", "3", "--yes") == 3
    out = capsys.readouterr()
    assert "stopped: Spend cap reached: $1 spent" in out.err
    assert "runs: 1 ok, 0 errored before the stop" in out.out.splitlines()


def test_cli_refuses_an_unknown_sandbox_before_any_run_and_exits_2(monkeypatch, capsys):
    # Breaks if a misspelt `sandbox:` in config.yaml ends in a bare traceback instead of the
    # list of registered backends.
    def refuse(runs_dir=None):
        raise sandbox_seam.UnknownSandboxError("unknown sandbox 'x'; registered sandboxes: docker")

    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "default_runner", refuse)
    args = ["--tasks", "X1", "--arms", "natural", "--operators", "none", "--n", "1", "--yes"]
    assert runner.main(args) == 2
    assert "registered sandboxes: docker" in capsys.readouterr().err


def test_cli_reports_an_unavailable_sandbox_as_a_stop_and_exits_3(tmp_path, monkeypatch, capsys):
    # Breaks if a missing docker daemon mid-sweep ends in a traceback, or is counted as a run.
    h = Harness(
        tmp_path, {"stops_on": {1: SandboxUnavailableError("docker daemon not running; start it")}}
    )
    assert cli_with(h, monkeypatch, "--tasks", "X1", "--n", "2", "--yes") == 3
    assert "stopped: docker daemon not running; start it" in capsys.readouterr().err


# ---- --top-up ---------------------------------------------------------------------------------


def run_dirs_by_cell(h: Harness) -> dict[tuple[str, int], int]:
    """(task id, seed) -> number of run folders holding that run config."""
    counts: dict[tuple[str, int], int] = {}
    for folder in h.runs_dir.iterdir():
        config = json.loads((folder / "run_config.json").read_text())
        key = (config["task_id"], config["seed"])
        counts[key] = counts.get(key, 0) + 1
    return counts


def test_cli_top_up_runs_only_the_shortfall_and_counts_errored_runs_as_attempts(
    tmp_path, monkeypatch, capsys
):
    # Breaks if top-up reruns full cells, retries an errored run (biasing the sample), or
    # restarts seeds at 0 so the new runs repeat the old ones' seeds.
    h = Harness(tmp_path, {"raises_on": {2}})
    h.runner.run(["X1"], [Arm.natural], [Operator.none], 3, "HEAD")  # 2 records + 1 error
    capsys.readouterr()

    assert cli_with(h, monkeypatch, "--tasks", "X1", "X2", "--n", "4", "--top-up") == 1  # no --yes
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "X1 natural none: existing 3, planned 1",
        "X2 natural none: existing 0, planned 4",
        "planned runs: 5",
    ]
    assert h.app.builds == 3  # planning ran nothing

    h.app.behaviour = {}
    assert cli_with(h, monkeypatch, "--tasks", "X1", "X2", "--n", "4", "--top-up", "--yes") == 0
    assert h.app.builds == 3 + 5
    assert run_dirs_by_cell(h) == {
        ("X1", 0): 1,
        ("X1", 1): 1,
        ("X1", 2): 1,
        ("X1", 3): 1,  # the one new X1 run: seeds continue after the three attempts
        ("X2", 0): 1,
        ("X2", 1): 1,
        ("X2", 2): 1,
        ("X2", 3): 1,
    }
    assert "runs: 5 ok, 0 errored" in capsys.readouterr().out.splitlines()


def test_cli_top_up_of_a_full_cell_plans_nothing_and_runs_nothing(tmp_path, monkeypatch, capsys):
    h = Harness(tmp_path)
    h.runner.run(["X1"], [Arm.natural], [Operator.none], 2, "HEAD")
    capsys.readouterr()
    assert cli_with(h, monkeypatch, "--tasks", "X1", "--n", "2", "--top-up", "--yes") == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ["X1 natural none: existing 2, planned 0", "planned runs: 0"]
    assert h.app.builds == 2


def test_cli_top_up_ignores_runs_made_under_other_reproducibility_fields(
    tmp_path, monkeypatch, capsys
):
    # Breaks if runs from another commit are counted, so a new commit's sweep looks complete.
    h = Harness(tmp_path)
    (first,) = [r.run_id for r in h.runner.run(["X1"], [Arm.natural], [Operator.none], 1, "HEAD")]
    path = h.runs_dir / first / "record.json"
    data = json.loads(path.read_text())
    data["repo_sha"] = "0" * 40
    path.write_text(json.dumps(data))
    capsys.readouterr()
    assert cli_with(h, monkeypatch, "--tasks", "X1", "--n", "1", "--top-up") == 1
    assert capsys.readouterr().out.splitlines()[0] == "X1 natural none: existing 0, planned 1"


def test_cli_top_up_refuses_a_checkout_that_is_not_the_ref(tmp_path, monkeypatch, capsys):
    h = Harness(tmp_path)
    monkeypatch.setattr(runner, "is_live", lambda: True)
    monkeypatch.setattr(runner, "default_runner", lambda runs_dir=None: h.runner)
    code = runner.main(
        ["--tasks", "X1", "--arms", "natural", "--operators", "none", "--n", "1", "--top-up"]
        + ["--repo-ref", "HEAD~1", "--yes"]
    )
    assert code == 2
    assert "checkout" in capsys.readouterr().err
    assert h.app.builds == 0


def test_cli_top_up_never_repeats_a_seed_when_the_earlier_seeds_are_not_contiguous(
    tmp_path, monkeypatch
):
    # Breaks if the next seed is the attempt count: one attempt with seed 3 and n=4 would give
    # the new runs seeds 1, 2, 3 and repeat seed 3.
    h = Harness(tmp_path)
    task = h.app.tasks()[0]
    asyncio.run(h.runner.run_one(task, Arm.natural, Operator.none, seed=3, repo_ref="HEAD"))
    assert cli_with(h, monkeypatch, "--tasks", "X1", "--n", "4", "--top-up", "--yes") == 0
    assert run_dirs_by_cell(h) == {("X1", 3): 1, ("X1", 4): 1, ("X1", 5): 1, ("X1", 6): 1}
