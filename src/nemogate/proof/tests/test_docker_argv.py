"""The Docker backend against a recorded-argv fake of the CLI: what it asks Docker to do.

No daemon and no process: `FakeDocker` replaces the one place that starts a process, so these
tests pin the argv (network off, labels, no pause, `rm -f` always) and the error mapping.
`test_docker_live.py` runs the same backend against a real daemon.
"""

import asyncio
import io
import os
import tarfile

import pytest

from nemogate.proof import docker as docker_module
from nemogate.proof.docker import DockerSandbox
from nemogate.proof.sandbox import (
    CommandResult,
    CommandTimedOutError,
    ImageNotFoundError,
    SandboxError,
    SandboxUnavailableError,
    get_sandbox,
)

from .fake_docker import DEPRECATION, IMAGE, FakeDocker, Reply

SWEEP = "tok123"


@pytest.fixture
def fake(monkeypatch):
    cli = FakeDocker()
    monkeypatch.setattr(docker_module, "_spawn", cli)
    return cli


def sandbox(**options) -> DockerSandbox:
    return DockerSandbox({"sweep": SWEEP, **options})


def go(body, **options):
    """Run `body(sandbox, base_image)` on a fresh sandbox inside one event loop, then close it."""

    async def main():
        box = sandbox(**options)
        try:
            return await body(box, await box.image_from("python:3.12-slim"))
        finally:
            await box.aclose()

    return asyncio.run(main())


