"""The sandbox seam: the registry, the cancel-safety helper and the contract run on the fake."""

import asyncio
import gc

import pytest

from nemogate.common import providers
from nemogate.proof import sandbox as sandbox_module
from nemogate.proof.sandbox import (
    ENTRY_POINT_GROUP,
    CommandResult,
    SandboxUnavailableError,
    get_sandbox,
    register_sandbox,
    registered_sandboxes,
    shielded,
)

from .fake_sandbox import FakeSandbox
from .sandbox_contract import SandboxContract, go


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    # A test's registrations never leak into the next one.
    monkeypatch.setattr(sandbox_module, "_REGISTRY", dict(sandbox_module._REGISTRY))


class TestFakeSandboxContract(SandboxContract):
    @pytest.fixture
    def make_sandbox(self):
        return FakeSandbox

    @pytest.fixture
    def base_ref(self):
        return "base:1"


# -- the fake itself: what the other cards' tests lean on --------------------------------------


def test_the_fake_serves_the_files_of_the_ref_it_was_given():
    # Breaks if image_from ignores the seeded files: tests that build a repo image would start
    # from an empty one.
    async def body(sandbox, base):
        seen = await sandbox.run_on(base, "cat /repo/a.py")
        assert (seen.exit_code, seen.stdout) == (0, "print(1)")
        assert await sandbox.image_from("base:1") == base  # a second pull is the same image

    go(lambda: FakeSandbox({"base:1": {"/repo/a.py": b"print(1)"}}), "base:1", body)


def test_the_fake_caps_output_and_flags_the_truncation():
    # Breaks if the cap is not applied: run_on would hand the snapshot an unbounded string.
    async def body(sandbox, base):
        result = await sandbox.run_on(base, "echo abcdefghij")
        assert result == CommandResult(0, "abcde", "", True)

    go(lambda: FakeSandbox(max_output=5), "base:1", body)


def test_the_fake_reports_unknown_commands_like_a_shell():
    # Breaks if an unsupported command silently succeeds: a test that needs more of the shell
    # would pass on nothing.
    async def body(sandbox, base):
        result = await sandbox.run_on(base, "frobnicate now")
        assert result.exit_code == 127
        assert "frobnicate" in result.stderr

    go(FakeSandbox, "base:1", body)


def test_the_fake_refuses_a_relative_path_in_write_files():
    # Breaks if relative paths are accepted: a real backend writes them somewhere unspecified.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        with pytest.raises(ValueError, match="absolute"):
            await session.write_files({"relative.txt": b""})

    go(FakeSandbox, "base:1", body)


def test_the_fake_lists_its_sessions_and_whether_they_were_closed():
    # Breaks if sessions cannot be inspected: C8's "session closed after a run that raised"
    # has nothing to assert on.
    async def body(sandbox, base):
        first = await sandbox.session(base, network=True)
        await sandbox.session(base)
        await first.aclose()
        assert [(s.network, s.closed) for s in sandbox.sessions] == [(True, True), (False, False)]

    go(FakeSandbox, "base:1", body)


def test_a_closed_fake_session_refuses_commands():
    # Breaks if a closed session still runs: a leaked handle would hide a missing close.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        await session.aclose()
        with pytest.raises(sandbox_module.SandboxError, match="closed"):
            await session.run("echo hi")

    go(FakeSandbox, "base:1", body)


# -- the registry ------------------------------------------------------------------------------


def test_a_registered_sandbox_is_resolved_by_name_with_its_options():
    # Breaks if get_sandbox does not return the registered factory or loses the options dict.
    seen = []

    def factory(options):
        seen.append(options)
        return FakeSandbox()

    register_sandbox("fake", factory)
    assert get_sandbox("fake")({"k": 1}).name == "fake"
    assert seen == [{"k": 1}]
    assert "fake" in registered_sandboxes()


def test_an_unknown_name_error_lists_the_registered_names():
    # Breaks if an unknown name falls back to a default backend or the error hides what exists.
    register_sandbox("fake", lambda options: FakeSandbox())
    register_sandbox("other", lambda options: FakeSandbox())
    with pytest.raises(sandbox_module.UnknownSandboxError) as caught:
        get_sandbox("nope")
    assert "'nope'" in str(caught.value)
    assert "fake, other" in str(caught.value)
    assert registered_sandboxes() == sorted(registered_sandboxes())


def test_a_blank_name_is_refused():
    # Breaks if a nameless backend can be registered: the config could never select it.
    with pytest.raises(ValueError, match="blank"):
        register_sandbox("  ", lambda options: FakeSandbox())


