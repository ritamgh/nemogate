"""proof/boundaries.py on its own: fork-point choice, the database copy, the recorder's hooks."""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from nemogate.proof.boundaries import (
    BoundaryRecorder,
    Crossing,
    ForkOrigin,
    Recording,
    copy_checkpoints,
    crossings_of,
    fork_point,
)
from nemogate.proof.tests.fake_sandbox import FakeSandbox, FakeSession


def crossing(call_id: str, sub: str, pre: str, image: str) -> Crossing:
    return Crossing(
        tool_call_id=call_id,
        delegation=f"delegation:planner->{sub}",
        returned=f"return:{sub}->planner",
        pre_checkpoint=pre,
        pre_image=image,
        post_checkpoint=f"{pre}-post",
        post_image=f"{image}-post",
    )


RECORDING = Recording(
    base_image="img-0",
    thread_id="r-1",
    crossings=(
        crossing("t1", "reviewer", "ck-1", "img-1"),
        crossing("t2", "coder", "ck-2", "img-2"),
        crossing("t3", "coder", "ck-3", "img-3"),
    ),
)


@pytest.mark.parametrize("boundary", ["delegation:planner->coder", "return:coder->planner"])
def test_fork_point_is_the_first_crossing_of_the_boundary_either_way(boundary):
    """Catches forking from a later crossing (earlier ones would stay untreated in the shared
    part) or, for a return, from after the reply (no root checkpoint lies between the subagent
    finishing and its reply: the call must run again)."""
    point = fork_point(RECORDING, boundary)
    assert (point.tool_call_id, point.pre_checkpoint, point.pre_image) == ("t2", "ck-2", "img-2")


def test_fork_point_of_a_boundary_the_run_never_crossed_is_none():
    assert fork_point(RECORDING, "delegation:planner->tester") is None


@pytest.mark.parametrize("boundary", ["delegation:planner->coder", "return:coder->planner"])
def test_crossings_of_lists_every_crossing_of_the_boundary_in_order_either_way(boundary):
    """Catches a candidate list for a later cut that misses a crossing, keeps another boundary's
    (the reviewer's t1) or reorders them: the cut index must name the same crossing everywhere."""
    assert [c.tool_call_id for c in crossings_of(RECORDING, boundary)] == ["t2", "t3"]
    assert crossings_of(RECORDING, "delegation:planner->tester") == ()


OLD_FORK_JSON = {"source_run_id": "r-1", "crossing": RECORDING.crossings[1].model_dump(mode="json")}


def test_a_fork_json_written_before_later_cuts_still_loads_and_dumps_as_it_was():
    """Catches the new optional field breaking old fork.json files (STRICT models forbid
    unknown keys, so a required field would refuse every earlier fork) or being written for a
    fork cut at the first crossing, which would change those files from what they were."""
    origin = ForkOrigin.model_validate(OLD_FORK_JSON)
    assert origin.crossing_index is None
    assert origin.model_dump(mode="json") == OLD_FORK_JSON


def test_a_fork_cut_at_a_later_crossing_records_which_one():
    """Catches the later cut not reaching fork.json, so a reader could not tell the fork resumed
    before the second crossing of its boundary rather than the first."""
    origin = ForkOrigin(source_run_id="r-1", crossing=RECORDING.crossings[2], crossing_index=1)
    dumped = origin.model_dump(mode="json")
    assert dumped == {**OLD_FORK_JSON, "crossing": dumped["crossing"], "crossing_index": 1}
    assert ForkOrigin.model_validate(dumped) == origin
    with pytest.raises(ValueError):
        ForkOrigin(source_run_id="r-1", crossing=RECORDING.crossings[1], crossing_index=0)


def test_copy_checkpoints_copies_every_row_and_leaves_the_source_alone(tmp_path):
    """Catches a copy that misses rows still in the write-ahead log of a WAL database."""
    src, dst = tmp_path / "a" / "checkpoints.sqlite", tmp_path / "b" / "checkpoints.sqlite"
    src.parent.mkdir()
    writer = sqlite3.connect(src)
    writer.execute("pragma journal_mode=wal")
    writer.execute("create table t (x)")
    writer.executemany("insert into t values (?)", [(1,), (2,)])
    writer.commit()  # still open: the rows sit in the -wal file

    copy_checkpoints(src, dst)
    writer.close()

    with sqlite3.connect(dst) as copy:
        assert copy.execute("select x from t order by x").fetchall() == [(1,), (2,)]


def test_copy_checkpoints_names_a_missing_database(tmp_path):
    with pytest.raises(FileNotFoundError, match="nowhere.sqlite"):
        copy_checkpoints(tmp_path / "nowhere.sqlite", tmp_path / "copy.sqlite")
    assert not (tmp_path / "copy.sqlite").exists()


def open_session() -> tuple[FakeSandbox, FakeSession]:
    sandbox = FakeSandbox()
    image = asyncio.run(sandbox.image_from("img:test"))
    return sandbox, asyncio.run(sandbox.session(image))


def request(name: str, args: dict, call_id: str = "c1", agent: str | None = None):
    config = {
        "configurable": {"checkpoint_map": {"": "ck-9"}, "checkpoint_id": None},
        "metadata": {"lc_agent_name": agent},
    }
    tool_call = {"name": name, "args": args, "id": call_id, "type": "tool_call"}
    return SimpleNamespace(tool_call=tool_call, runtime=SimpleNamespace(config=config))