def members(data: bytes) -> list[tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return tar.getmembers()


def test_a_session_has_no_network_and_carries_the_owner_and_sweep_labels(fake):
    # Breaks if the container gets the default bridge network (a task's tests could then reach
    # the internet and runs would differ from run to run) or loses its labels (gc could not tell
    # nemogate's containers and images from anyone else's).
    async def body(box, base):
        await box.session(base)

    go(body)
    (run,) = fake.named("run")
    assert run[:4] == ["run", "-d", "--entrypoint", "sleep"]
    assert run[run.index("--network") + 1] == "none"
    assert run[-2:] == [IMAGE, "infinity"]
    labels = [run[i + 1] for i, word in enumerate(run) if word == "--label"]
    assert labels[1] == f"nemogate.sweep={SWEEP}"
    assert labels[0].startswith("nemogate.owner=") and labels[0].endswith(f":{os.getpid()}")


def test_the_network_is_on_only_when_the_session_asks_for_it(fake):
    # Breaks if `network=True` is ignored (an image build could not pull packages) or if the
    # default session asks for it.
    async def body(box, base):
        await box.session(base, network=True)
        await box.session(base)

    go(body)
    on, off = fake.named("run")
    assert on[on.index("--network") + 1] == "bridge"
    assert off[off.index("--network") + 1] == "none"


def test_memory_and_cpus_come_from_the_options(fake):
    # Breaks if the configured limits are dropped: a runaway command could take the whole host.
    async def body(box, base):
        await box.session(base)
        await box.run_on(base, "true")

    go(body, memory="512m", cpus="1.5")
    for call in (*fake.named("run"), *fake.named("create")):
        assert call[call.index("--memory") + 1] == "512m"
        assert call[call.index("--cpus") + 1] == "1.5"


def _flag_values(call: list[str], flag: str) -> list[str]:
    return [call[i + 1] for i, word in enumerate(call) if word == flag]


def test_every_container_gets_the_hardening_defaults(fake):
    # Breaks if a session or a `run_on` container starts without the pids limit, the capability
    # drop, no-new-privileges or the memory and cpu caps: an agent steered by prompt injection
    # could then fork-bomb or fill the memory of the host.
    async def body(box, base):
        await box.session(base)
        await box.run_on(base, "true")

    go(body)
    (run,), (create,) = fake.named("run"), fake.named("create")
    for call in (run, create):
        assert _flag_values(call, "--pids-limit") == ["512"]
        assert _flag_values(call, "--cap-drop") == ["ALL"]
        assert _flag_values(call, "--security-opt") == ["no-new-privileges"]
        assert _flag_values(call, "--memory") == ["2g"]
        assert _flag_values(call, "--cpus") == ["2"]


def test_the_hardening_options_replace_the_defaults(fake):
    # Breaks if an override is appended to a default instead of replacing it (two `--pids-limit`
    # flags, the first one winning), or if an option is read but not applied.
    async def body(box, base):
        await box.session(base)
        await box.run_on(base, "true")

    go(
        body,
        pids_limit=64,
        memory="256m",
        cpus=0.5,
        cap_drop=["NET_RAW", "MKNOD"],
        no_new_privileges=False,
    )
    for call in (*fake.named("run"), *fake.named("create")):
        assert _flag_values(call, "--pids-limit") == ["64"]
        assert _flag_values(call, "--memory") == ["256m"]
        assert _flag_values(call, "--cpus") == ["0.5"]
        assert _flag_values(call, "--cap-drop") == ["NET_RAW", "MKNOD"]
        assert "--security-opt" not in call


def test_an_empty_cap_drop_list_drops_nothing(fake):
    # Breaks if `cap_drop: []` falls back to the default: a user who must keep every capability
    # (an image that needs them) could not say so.
    async def body(box, base):
        await box.session(base)

    go(body, cap_drop=[])
    (run,) = fake.named("run")
    assert "--cap-drop" not in run


def test_an_unknown_option_is_refused(fake):
    # Breaks if a typo in `sandboxes.docker` is ignored: the limit the user asked for would
    # silently not apply.
    with pytest.raises(ValueError, match="memroy"):
        DockerSandbox({"memroy": "1g"})


@pytest.mark.parametrize(
    "options",
    [
        {"memory": "lots"},
        {"memory": "-1g"},
        {"cpus": "many"},
        {"cpus": "0"},
        {"sweep": "a b"},
        {"pids_limit": 0},
        {"pids_limit": "many"},
        {"pids_limit": True},
        {"cap_drop": "ALL"},
        {"cap_drop": ["ALL; rm"]},
        {"cap_drop": [""]},
        {"no_new_privileges": "no"},
    ],
)
def test_a_malformed_limit_or_sweep_token_is_refused_at_construction(options):
    # Breaks if a bad value reaches the CLI: `--memory lots` would fail on the first session of
    # a sweep, and a sweep token with a space or `=` would break the label gc filters on.
    with pytest.raises(ValueError):
        DockerSandbox(options)


def test_the_docker_name_is_registered_and_builds_a_docker_sandbox():
    # Breaks if `sandbox: docker` in the config resolves to nothing: the default backend would
    # need an entry point that the wheel does not declare.
    box = get_sandbox("docker")({"cpus": "2"})
    assert isinstance(box, DockerSandbox)
    assert box.name == "docker"


def test_a_checkpoint_commits_without_pausing_and_reads_the_id_past_the_notice(fake):
    # Breaks if commit pauses the container (the cgroup freezer fails rootless), or if the id is
    # read from the first line: Docker 29 prints a deprecation notice for `--pause` on stdout
    # before the id.
    async def body(box, base):
        session = await box.session(base)
        return await session.acheckpoint()

    image = go(body)
    (commit,) = fake.named("commit")
    assert commit[:2] == ["commit", "--pause=false"]
    assert commit[-1] == "c0001".ljust(64, "0")
    assert image == "sha256:" + "b0002".ljust(64, "0")[:64]
    assert DEPRECATION not in image


def test_a_commit_that_prints_no_image_id_is_an_error(fake):
    # Breaks if garbage is returned as an image id: the fork would later fail on a name nobody
    # has, far from the cause.
    fake.when(("commit",), Reply(out="something else\n"))

    async def body(box, base):
        session = await box.session(base)
        await session.acheckpoint()

    with pytest.raises(SandboxError, match="image id"):
        go(body)


def test_a_command_runs_under_timeout_and_leaves_no_process_behind(fake):
    # Breaks if the command is not wrapped in `timeout -s KILL` (a hung test run would block the
    # session for good), or if the kill of the leftovers is missing: a background process would
    # survive into the next command and into the checkpoint's world.
    async def body(box, base):
        session = await box.session(base)
        result = await session.run("echo hi", cwd="/repo", env={"A": "1"}, timeout=7)
        assert result == CommandResult(0, "", "", False)

    go(body)
    cid = "c0001".ljust(64, "0")
    run, reap = fake.named("exec")
    assert run == [
        *["exec", "-w", "/repo", "-e", "A=1", cid],
        *["timeout", "-s", "KILL", "7", "sh", "-c", "echo hi"],
    ]
    assert reap == ["exec", cid, "sh", "-c", "kill -KILL -1 2>/dev/null; true"]


def test_the_default_timeout_is_a_thousand_seconds(fake):
    # Breaks if a command without a timeout runs unbounded: the in-container limit is what stops
    # a hang, and a thousand seconds is the Contree operation timeout the runs were sized on.
    async def body(box, base):
        await (await box.session(base)).run("true")

    go(body)
    assert fake.named("exec")[0][-7:-3] == ["timeout", "-s", "KILL", "1000"]


@pytest.mark.parametrize("timeout", [None, 0])
def test_a_missing_or_zero_timeout_is_the_default_never_no_timeout(fake, timeout):
    # Breaks if 0 is passed on: coreutils `timeout -s KILL 0` means no timeout at all (FACTS 15),
    # so a hung command would hang the run.
    async def body(box, base):
        await (await box.session(base)).run("true", timeout=timeout)

    go(body)
    assert fake.named("exec")[0][-7:-3] == ["timeout", "-s", "KILL", "1000"]


def test_the_daemon_is_probed_once_per_sandbox(fake):
    # Breaks if every call starts with `docker version`: a sweep makes thousands of calls.
    async def body(box, base):
        await box.has_image(base)
        await (await box.session(base)).run("true")

    go(body)
    assert len(fake.named("version")) == 1


def test_the_leftover_kill_runs_after_a_failing_command_too(fake):
    # Breaks if a non-zero exit skips the clean-up: the failing test run is the one most likely
    # to have started background servers.
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(2, "", "boom"))

    async def body(box, base):
        session = await box.session(base)
        return await session.run("false")

    result = go(body)
    assert (result.exit_code, result.stderr) == (2, "boom")
    assert len(fake.named("exec")) == 2