class _EntryPoint:
    def __init__(self, name, load, dist=None):
        self.name = name
        self.dist = dist
        self.load = load


def _entry_points(monkeypatch, *eps):
    seen_groups = []

    def fake(*, group):
        seen_groups.append(group)
        return list(eps)

    monkeypatch.setattr(sandbox_module.metadata, "entry_points", fake)
    return seen_groups


def test_an_entry_point_loads_a_backend(monkeypatch):
    # Breaks if installed adapters are not found: contree would never be selectable. Uses a
    # registered fake behind a hand-made entry point, not a real distribution.
    groups = _entry_points(
        monkeypatch, _EntryPoint("adapter", lambda: lambda options: FakeSandbox())
    )
    assert ENTRY_POINT_GROUP == "nemogate.sandboxes"
    assert "adapter" in registered_sandboxes()
    assert get_sandbox("adapter")({}).name == "fake"
    assert set(groups) == {"nemogate.sandboxes"}


class _Dist:
    metadata = {"Name": "somedist"}
    requires = ["missing-pkg>=2; extra == 'feature'", "plain-dependency>=1"]


def _missing(name, dist):
    def load():
        raise ModuleNotFoundError("No module named 'missing_pkg'", name="missing_pkg")

    return _EntryPoint(name, load, dist)


def test_a_missing_extra_names_the_backend_and_the_install_hint(monkeypatch):
    # Breaks if the entry point's ImportError escapes bare: the user would see only "No module
    # named ..." with no backend name and no extra to install.
    _entry_points(monkeypatch, _missing("needs_extra", _Dist()))
    with pytest.raises(SandboxUnavailableError) as caught:
        get_sandbox("needs_extra")
    text = str(caught.value)
    assert "sandbox 'needs_extra' needs an optional package that is not installed" in text
    assert "No module named 'missing_pkg'" in text
    assert "pip install 'somedist[feature]'" in text


def test_a_missing_extra_without_metadata_gives_generic_words(monkeypatch):
    # Breaks if the hint invents an extra name when the entry point carries no metadata.
    _entry_points(monkeypatch, _missing("needs_extra", None))
    with pytest.raises(SandboxUnavailableError, match="install the extra that provides"):
        get_sandbox("needs_extra")


def test_the_install_hint_is_the_one_the_providers_use():
    # Breaks if the sandbox registry grows its own copy of the hint logic: the two registries
    # would drift. The hint must be public in common/providers.
    assert sandbox_module.install_hint is providers.install_hint


def test_a_loaded_entry_point_is_remembered(monkeypatch):
    # Breaks if every lookup re-imports the adapter.
    loads = []

    def load():
        loads.append(1)
        return lambda options: FakeSandbox()

    _entry_points(monkeypatch, _EntryPoint("adapter", load))
    get_sandbox("adapter")
    get_sandbox("adapter")
    assert loads == [1]


# -- shielded ----------------------------------------------------------------------------------


def test_a_cancelled_caller_does_not_cut_the_command_short():
    # Breaks if shielded lets the cancellation reach the command: the session would be left
    # non-terminal (FACTS 9) and the next command would fail. The next command also has to wait
    # for the first (the lock), so the order is a then b.
    events = []

    async def command(tag, delay):
        events.append(f"{tag} start")
        await asyncio.sleep(delay)
        events.append(f"{tag} end")
        return tag

    async def scenario():
        lock = asyncio.Lock()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(shielded(lock, command("a", 0.1)), timeout=0.02)
        return await shielded(lock, command("b", 0))

    assert asyncio.run(scenario()) == "b"
    assert events == ["a start", "a end", "b start", "b end"]


def test_shielded_returns_the_result_and_passes_errors_through():
    # Breaks if shielded swallows a failure or wraps it: the caller must see the real error.
    async def fails():
        raise RuntimeError("boom")

    async def works():
        return 7

    async def scenario():
        lock = asyncio.Lock()
        assert await shielded(lock, works()) == 7
        with pytest.raises(RuntimeError, match="boom"):
            await shielded(lock, fails())
        assert not lock.locked()  # the lock is released after a failure

    asyncio.run(scenario())


def test_a_failure_after_the_caller_left_is_not_reported_as_never_retrieved():
    # Breaks if the orphaned command's exception is left unread: asyncio would log "exception
    # was never retrieved" for every cancelled grep.
    problems = []

    async def fails_late():
        await asyncio.sleep(0.05)
        raise RuntimeError("late")

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: problems.append(context))
        lock = asyncio.Lock()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(shielded(lock, fails_late()), timeout=0.01)
        await asyncio.sleep(0.1)
        gc.collect()

    asyncio.run(scenario())
    assert problems == []
