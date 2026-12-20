"""The Contree driver over a fake SDK client: the shared sandbox contract plus what is Contree's.

No network, no credentials: `FakeClient` stands in for `contree_sdk.Contree`.
"""

import asyncio
import importlib.metadata
import sys
import types
from uuid import uuid4

import pytest
from contree_sdk.sdk.exceptions import (
    ContreeTransportError,
    OperationTimedOutError,
)

import nemogate.adapters.contree as adapter
from nemogate.adapters.contree.driver import ContreeDriver
from nemogate.common import env
from nemogate.proof import sandbox as sandbox_module
from nemogate.proof.sandbox import (
    MAX_OUTPUT,
    CommandResult,
    CommandTimedOutError,
    ImageNotFoundError,
    SandboxUnavailableError,
    get_sandbox,
)
from nemogate.proof.tests.sandbox_contract import SandboxContract, go

from .fake_client import FakeClient, FakeSession


@pytest.fixture(autouse=True)
def _fake_sdk_session(monkeypatch):
    # `ContreeSandbox(session)` wraps anything that is not a `ContreeSession`; the fake is one.
    monkeypatch.setattr("contree_sdk.langchain.sandbox.ContreeSession", FakeSession)


class TestContreeDriverContract(SandboxContract):
    @pytest.fixture
    def make_sandbox(self):
        return lambda: ContreeDriver(FakeClient())

    @pytest.fixture
    def base_ref(self):
        return "base:1"


def run_with(client, body, ref="base:1"):
    return go(lambda: ContreeDriver(client), ref, body)


def calls(client, what):
    return [kwargs for name, kwargs in client.calls if name == what]


# -- what Contree is, as the driver states it ----------


def test_the_isolation_states_what_contree_does():
    # Breaks if the driver claims Docker-like facts: the runner and the docs rely on these
    # (network cannot be turned off, a timeout kills the session, images live on the platform).
    isolation = ContreeDriver(FakeClient()).isolation
    assert ContreeDriver(FakeClient()).name == "contree"
    assert isolation.forks_share_nothing_writable is True
    assert isolation.network_default is True
    assert isolation.timeout_kills_session is True
    assert isolation.images_are_local is False
    assert isolation.processes_survive_commands is False


# -- has_image / unknown images ----------


def test_has_image_is_false_for_not_found_and_true_for_a_fetched_image():
    # Breaks if has_image never fetches (then a removed image looks present) or lets the 404
    # escape: the fork refusal needs a plain False.
    client = FakeClient()

    async def body(sandbox, base):
        assert await sandbox.has_image(base) is True
        assert await sandbox.has_image(str(uuid4())) is False
        assert [c["strict"] for c in calls(client, "use")] == [True, True]

    run_with(client, body)


def test_has_image_lets_other_errors_through():
    # Breaks if every error means "gone": an outage would read as a removed image and refuse
    # forks that are fine.
    client = FakeClient()

    async def body(sandbox, base):
        client.fail_use = ContreeTransportError(error="connection reset")
        with pytest.raises(ContreeTransportError):
            await sandbox.has_image(base)

    run_with(client, body)


def test_a_non_uuid_image_id_is_not_found_not_a_crash():
    # Breaks if another backend's id (a Docker "sha256:..." in a record) reaches UUID() raw.
    async def body(sandbox, base):
        assert await sandbox.has_image("sha256:" + "a" * 64) is False
        with pytest.raises(ImageNotFoundError, match="not a Contree image id"):
            await sandbox.session("sha256:" + "a" * 64)

    run_with(FakeClient(), body)


# -- timeouts ----------


def test_the_sdk_timeout_becomes_command_timed_out_in_session_and_run_on():
    # Breaks if OperationTimedOutError escapes: the scorer catches CommandTimedOutError to write
    # the timeout notice, and the agent's own commands would raise a vendor error.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        with pytest.raises(CommandTimedOutError) as in_session:
            await session.run("sleep 30", timeout=1)
        assert isinstance(in_session.value.__cause__, OperationTimedOutError)
        with pytest.raises(CommandTimedOutError):
            await sandbox.run_on(base, "sleep 30", timeout=1)

    run_with(FakeClient(), body)


# -- what the driver sends to the SDK (the behaviour of the old Contree path) ----------


def test_session_commands_run_on_the_session_with_the_output_cap():
    # Breaks if commands stop being non-disposable (the image would not advance), lose the 10 MiB
    # cap (the SDK default is 65535 bytes) or drop cwd, env and timeout.
    client = FakeClient()

    async def body(sandbox, base):
        session = await sandbox.session(base)
        await session.run("pwd", cwd="/repo", env={"A": "1"}, timeout=7)

    run_with(client, body)
    (sent,) = calls(client, "run")
    assert sent == {
        "shell": "pwd",
        "cwd": "/repo",
        "env": {"A": "1"},
        "timeout": 7,
        "disposable": False,
        "truncate_output_at": MAX_OUTPUT,
    }