def test_a_kill_at_the_timeout_raises_but_a_kill_before_it_is_a_result(fake, monkeypatch):
    # Breaks if every 137 counts as a timeout (an out-of-memory kill would be reported as a hung
    # command) or none does (the scorer would read a hang as a plain failure).
    ticks = iter([0.0, 3.0, 10.0, 10.5])
    monkeypatch.setattr(docker_module, "_clock", lambda: next(ticks))
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(137))

    async def body(box, base):
        session = await box.session(base)
        with pytest.raises(CommandTimedOutError, match="3s timeout"):
            await session.run("sleep 30", timeout=3)
        killed_early = await session.run("hog memory", timeout=3)
        assert killed_early.exit_code == 137  # 0.5 s into a 3 s timeout: out of memory, say

    go(body)


def test_a_timed_out_command_still_gets_its_leftovers_killed(fake, monkeypatch):
    # Breaks if the clean-up is skipped on the timeout path: the process that hung would still be
    # running in the container when the next command starts.
    ticks = iter([0.0, 5.0])
    monkeypatch.setattr(docker_module, "_clock", lambda: next(ticks))
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(137))

    async def body(box, base):
        session = await box.session(base)
        with pytest.raises(CommandTimedOutError):
            await session.run("sleep 30", timeout=3)

    go(body)
    assert fake.named("exec")[-1][-3:] == ["sh", "-c", "kill -KILL -1 2>/dev/null; true"]


def test_a_client_that_hangs_past_the_grace_is_killed_and_reported_as_a_timeout(fake, monkeypatch):
    # Breaks if only the in-container timeout guards the command: a stuck docker CLI (daemon
    # wedged) would hang the run forever.
    monkeypatch.setattr(docker_module, "_HOST_GRACE_S", 0.05)
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(hang=True))

    async def body(box, base):
        session = await box.session(base)
        with pytest.raises(CommandTimedOutError):
            await session.run("sleep 30", timeout=1)

    go(body)
    assert fake.procs[[c[0] for c in fake.calls].index("exec")].killed is True


def test_output_over_the_cap_is_cut_per_stream_and_flagged(fake, monkeypatch):
    # Breaks if the cap is missing (a command that prints gigabytes fills the host's memory) or
    # shared between the streams (a noisy stdout would hide stderr).
    monkeypatch.setattr(docker_module, "MAX_OUTPUT", 5)
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(0, "abcdefghij", "xy"))

    async def body(box, base):
        return await (await box.session(base)).run("noisy")

    assert go(body) == CommandResult(0, "abcde", "xy", True)


def test_output_that_is_not_utf8_is_replaced_not_raised(fake):
    # Breaks if undecodable bytes raise: one binary byte in a test log would end the run.
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(0, b"ok\xff\xfe"))

    async def body(box, base):
        return await (await box.session(base)).run("cat binary")

    assert go(body).stdout == "ok��"


