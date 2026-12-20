"""The Docker backend against a real daemon: the C3 contract and what only a daemon can show.

Marked `docker`: skipped, not failed, when `docker info` does not answer. Every container and image
a test makes carries that test's own sweep label, and the fixture removes exactly those, so a run
leaves nothing behind and never touches anyone else's containers.
"""

import asyncio
import subprocess
import time
import uuid

import pytest

from nemogate.proof.docker import DockerSandbox
from nemogate.proof.sandbox import CommandTimedOutError, ImageNotFoundError, SandboxError

from .docker_support import DOCKER, labelled, remove_labelled
from .sandbox_contract import SandboxContract, go

pytestmark = DOCKER

BASE = "python:3.12-slim"


@pytest.fixture
def sweep():
    token = "pytest-" + uuid.uuid4().hex[:12]
    yield token
    remove_labelled(token)


class TestDockerContract(SandboxContract):
    @pytest.fixture
    def make_sandbox(self, sweep):
        return lambda: DockerSandbox({"sweep": sweep})

    @pytest.fixture
    def base_ref(self):
        return BASE


def run_on_docker(sweep, body, **options):
    return go(lambda: DockerSandbox({"sweep": sweep, **options}), BASE, body)


def test_a_session_has_no_network_by_default_and_a_network_when_asked(sweep):
    # Breaks if `--network none` is not applied (a task's tests could then reach the internet) or
    # `network=True` is ignored (an image build could not reach a package index). The probe opens
    # a socket to a documentation address; only the route matters, so a refusal is the answer.
    probe = (
        'python -c "import socket;'
        "s=socket.socket();s.settimeout(3);"
        "s.connect(('192.0.2.1', 9))\" 2>&1 | tail -1"
    )

    async def body(sandbox, base):
        closed = await sandbox.session(base)
        reply = await closed.run(probe)
        assert "unreachable" in reply.stdout.lower() or "no route" in reply.stdout.lower()
        opened = await sandbox.session(base, network=True)
        reply = await opened.run(probe)
        assert "unreachable" not in reply.stdout.lower()
        await closed.aclose()
        await opened.aclose()

    run_on_docker(sweep, body)


def test_a_session_container_carries_the_owner_and_sweep_labels_and_is_removed(sweep):
    # Breaks if gc cannot find nemogate's containers (labels missing) or `aclose` leaves one.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        assert len(labelled("container", sweep)) == 1
        await session.aclose()
        assert labelled("container", sweep) == []

    run_on_docker(sweep, body)


def test_a_checkpoint_image_carries_the_sweep_label_and_outlives_its_container(sweep):
    # Breaks if committed images lose the label gc looks for (FACTS 15: the label comes from the
    # container, so no `-c LABEL` is passed) or are removed with the session.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        image = await session.acheckpoint()
        await session.aclose()
        assert image in labelled("image", sweep)
        assert await sandbox.has_image(image)

    run_on_docker(sweep, body)


def test_a_command_that_leaves_a_background_process_does_not_leak_it_into_the_next(sweep):
    # Breaks if `kill -KILL -1` is not run after the command: the sleeper would still be alive
    # (FACTS 15) and a checkpoint would not mean "no process state".
    async def body(sandbox, base):
        session = await sandbox.session(base)
        await session.run("sleep 300 >/dev/null 2>&1 &")
        listing = await session.run("cat /proc/[0-9]*/cmdline | tr '\\0' ' '")
        assert "sleep infinity" in listing.stdout  # PID 1 is spared
        assert "sleep 300" not in listing.stdout
        await session.aclose()

    run_on_docker(sweep, body)