def test_run_on_is_disposable_with_files_and_the_output_cap():
    # Breaks if scoring runs non-disposable (it would write into the image under test) or the
    # check file is not attached to the run.
    client = FakeClient()

    async def body(sandbox, base):
        await sandbox.run_on(
            base, "pwd", cwd="/repo", env={"P": "1"}, files={"/n/c.py": b"x"}, timeout=5
        )

    run_with(client, body)
    (sent,) = calls(client, "run")
    assert sent == {
        "shell": "pwd",
        "cwd": "/repo",
        "env": {"P": "1"},
        "files": {"/n/c.py": b"x"},
        "timeout": 5,
        "disposable": True,
        "truncate_output_at": MAX_OUTPUT,
    }


def test_a_session_opens_on_a_fetched_image_and_run_on_does_not_fetch():
    # Breaks if session() skips the existence check (a removed image would fail late, at the
    # first command) or run_on pays a fetch per scoring command.
    client = FakeClient()

    async def body(sandbox, base):
        before = len(calls(client, "use"))
        await sandbox.session(base)
        await sandbox.run_on(base, "true")
        uses = calls(client, "use")[before:]
        assert [u["strict"] for u in uses] == [True, False]

    run_with(client, body)


def test_a_missing_image_in_run_on_is_image_not_found():
    # Breaks if the SDK's 404 on a disposable run surfaces raw.
    async def body(sandbox, base):
        with pytest.raises(ImageNotFoundError):
            await sandbox.run_on(str(uuid4()), "true")

    run_with(FakeClient(), body)


def test_output_is_text_and_missing_streams_are_empty():
    # Breaks if a None stdout/stderr becomes the string "None" or raises; stdout and stderr stay
    # separate, with the SDK's own truncated flag.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        assert await session.run("true") == CommandResult(0, "", "", False)
        assert await sandbox.run_on(base, "true") == CommandResult(0, "", "", False)

    run_with(FakeClient(stdout=None, stderr=None), body)


def test_stdout_and_stderr_are_kept_apart():
    # Breaks if the streams are joined in the driver: the fsdiff reads stdout alone as JSON.
    async def body(sandbox, base):
        result = await sandbox.run_on(base, "true")
        assert (result.stdout, result.stderr) == ("out", "err")

    run_with(FakeClient(stdout="out", stderr="err"), body)


def test_write_files_refuses_a_relative_path_before_calling_the_sdk():
    # Breaks if a relative path reaches the SDK (it would land under an unknown directory).
    client = FakeClient()

    async def body(sandbox, base):
        session = await sandbox.session(base)
        with pytest.raises(ValueError, match="absolute"):
            await session.write_files({"rel.txt": b"x"})

    run_with(client, body)
    assert calls(client, "apply_files") == []


def test_image_from_pulls_the_oci_reference_and_returns_its_uuid():
    # Breaks if image_from returns the object or a tag instead of the uuid string.
    client = FakeClient({"python:3.12-slim": {"/a": b"1"}})

    async def body(sandbox, base):
        assert base == str(next(iter(client.store)))
        assert calls(client, "oci") == [{"ref": "python:3.12-slim"}]

    run_with(client, body, ref="python:3.12-slim")


# -- one command at a time, cancel-safe ----------


def test_the_agent_backend_shares_the_sessions_lock():
    # Breaks if the agent backend has its own lock: its command would run while the session's
    # command is still in flight, and two commands on one Contree session break the second
    # (FACTS 9).
    client = FakeClient()

    async def body(sandbox, base):
        session = await sandbox.session(base)
        backend = session.agent_backend(cwd="/work")
        client.hold = asyncio.Event()
        first = asyncio.ensure_future(session.run("true"))
        await client.entered.wait()
        second = asyncio.ensure_future(backend.aexecute("true"))
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(calls(client, "run")) == 1  # the backend waits
        client.hold.set()
        await first
        await second
        assert len(calls(client, "run")) == 2

    run_with(client, body)


def test_a_checkpoint_waits_for_the_running_command():
    # Breaks if acheckpoint reads the uuid while a command is in flight: the id would be the
    # image from before the command, and a fork from it would lose the command's writes.
    client = FakeClient()

    async def body(sandbox, base):
        session = await sandbox.session(base)
        client.hold = asyncio.Event()
        running = asyncio.ensure_future(session.run("echo late > /w/f.txt"))
        await client.entered.wait()
        checkpoint = asyncio.ensure_future(session.acheckpoint())
        for _ in range(5):
            await asyncio.sleep(0)
        assert not checkpoint.done()
        client.hold.set()
        await running
        image = await checkpoint
        assert (await sandbox.run_on(image, "cat /w/f.txt")).stdout == "late\n"

    run_with(client, body)