def test_an_exec_that_docker_itself_refused_is_an_error_not_a_result(fake):
    # Breaks if "OCI runtime exec failed" (exit 127, a missing cwd; Docker 29 prints it on stdout,
    # FACTS 15) reads as the command's own failure: the agent would see Docker's message as its
    # test output.
    fake.when(
        lambda a: a[0] == "exec" and "timeout" in a,
        Reply(127, 'OCI runtime exec failed: chdir to cwd ("/x") failed: no such file\r\n'),
    )

    async def body(box, base):
        await (await box.session(base)).run("true", cwd="/x")

    with pytest.raises(SandboxError, match="OCI runtime exec failed"):
        go(body)


def test_an_exec_on_a_container_that_is_gone_is_an_error_not_a_result(fake):
    # Breaks if "No such container" (someone ran a gc, or the daemon restarted) reads as the
    # command's exit code 1.
    fake.when(
        lambda a: a[0] == "exec" and "timeout" in a,
        Reply(1, "", "Error response from daemon: No such container: abc\n"),
    )

    async def body(box, base):
        await (await box.session(base)).run("true")

    with pytest.raises(SandboxError, match="No such container"):
        go(body)


def test_a_daemon_that_dies_mid_run_stops_the_sweep(fake):
    # Breaks if a lost daemon surfaces as a plain run failure: every later run would fail the
    # same way instead of the sweep stopping with the cause.
    fake.when(
        lambda a: a[0] == "exec" and "timeout" in a,
        Reply(1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock."),
    )

    async def body(box, base):
        await (await box.session(base)).run("true")

    with pytest.raises(SandboxUnavailableError, match="Cannot connect"):
        go(body)


def test_write_files_sends_one_tar_with_files_only_and_mode_0644(fake):
    # Breaks if the tar carries directory entries: `docker cp` applies them to directories that
    # already exist, and a /tmp (1777) would come out 0755 (Docker 29.9.2, FACTS 15). Missing
    # parents are created by the extraction itself.
    async def body(box, base):
        session = await box.session(base)
        await session.write_files({"/work/a.txt": b"alpha", "/tmp/b.txt": b"be"})

    go(body)
    (copy,) = fake.named("cp")
    assert copy == ["cp", "-", "c0001".ljust(64, "0") + ":/"]
    files = members(fake.stdin_of("cp"))
    assert [(m.name, m.type, m.mode, m.uid, m.gid, m.size) for m in files] == [
        ("work/a.txt", tarfile.REGTYPE, 0o644, 0, 0, 5),
        ("tmp/b.txt", tarfile.REGTYPE, 0o644, 0, 0, 2),
    ]


def test_write_files_refuses_a_relative_path_and_an_empty_write_runs_nothing(fake):
    # Breaks if a relative path is written somewhere unspecified, or an empty write costs a
    # docker call.
    async def body(box, base):
        session = await box.session(base)
        with pytest.raises(ValueError, match="absolute"):
            await session.write_files({"relative.txt": b""})
        await session.write_files({})

    go(body)
    assert fake.named("cp") == []


def test_a_failed_copy_is_a_sandbox_error_with_docker_s_reason(fake):
    # Breaks if a copy that failed (a path component is a file) is swallowed: the agent would
    # believe its file exists.
    fake.when(
        ("cp",), Reply(1, "", "Error response from daemon: openat tmp/x/inner: not a directory")
    )

    async def body(box, base):
        await (await box.session(base)).write_files({"/tmp/x/inner": b"bad"})

    with pytest.raises(SandboxError, match="not a directory"):
        go(body)


def test_a_session_refuses_an_image_over_100_layers(fake):
    # Breaks if a deep chain of commits goes on until Docker's own layer limit fails far from the
    # cause (design 7.2: no flattening, a guard instead).
    fake.images[IMAGE] = 101

    async def body(box, base):
        await box.session(base)

    with pytest.raises(SandboxError, match="101 layers"):
        go(body)
    assert fake.named("run") == []


def test_a_session_accepts_an_image_of_exactly_100_layers(fake):
    # Breaks if the guard is off by one and refuses the limit itself.
    fake.images[IMAGE] = 100

    async def body(box, base):
        await box.session(base)

    go(body)
    assert len(fake.named("run")) == 1


def test_image_from_refuses_an_image_that_declares_volumes(fake):
    # Breaks if a volume image is accepted: writes under a volume are not in `docker commit`, so
    # a checkpoint would silently lose the files the run wrote there.
    fake.volumes = {"/data": {}}

    async def body(box, base):
        return base

    with pytest.raises(SandboxError, match="/data"):
        go(body)


def test_image_from_pulls_only_when_the_image_is_absent(fake):
    # Breaks if a present image is pulled again (network use and a moving tag in every sweep) or
    # an absent one is never pulled.
    def pulled(argv):
        fake.images[argv[-1]] = 2  # the pull "brings" it
        return Reply()

    fake.when(("pull",), pulled)

    async def body(box, base):
        assert base == IMAGE
        assert await box.image_from("other:1") == "other:1"

    go(body)
    assert fake.named("pull") == [["pull", "other:1"]]


def test_a_failed_pull_stops_the_sweep(fake):
    # Breaks if a pull without network is a plain error: nothing can run without the base image,
    # so the sweep must stop, not retry every run.
    fake.when(("pull",), Reply(1, "", "dial tcp: lookup registry-1.docker.io: no such host"))

    async def body(box, base):
        await box.image_from("never-pulled:1")

    with pytest.raises(SandboxUnavailableError, match="no such host"):
        go(body)


def test_has_image_is_false_only_for_no_such_image(fake):
    # Breaks if every failure means "image gone": an outage would refuse forks that are fine.
    async def body(box, base):
        assert await box.has_image(base) is True
        assert await box.has_image("sha256:" + "0" * 64) is False
        fake.when(
            ("image", "inspect"), Reply(1, "", "Cannot connect to the Docker daemon at unix://x")
        )
        with pytest.raises(SandboxUnavailableError):
            await box.has_image(base)

    go(body)


def test_an_image_id_that_looks_like_an_option_is_not_an_image(fake):
    # Breaks if an id from a bad record such as "-f" reaches the CLI as a flag.
    async def body(box, base):
        assert await box.has_image("--all") is False
        with pytest.raises(ImageNotFoundError):
            await box.session("--all")
        with pytest.raises(ImageNotFoundError):
            await box.run_on("--all", "true")

    go(body)
    assert [c for c in fake.calls if "--all" in c] == []


def test_a_session_on_an_unknown_image_raises_image_not_found(fake):
    # Breaks if a missing image surfaces as a generic failure: the fork refusal reads the type.
    async def body(box, base):
        with pytest.raises(ImageNotFoundError):
            await box.session("sha256:" + "0" * 64)

    go(body)


def test_a_missing_cli_or_a_down_daemon_is_unavailable_with_the_cause(monkeypatch):
    # Breaks if the first call fails with a bare FileNotFoundError or a daemon message the user
    # cannot place: the sweep must stop and say what to fix.
    async def no_cli(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(docker_module, "_spawn", no_cli)
    with pytest.raises(SandboxUnavailableError, match="docker CLI"):
        go(lambda box, base: asyncio.sleep(0))

    down = FakeDocker()
    down.when(("version",), Reply(1, "", "Cannot connect to the Docker daemon at unix://x"))
    monkeypatch.setattr(docker_module, "_spawn", down)
    with pytest.raises(SandboxUnavailableError, match="Cannot connect"):
        go(lambda box, base: asyncio.sleep(0))


def test_run_on_creates_without_network_copies_files_in_and_always_removes(fake):
    # Breaks if the disposable container keeps the network, loses its labels, drops the files
    # the scorer adds, or is left behind: every score would leave a container.
    async def body(box, base):
        return await box.run_on(
            base, "cat /a", cwd="/repo", env={"K": "v"}, files={"/a": b"A"}, timeout=9
        )

    go(body)
    (create,) = fake.named("create")
    name = create[create.index("--name") + 1]
    assert create[create.index("--network") + 1] == "none"
    assert create[create.index("--entrypoint") + 1] == "sh"
    assert create[create.index("-w") + 1] == "/repo"
    assert create[create.index("-e") + 1] == "K=v"
    assert f"nemogate.sweep={SWEEP}" in create
    assert create[-3:] == [IMAGE, "-c", "timeout -s KILL 9 sh -c 'cat /a'"]
    assert fake.named("cp") == [["cp", "-", f"{name}:/"]]
    assert [m.name for m in members(fake.stdin_of("cp"))] == ["a"]
    assert fake.named("start") == [["start", "-a", name]]
    assert fake.calls[-1] == ["rm", "-f", name]


@pytest.mark.parametrize("failing", ["create", "cp", "start"])
def test_run_on_removes_its_container_even_when_a_step_fails(fake, failing):
    # Breaks if the clean-up is not in a `finally`: a failed copy or start would leave one
    # container per score, accumulating over a sweep.
    fake.when((failing,), Reply(1, "", "Error response from daemon: it broke"))

    async def body(box, base):
        await box.run_on(base, "true", files={"/a": b"A"})

    with pytest.raises(SandboxError, match="it broke"):
        go(body)
    assert fake.calls[-1][:2] == ["rm", "-f"]


def test_run_on_removes_its_container_when_the_caller_is_cancelled(fake):
    # Breaks if a cancelled score (a wait_for around the scorer) leaves its container: the
    # clean-up must survive the cancellation that interrupted the command.
    fake.when(("start",), Reply(hang=True))

    async def main():
        box = sandbox()
        base = await box.image_from("python:3.12-slim")
        task = asyncio.ensure_future(box.run_on(base, "sleep 30"))
        while not fake.named("start"):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await box.aclose()

    asyncio.run(main())
    assert fake.calls[-1][:2] == ["rm", "-f"]
    assert fake.procs[fake.verbs().index("start")].killed is True


def test_run_on_timeout_is_a_timeout_and_a_non_zero_exit_is_a_result(fake, monkeypatch):
    # Breaks if run_on reports a killed command as an ordinary failure, or a plain failing
    # command as an error.
    ticks = iter([0.0, 4.0, 10.0, 10.1])
    monkeypatch.setattr(docker_module, "_clock", lambda: next(ticks))
    fake.when(("start",), Reply(137))

    async def body(box, base):
        with pytest.raises(CommandTimedOutError):
            await box.run_on(base, "sleep 30", timeout=3)
        assert (await box.run_on(base, "exit 137", timeout=3)).exit_code == 137

    go(body)


def test_aclose_removes_every_open_container_once(fake):
    # Breaks if a session the caller forgot to close survives its sandbox, or a second close
    # removes again: the runner closes in `finally` and the CLI closes again.
    async def main():
        box = sandbox()
        base = await box.image_from("python:3.12-slim")
        first = await box.session(base)
        await box.session(base)
        await first.aclose()
        await first.aclose()
        await box.aclose()
        await box.aclose()

    asyncio.run(main())
    removed = [c[-1] for c in fake.named("rm", "-f")]
    assert sorted(removed) == sorted(["c0001".ljust(64, "0"), "c0002".ljust(64, "0")])


def test_a_closed_session_refuses_further_commands(fake):
    # Breaks if a closed session runs commands on a container that is gone: the error would be
    # Docker's, not ours.
    async def body(box, base):
        session = await box.session(base)
        await session.aclose()
        with pytest.raises(SandboxError, match="closed"):
            await session.run("true")
        with pytest.raises(SandboxError, match="closed"):
            await session.acheckpoint()

    go(body)


def test_a_cancelled_caller_does_not_cut_the_command_short(fake):
    # Breaks if the cancellation lands inside the command (deepagents wraps grep and glob in
    # `wait_for`): the leftover kill would be skipped and the next command would start while the
    # first still ran.
    fake.when(lambda a: a[0] == "exec" and "slow" in a, Reply(0, "done", delay=0.05))

    async def body(box, base):
        session = await box.session(base)
        task = asyncio.ensure_future(session.run("slow"))
        while not fake.named("exec"):
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await session.run("next")).exit_code == 0

    go(body)
    reap = "kill -KILL -1 2>/dev/null; true"
    assert [call[-1] for call in fake.named("exec")] == ["slow", reap, "next", reap]


def test_a_checkpoint_waits_for_the_command_that_is_running(fake):
    # Breaks if the commit does not take the session lock: a checkpoint taken while a sibling
    # command writes would capture half its changes.
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(0, "done", delay=0.05))

    async def body(box, base):
        session = await box.session(base)
        running = asyncio.ensure_future(session.run("slow"))
        while not fake.named("exec"):
            await asyncio.sleep(0)
        await session.acheckpoint()
        await running

    go(body)
    assert fake.verbs().index("commit") > [i for i, v in enumerate(fake.verbs()) if v == "exec"][-1]