def _events(container: str, since: int) -> list[str]:
    """`pause` and `unpause` events of one container from `since` up to a second from now."""
    done = subprocess.run(
        ["docker", "events", "--since", str(since), "--until", str(int(time.time()) + 1)]
        + ["--filter", f"container={container}", "--filter", "event=pause"]
        + ["--filter", "event=unpause", "--format", "{{.Action}}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.stdout.split()


def test_a_checkpoint_does_not_pause_the_container_but_a_plain_commit_does(sweep):
    # Breaks if `--pause=false` is dropped: the cgroup freezer would run on every boundary (and
    # fail rootless). The second half shows the event filter can see a pause at all, so an empty
    # first half is not a filter that matches nothing.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        started = int(time.time()) - 1
        await session.acheckpoint()
        assert _events(session._container, started) == []
        started = int(time.time()) - 1
        subprocess.run(["docker", "commit", session._container], capture_output=True, timeout=60)
        assert _events(session._container, started) == ["pause", "unpause"]
        await session.aclose()

    run_on_docker(sweep, body)


def test_a_working_directory_that_does_not_exist_is_an_error_not_a_result(sweep):
    # Breaks if Docker's own "OCI runtime exec failed" (exit 127, printed on stdout, FACTS 15)
    # reads as the command's output: the agent would take it for the result of its command.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        with pytest.raises(SandboxError, match="OCI runtime exec failed"):
            await session.run("true", cwd="/nonexistent")
        assert (await session.run("echo still-works")).stdout == "still-works\n"
        await session.aclose()

    run_on_docker(sweep, body)


def test_a_timeout_raises_and_the_session_stays_usable(sweep):
    # Breaks if a timeout kills the container (Docker's `timeout_kills_session` is False) or the
    # runaway command keeps running: the next command here must work and see no sleeper.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        with pytest.raises(CommandTimedOutError):
            await session.run("sleep 30", timeout=1)
        after = await session.run("echo alive")
        assert (after.exit_code, after.stdout) == (0, "alive\n")
        await session.aclose()

    run_on_docker(sweep, body)


def test_output_is_split_into_stdout_and_stderr_and_decoded_leniently(sweep):
    # Breaks if the streams are merged (the scorer reads stderr for failures) or a binary byte in
    # the output raises.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        reply = await session.run("echo out; echo err >&2; printf '\\377ok'")
        assert reply.stdout == "out\n�ok"
        assert reply.stderr == "err\n"
        await session.aclose()

    run_on_docker(sweep, body)


def test_output_over_the_cap_is_cut_and_flagged_without_blocking_the_command(sweep, monkeypatch):
    # Breaks if the cap is applied after the command ends (a loud command fills memory) or if a
    # full pipe blocks the command forever: `yes` writes until it is killed.
    from nemogate.proof import docker as docker_module

    monkeypatch.setattr(docker_module, "MAX_OUTPUT", 1000)

    async def body(sandbox, base):
        session = await sandbox.session(base)
        reply = await session.run("yes | head -c 100000", timeout=20)
        assert (len(reply.stdout), reply.truncated) == (1000, True)
        await session.aclose()

    run_on_docker(sweep, body)


def test_write_files_keeps_the_mode_of_a_directory_that_exists(sweep):
    # Breaks if the tar carries directory entries: Docker applies them to /tmp and the sticky
    # bit goes (1777 -> 0755, FACTS 15). Files land with mode 0644 and uid 0.
    async def body(sandbox, base):
        session = await sandbox.session(base)
        before = (await session.run("stat -c %a /tmp")).stdout
        await session.write_files({"/tmp/x/deep/file.txt": b"hi"})
        assert (await session.run("stat -c %a /tmp")).stdout == before == "1777\n"
        meta = await session.run("stat -c '%a %u %g' /tmp/x/deep/file.txt")
        assert meta.stdout == "644 0 0\n"
        await session.aclose()

    run_on_docker(sweep, body)


def test_write_files_works_in_a_container_without_network(sweep):
    # Breaks if `docker cp` needed the network: the default session has none (FACTS 15).
    async def body(sandbox, base):
        session = await sandbox.session(base)
        await session.write_files({"/work/n.txt": b"offline"})
        assert (await session.run("cat /work/n.txt")).stdout == "offline"
        await session.aclose()

    run_on_docker(sweep, body)


def test_layers_grow_by_one_per_fork_generation_and_not_for_a_commit_without_changes(sweep):
    # Breaks if the layer guard counts wrongly: it must see the real RootFS.Layers of an image.
    # Repeated commits of one container add one layer in total, a fork that changes something adds
    # one more, and a fork that changes nothing adds none (FACTS 15).
    async def body(sandbox, base):
        first = await sandbox.session(base)
        await first.write_files({"/work/a.txt": b"1"})
        one = await first.acheckpoint()
        await first.write_files({"/work/a.txt": b"22"})
        again = await first.acheckpoint()
        quiet = await sandbox.session(one)
        unchanged = await quiet.acheckpoint()
        fork = await sandbox.session(one)
        await fork.write_files({"/work/b.txt": b"333"})
        two = await fork.acheckpoint()
        counts = [await sandbox._layers(i) for i in (base, one, again, unchanged, two)]
        assert counts == [counts[0], counts[0] + 1, counts[0] + 1, counts[0] + 1, counts[0] + 2]
        for session in (first, quiet, fork):
            await session.aclose()

    run_on_docker(sweep, body)


def test_a_chain_past_the_layer_limit_is_refused_with_the_count(sweep, monkeypatch):
    # Breaks if a deep fork chain runs until the storage driver fails far from the cause. The
    # limit is lowered to two commits past the base so the test stays small; the real one is 100
    # (design 7.2). Each fork generation adds one layer (FACTS 15).
    from nemogate.proof import docker as docker_module

    async def body(sandbox, base):
        limit = await sandbox._layers(base) + 2
        monkeypatch.setattr(docker_module, "MAX_LAYERS", limit)
        image = base
        for generation in range(3):
            session = await sandbox.session(image)
            await session.write_files({"/work/n.txt": str(generation).encode()})
            image = await session.acheckpoint()
            await session.aclose()
        with pytest.raises(SandboxError, match=f"{limit + 1} layers"):
            await sandbox.session(image)

    run_on_docker(sweep, body)


def test_a_missing_image_is_has_image_false_and_a_session_error(sweep):
    # Breaks if "No such image" from the real CLI is not recognised: the contract uses a made-up
    # sha256, this one uses a plain missing reference.
    async def body(sandbox, base):
        assert await sandbox.has_image("nemogate-test-missing:0") is False
        with pytest.raises(ImageNotFoundError):
            await sandbox.session("nemogate-test-missing:0")

    run_on_docker(sweep, body)


def test_run_on_leaves_no_container_behind_after_a_timeout(sweep):
    # Breaks if run_on's container survives a killed command: the scorer would leave one per
    # timed-out score.
    async def body(sandbox, base):
        with pytest.raises(CommandTimedOutError):
            await sandbox.run_on(base, "sleep 30", timeout=1)
        assert labelled("container", sweep) == []

    run_on_docker(sweep, body)


def test_run_on_cleans_up_when_the_caller_is_cancelled(sweep):
    # Breaks if a cancelled score (a `wait_for` around the scorer) leaves its container.
    async def body(sandbox, base):
        task = asyncio.ensure_future(sandbox.run_on(base, "sleep 30", timeout=60))
        while not labelled("container", sweep):
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert labelled("container", sweep) == []

    run_on_docker(sweep, body)


def test_a_session_and_a_run_on_container_start_with_no_capabilities_and_no_new_privileges(sweep):
    # Breaks if the hardening flags are not applied by the daemon (a capability left in the
    # effective set, or setuid binaries able to gain privileges): the kernel's own view in
    # /proc/self/status is the proof, not the argv. Both container paths are checked.
    probe = "grep -E '^(CapEff|NoNewPrivs):' /proc/self/status"
    expected = "CapEff:\t0000000000000000\nNoNewPrivs:\t1\n"

    async def body(sandbox, base):
        session = await sandbox.session(base)
        assert (await session.run(probe)).stdout == expected
        assert (await sandbox.run_on(base, probe)).stdout == expected
        await session.aclose()

    run_on_docker(sweep, body)


def test_a_fork_bomb_is_stopped_by_the_pids_limit_and_the_session_stays_usable(sweep):
    # Breaks if `--pids-limit` is missing: all 200 sleepers would start (and a real bomb would
    # stall the host). With a limit of 64 fewer than 64 processes can exist at once. The script
    # kills and reaps its own sleepers, so the clean-up exec has room to start afterwards.
    count = (
        'python -c "import subprocess as s\n'
        "ps = []\n"
        "try:\n"
        "    for _ in range(200): ps.append(s.Popen(['sleep', '30']))\n"
        "except OSError: pass\n"
        "print(len(ps))\n"
        "for p in ps: p.kill()\n"
        'for p in ps: p.wait()"'
    )

    async def body(sandbox, base):
        session = await sandbox.session(base)
        alive = int((await session.run(count)).stdout.strip())
        assert 20 < alive <= 64
        assert (await session.run("echo after")).stdout == "after\n"
        await session.aclose()

    run_on_docker(sweep, body, pids_limit=64)


def test_a_command_that_leaves_the_pids_limit_full_ends_the_session_with_an_error(sweep):
    # Pins the cost of the limit (FACTS 15): sleepers that fill it leave no room for the
    # clean-up `docker exec`, so the command's own result is replaced by a SandboxError, loud and
    # not a hang, and `aclose` still removes the container.
    fill = "for i in $(seq 200); do sleep 30 & done 2>/dev/null; echo done"

    async def body(sandbox, base):
        session = await sandbox.session(base)
        with pytest.raises(SandboxError, match="process clean-up"):
            await session.run(fill)
        await session.aclose()
        assert labelled("container", sweep) == []

    run_on_docker(sweep, body, pids_limit=64)


def test_a_command_that_fills_memory_is_killed_by_the_memory_cap(sweep):
    # Breaks if `--memory` is not applied: the 600 MB allocation would succeed instead of being
    # OOM-killed (exit 137) under a 64m cap.
    fill = 'python -c "x = bytearray(600 * 1024 * 1024); print(len(x))"'

    async def body(sandbox, base):
        session = await sandbox.session(base)
        result = await session.run(fill)
        assert result.exit_code == 137
        assert "629145600" not in result.stdout
        await session.aclose()

    run_on_docker(sweep, body, memory="64m")