def test_a_cancelled_caller_does_not_cut_the_command_short():
    # Breaks if cancellation lands inside the SDK call (FACTS 9): the command must finish, keep
    # the lock, and the next command must see its effects.
    client = FakeClient()

    async def body(sandbox, base):
        session = await sandbox.session(base)
        client.hold = asyncio.Event()
        doomed = asyncio.ensure_future(session.run("echo kept > /w/f.txt"))
        await client.entered.wait()
        doomed.cancel()
        with pytest.raises(asyncio.CancelledError):
            await doomed
        client.hold.set()
        seen = await session.run("cat /w/f.txt")
        assert (seen.exit_code, seen.stdout) == (0, "kept\n")

    run_with(client, body)


def test_the_sync_checkpoint_is_the_sessions_current_image():
    # Breaks if the sync twin (used by graphs run with `invoke`) returns a stale or empty id.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        await session.write_files({"/w/a.txt": b"now"})
        image = await asyncio.to_thread(session.checkpoint)
        assert (await sandbox.run_on(image, "cat /w/a.txt")).stdout == "now"

    run_with(FakeClient(), body)


def test_a_closed_session_refuses_further_work():
    # Breaks if a closed session still runs: the runner closes in `finally`, and a late command
    # would write to an image nobody reads.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        await session.aclose()
        with pytest.raises(sandbox_module.SandboxError, match="closed"):
            await session.run("true")
        with pytest.raises(sandbox_module.SandboxError, match="closed"):
            session.checkpoint()

    run_with(FakeClient(), body)


# -- create_sandbox and the entry point ----------


def _fake_contree(monkeypatch, seen: list):
    class Contree:
        def __init__(self):
            import os

            seen.append((os.environ.get("NEBIUS_API_KEY"), os.environ.get("NEBIUS_PROJECT_ID")))

    mod = types.ModuleType("contree_sdk")
    mod.Contree = Contree
    monkeypatch.setitem(sys.modules, "contree_sdk", mod)


def test_create_sandbox_loads_the_env_file_then_builds_the_driver(monkeypatch):
    # Breaks if the client is built before `.env` is read: contree-sdk sends an unset variable's
    # name as the credential (FACTS 3, 9).
    def fake_load_dotenv(path=None):  # stands for a `.env` that holds both variables
        monkeypatch.setenv("NEBIUS_API_KEY", "k-from-file")
        monkeypatch.setenv("NEBIUS_PROJECT_ID", "p-from-file")

    monkeypatch.delenv("NEBIUS_PROJECT_ID", raising=False)
    monkeypatch.setattr(env, "load_dotenv", fake_load_dotenv)
    seen: list = []
    _fake_contree(monkeypatch, seen)
    sandbox = adapter.create_sandbox({})
    assert seen == [("k-from-file", "p-from-file")]
    assert sandbox.name == "contree"


def test_create_sandbox_refuses_missing_credentials_without_building_a_client(monkeypatch):
    # Breaks if the client is built anyway: it would carry the variable names as credentials.
    monkeypatch.setattr(env, "load_dotenv", lambda path=None: None)  # never read a real `.env`
    monkeypatch.delenv("NEBIUS_PROJECT_ID", raising=False)
    seen: list = []
    _fake_contree(monkeypatch, seen)
    with pytest.raises(env.MissingEnvError, match="NEBIUS_API_KEY.*NEBIUS_PROJECT_ID"):
        adapter.create_sandbox({})
    assert seen == []


def test_create_sandbox_without_the_sdk_says_which_extra(monkeypatch):
    # Breaks if a core install gets a bare "No module named contree_sdk" or an ImportError the
    # sweep does not recognise: the sandbox registry's own error carries the install command.
    monkeypatch.setitem(sys.modules, "contree_sdk", None)
    with pytest.raises(SandboxUnavailableError, match=r"pip install nemogate\[contree\]"):
        adapter.create_sandbox({})


def test_the_contree_entry_point_resolves_to_create_sandbox():
    # Breaks if pyproject drops or misnames the entry point: `sandbox: contree` would be
    # "unknown sandbox" on an install that has the extra.
    points = {
        ep.name: ep.value for ep in importlib.metadata.entry_points(group="nemogate.sandboxes")
    }
    assert points["contree"] == "nemogate.adapters.contree:create_sandbox"
    assert "contree" in sandbox_module.registered_sandboxes()
    assert get_sandbox("contree") is adapter.create_sandbox