def test_the_sync_checkpoint_works_from_a_worker_thread(fake):
    # Breaks if the sync twin cannot be called from the thread a graph runs its sync tools on:
    # `invoke` hooks call `checkpoint()` there.
    async def body(box, base):
        session = await box.session(base)
        return await asyncio.to_thread(session.checkpoint)

    assert go(body).startswith("sha256:")
    assert len(fake.named("commit")) == 1


def test_the_sync_checkpoint_on_the_loop_thread_says_to_use_the_async_one(fake):
    # Breaks if a sync call on the event loop's own thread deadlocks waiting for the loop it
    # blocks.
    async def body(box, base):
        session = await box.session(base)
        with pytest.raises(SandboxError, match="acheckpoint"):
            session.checkpoint()

    go(body)


def test_the_isolation_states_what_docker_does(fake):
    # Breaks if the driver claims Contree's facts: the runner and the docs rely on these
    # (network off by default, a timeout does not kill the session, images live on this daemon).
    isolation = sandbox().isolation
    assert sandbox().name == "docker"
    assert isolation.forks_share_nothing_writable is True
    assert isolation.network_default is False
    assert isolation.timeout_kills_session is False
    assert isolation.images_are_local is True
    assert isolation.processes_survive_commands is False


def test_the_agent_backend_runs_commands_in_the_session_at_its_cwd(fake):
    # Breaks if the agent's commands skip the session (checkpoints would not see them) or lose the
    # cwd: path-less grep and glob would search the image's default directory (FACTS 9).
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(3, "out", "err"))

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        assert backend.id.startswith("docker-" + "c0001"[:12])
        return await backend.aexecute("pytest", timeout=11)

    reply = go(body)
    assert (reply.output, reply.exit_code, reply.truncated) == ("outerr", 3, False)
    run = fake.named("exec")[0]
    assert run[1:3] == ["-w", "/repo"]
    assert run[-7:] == ["timeout", "-s", "KILL", "11", "sh", "-c", "pytest"]