def advance(session: FakeSession):
    """A tool call that changes the session's filesystem, so the image after it differs."""

    def handler(req):
        session.files["/work/made.txt"] = b"made"
        return "reply"

    return handler


def spy_on_checkpoints(session: FakeSession) -> list[str]:
    """Log which twin of the checkpoint call the recorder uses: `sync` or `async`."""
    used: list[str] = []
    real, real_async = session.checkpoint, session.acheckpoint
    inside_async = False  # the fake's async twin calls the sync one: not the recorder's choice

    def checkpoint():
        if not inside_async:
            used.append("sync")
        return real()

    async def acheckpoint():
        nonlocal inside_async
        used.append("async")
        inside_async = True
        try:
            return await real_async()
        finally:
            inside_async = False

    session.checkpoint, session.acheckpoint = checkpoint, acheckpoint
    return used


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_recorder_records_a_task_call_in_both_hooks(mode):
    """Catches the sync hook being missing or recording differently from the async one, and
    either one using the other's checkpoint call (the async hook must wait for a running command,
    the sync one runs in a worker thread and must not need the loop)."""
    sandbox, session = open_session()
    used = spy_on_checkpoints(session)
    recorder = BoundaryRecorder(session, "delegation:planner->coder")
    req = request("task", {"description": "d", "subagent_type": "coder"})
    handler = advance(session)
    if mode == "sync":
        assert recorder.wrap_tool_call(req, handler) == "reply"
    else:

        async def ahandler(r):
            return handler(r)

        assert asyncio.run(recorder.awrap_tool_call(req, ahandler)) == "reply"

    assert used == [mode, mode]  # one image before the call, one after it
    (got,) = recorder.crossings({"ck-9": "ck-10"})
    assert (got.tool_call_id, got.delegation, got.returned) == (
        "c1",
        "delegation:planner->coder",
        "return:coder->planner",
    )
    assert (got.pre_checkpoint, got.post_checkpoint) == ("ck-9", "ck-10")
    assert sandbox.files_of(got.pre_image) == {}
    assert sandbox.files_of(got.post_image) == {"/work/made.txt": b"made"}


def test_a_call_that_raises_keeps_its_image_from_before_and_has_no_reply_image():
    """Catches a crossing recorded half-made when the tool call fails: the delegation image
    stays, there is no reply image, and the crossing still validates."""
    sandbox, session = open_session()
    recorder = BoundaryRecorder(session, "delegation:planner->coder")

    def boom(req):
        raise RuntimeError("the subagent failed")

    with pytest.raises(RuntimeError, match="subagent failed"):
        recorder.wrap_tool_call(request("task", {"subagent_type": "coder"}), boom)
    (got,) = recorder.crossings({"ck-9": "ck-10"})
    assert sandbox.files_of(got.pre_image) == {}
    assert (got.post_image, got.post_checkpoint) == (None, None)


def test_a_recording_names_its_sandbox_and_an_old_file_without_one_is_contree():
    """Catches boundaries.json files written before sandboxes were named failing to load (they
    were all Contree), and a new recording leaving its sandbox unsaid, which a fork needs in
    order to refuse a runner on another backend."""
    old = {
        "base_image": "img-0",
        "thread_id": "r-1",
        "crossings": [RECORDING.crossings[0].model_dump(mode="json")],
    }
    assert Recording.model_validate(old).sandbox == "contree"
    named = Recording(base_image="sha256:a", thread_id="r-2", sandbox="docker", crossings=())
    assert Recording.model_validate_json(named.model_dump_json()).sandbox == "docker"
    assert named.model_dump(mode="json")["sandbox"] == "docker"
    with pytest.raises(ValueError):
        Recording(base_image="a", thread_id="r", sandbox="", crossings=())


def test_recorder_names_the_sender_from_the_agent_name_when_there_is_one():
    _, session = open_session()
    recorder = BoundaryRecorder(session, "delegation:planner->coder")
    req = request("task", {"description": "d", "subagent_type": "tester"}, agent="lead")
    recorder.wrap_tool_call(req, advance(session))
    (got,) = recorder.crossings({})
    assert (got.delegation, got.returned) == ("delegation:lead->tester", "return:tester->lead")
    assert got.post_checkpoint is None  # not in the history given


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("write_file", {"file_path": "/repo/a.py", "content": "x"}),
        ("task", {"description": "d", "subagent_type": "no such agent!"}),
        ("task", {"description": "d"}),
    ],
)
def test_recorder_ignores_calls_that_cross_no_boundary(name, args):
    """Catches recording ordinary tool calls, or a `task` call the gate does not treat as a
    delegation either (no valid subagent name), as boundary crossings."""
    _, session = open_session()
    recorder = BoundaryRecorder(session, "delegation:planner->coder")
    assert recorder.wrap_tool_call(request(name, args), advance(session)) == "reply"
    assert recorder.crossings({}) == ()


def test_recorder_skips_a_call_from_an_agent_no_boundary_id_can_name():
    """Catches a recording that would crash the run: an agent name with a space cannot form a
    valid boundary id, so materialising the crossing would raise."""
    _, session = open_session()
    recorder = BoundaryRecorder(session, "compaction:planner")
    req = request("task", {"description": "d", "subagent_type": "coder"}, agent="lead agent")
    assert recorder.wrap_tool_call(req, advance(session)) == "reply"
    assert recorder.crossings({}) == ()