def test_the_agent_backend_says_when_the_output_was_cut(fake, monkeypatch):
    # Breaks if the backend drops the result's `truncated` flag: the agent would read cut output
    # as the whole of it.
    monkeypatch.setattr(docker_module, "MAX_OUTPUT", 5)
    fake.when(lambda a: a[0] == "exec" and "timeout" in a, Reply(0, "abcdefghij"))

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        return await backend.aexecute("noisy")

    reply = go(body)
    assert (reply.output, reply.exit_code, reply.truncated) == ("abcde", 0, True)


def test_the_agent_backend_without_a_cwd_leaves_w_out(fake):
    # Breaks if no cwd still puts `-w` in the argv (`-w None`, or a made-up default): commands
    # must start in the image's own directory.
    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd=None)
        await backend.aexecute("pwd")

    go(body)
    run = fake.named("exec")[0]
    assert "-w" not in run
    assert run[-1] == "pwd"


def tar_of(name: str, content: bytes = b"", *, kind: bytes = tarfile.REGTYPE) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.size = len(content) if kind == tarfile.REGTYPE else 0
        tar.addfile(info, io.BytesIO(content) if kind == tarfile.REGTYPE else None)
    return buffer.getvalue()


def test_the_agent_backend_uploads_one_tar_per_file_and_names_the_bad_path(fake):
    # Breaks if a batch is sent as one tar (one bad path would fail the others), a relative path
    # reaches the CLI, or a copy that Docker refused is reported as written: the agent would
    # believe a file exists that does not.
    cid = "c0001".ljust(64, "0")
    fake.when(
        ("cp",),
        lambda a: (  # the second copy (`/repo/a.txt` is the first) is the one Docker refuses
            Reply(1, "", "Error response from daemon: openat bad/in: not a directory")
            if len(fake.named("cp")) == 2
            else Reply()
        ),
    )

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        return await backend.aupload_files(
            [("rel.txt", b"r"), ("/repo/a.txt", b"aa"), ("/bad/in", b"b")]
        )

    got = go(body)
    assert [r.path for r in got] == ["rel.txt", "/repo/a.txt", "/bad/in"]
    assert got[0].error == "invalid_path"
    assert got[1].error is None
    assert got[2].error is not None
    assert fake.named("cp") == [["cp", "-", f"{cid}:/"]] * 2
    sent = [
        proc.stdin.data
        for call, proc in zip(fake.calls, fake.procs, strict=True)
        if call[0] == "cp"
    ]
    assert [[m.name for m in members(data)] for data in sent] == [["repo/a.txt"], ["bad/in"]]


@pytest.mark.parametrize(
    ("docker_says", "code"),
    [
        ("Error response from daemon: open repo/f: permission denied", "permission_denied"),
        (
            "Error response from daemon: cannot overwrite directory repo/d with non-directory",
            "is_directory",
        ),
    ],
)
def test_an_upload_failure_with_a_known_reason_gets_the_protocol_code(fake, docker_says, code):
    # Breaks if the agent gets Docker's raw text where the protocol has a code the model knows
    # how to act on.
    fake.when(("cp",), Reply(1, "", docker_says))

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        return await backend.aupload_files([("/repo/f", b"x")])

    assert [r.error for r in go(body)] == [code]


def test_an_upload_that_meets_a_dead_daemon_raises_and_does_not_report_a_file_error(fake):
    # Breaks if a daemon outage is reported per file: the agent would retry a sweep that cannot
    # run, instead of the sweep stopping.
    fake.when(("cp",), Reply(1, "", "Cannot connect to the Docker daemon at unix://x"))

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        await backend.aupload_files([("/repo/f", b"x")])

    with pytest.raises(SandboxUnavailableError):
        go(body)


def test_the_agent_backend_downloads_with_cp_and_maps_each_outcome(fake):
    # Breaks if a missing file, a directory, a relative path or an oversized file comes back as
    # content, or one bad path hides the good ones.
    cid = "c0001".ljust(64, "0")
    outcomes = {
        f"{cid}:/repo/a.txt": Reply(out=tar_of("a.txt", b"hello")),
        f"{cid}:/repo/gone": Reply(
            1, "", "Error response from daemon: Could not find the file /repo/gone in container"
        ),
        f"{cid}:/repo/d": Reply(out=tar_of("d", kind=tarfile.DIRTYPE)),
        f"{cid}:/repo/fifo": Reply(out=tar_of("fifo", kind=tarfile.FIFOTYPE)),
    }
    fake.when(("cp", "-L"), lambda a: outcomes[a[2]])

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        return await backend.adownload_files(
            ["/repo/a.txt", "/repo/gone", "/repo/d", "rel", "/repo/fifo"]
        )

    got = go(body)
    assert [(r.path, r.content, r.error) for r in got] == [
        ("/repo/a.txt", b"hello", None),
        ("/repo/gone", None, "file_not_found"),
        ("/repo/d", None, "is_directory"),
        ("rel", None, "invalid_path"),
        ("/repo/fifo", None, "/repo/fifo is not a regular file"),
    ]
    assert fake.named("cp") == [
        ["cp", "-L", f"{cid}:/repo/a.txt", "-"],
        ["cp", "-L", f"{cid}:/repo/gone", "-"],
        ["cp", "-L", f"{cid}:/repo/d", "-"],
        ["cp", "-L", f"{cid}:/repo/fifo", "-"],
    ]


def test_a_file_cut_at_the_output_cap_is_an_error_not_a_short_file(fake, monkeypatch):
    # Breaks if a download past the cap returns its first bytes as if they were the file.
    monkeypatch.setattr(docker_module, "MAX_OUTPUT", 100)
    monkeypatch.setattr(docker_module, "_TAR_OVERHEAD", 2048)
    fake.when(("cp", "-L"), Reply(out=tar_of("big", b"x" * 5000)))

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        return await backend.adownload_files(["/repo/big"])

    (got,) = go(body)
    assert got.content is None
    assert "larger than 100 bytes" in got.error


def test_the_blocking_tools_hop_to_the_loop_and_refuse_to_run_on_it(fake):
    # Breaks if `execute` or `upload_files` is called on the loop's own thread and waits for
    # itself (a hang), or if from a worker thread (what `invoke` uses) it cannot reach the session.
    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        with pytest.raises(SandboxError, match=r"aexecute\(\)"):
            backend.execute("true")
        with pytest.raises(SandboxError, match=r"aupload_files\(\)"):
            backend.upload_files([("/a", b"")])
        with pytest.raises(SandboxError, match=r"adownload_files\(\)"):
            backend.download_files(["/a"])
        run = await asyncio.to_thread(backend.execute, "true")
        up = await asyncio.to_thread(backend.upload_files, [("/a", b"1")])
        assert (run.exit_code, [r.error for r in up]) == (0, [None])

    go(body)


def test_a_cancelled_agent_command_still_finishes_and_the_next_waits_for_it(fake):
    # Breaks if cancelling the caller kills the command mid-way or frees the session lock: the
    # next command would run inside the first one (FACTS 9). Order of docker calls proves the
    # first exec and its clean-up ran to the end before the second began.
    fake.when(lambda a: a[0] == "exec" and a[-1] == "slow", Reply(0, "", "", delay=0.3))

    async def body(box, base):
        backend = (await box.session(base)).agent_backend(cwd="/repo")
        first = asyncio.ensure_future(backend.aexecute("slow"))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        return await backend.aexecute("next")

    assert go(body).exit_code == 0
    shown = [(c[-1] if "sh" in c and "timeout" in c else "reap") for c in fake.named("exec")]
    assert shown == ["slow", "reap", "next", "reap"]
    assert not any(proc.killed for proc in fake.procs)
