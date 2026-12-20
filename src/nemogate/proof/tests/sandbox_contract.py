"""One contract every `Sandbox` backend must pass: the fake, the Docker driver, the Contree driver.

Subclass `SandboxContract` in a `Test...` class and define two fixtures:

- `make_sandbox`: a zero-argument callable returning a fresh `Sandbox`.
- `base_ref`: an OCI reference (or whatever `image_from` takes) of an image whose shell has
  `echo`, `cat`, `pwd`, `rm`, `sleep` and `exit`.

Commands here use only those, so a real backend runs them unchanged. Each test names the break it
catches: the property a seam user (the runner, the snapshot, the scorer) relies on.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from nemogate.proof.sandbox_api import (
    CommandTimedOutError,
    ImageNotFoundError,
    Sandbox,
)


def go(make_sandbox: Callable[[], Sandbox], base_ref: str, body: Callable[..., Awaitable[Any]]):
    """Run `body(sandbox, base_image)` on a fresh sandbox inside one event loop, then close it."""

    async def main():
        sandbox = make_sandbox()
        try:
            return await body(sandbox, await sandbox.image_from(base_ref))
        finally:
            await sandbox.aclose()

    return asyncio.run(main())


class SandboxContract:
    @pytest.fixture
    def make_sandbox(self) -> Callable[[], Sandbox]:
        raise NotImplementedError("the subclass defines make_sandbox")

    @pytest.fixture
    def base_ref(self) -> str:
        raise NotImplementedError("the subclass defines base_ref")

    @pytest.fixture
    def run(self, make_sandbox, base_ref):
        return lambda body: go(make_sandbox, base_ref, body)

    def test_isolation_is_stated_and_forks_share_nothing(self, make_sandbox):
        # Breaks if a backend leaves out its isolation facts or admits that a session can change
        # an image: the runner refuses a backend whose first field is False.
        sandbox = make_sandbox()
        assert sandbox.name
        assert sandbox.isolation.forks_share_nothing_writable is True
        assert sandbox.isolation.captures

    def test_image_from_gives_an_image_the_backend_has(self, run):
        # Breaks if image_from returns an id has_image does not know, or has_image says yes to
        # an id nobody made: the fork refusal ("image gone") would never fire or always fire.
        async def body(sandbox, base):
            assert base
            assert await sandbox.has_image(base) is True
            assert await sandbox.has_image("sha256:" + "0" * 64) is False

        run(body)

    def test_a_non_zero_exit_is_a_result_not_an_error(self, run):
        # Breaks if a failing command raises: the agent must see its failed tests as output.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            result = await session.run("exit 3")
            assert result.exit_code == 3
            assert result.truncated is False
            await session.aclose()

        run(body)

    def test_a_session_runs_in_the_cwd_and_env_it_was_given(self, run):
        # Breaks if cwd or env are dropped: path-less grep and glob would search the image's
        # default directory, not the repo (FACTS 9), and the task's env would vanish.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            cwd = await session.run("pwd", cwd="/tmp")
            assert cwd.stdout.strip() == "/tmp"
            env = await session.run("echo $NG_KEY", env={"NG_KEY": "forty-two"})
            assert env.stdout.strip() == "forty-two"
            await session.aclose()

        run(body)

    def test_a_command_past_its_timeout_raises_command_timed_out(self, run):
        # Breaks if a timeout comes back as an ordinary result: the scorer would read a hung
        # test run as a plain failure instead of the timeout notice.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            with pytest.raises(CommandTimedOutError):
                await session.run("sleep 30", timeout=1)
            with pytest.raises(CommandTimedOutError):
                await sandbox.run_on(base, "sleep 30", timeout=1)
            await session.aclose()

        run(body)

    def test_a_session_on_an_unknown_image_raises_image_not_found(self, run):
        # Breaks if a missing image surfaces as a generic failure or an empty filesystem: a fork
        # from a removed image would run on nothing and prove nothing.
        async def body(sandbox, base):
            with pytest.raises(ImageNotFoundError):
                await sandbox.session("sha256:" + "0" * 64)
            with pytest.raises(ImageNotFoundError):
                await sandbox.run_on("sha256:" + "0" * 64, "echo hi")

        run(body)

    def test_write_files_then_run_sees_them(self, run):
        # Breaks if write_files does not reach the filesystem the commands run on.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            await session.write_files({"/work/a.txt": b"alpha"})
            seen = await session.run("cat /work/a.txt")
            assert (seen.exit_code, seen.stdout) == (0, "alpha")
            await session.aclose()

        run(body)

    def test_a_checkpoint_stays_immutable_after_later_writes(self, run):
        # Breaks if a checkpoint id is a live handle to the session: the pre_image of a crossing
        # would change as the run goes on, and a fork from it would start from the wrong state.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            await session.write_files({"/work/a.txt": b"one"})
            first = await session.acheckpoint()
            await session.write_files({"/work/a.txt": b"two"})
            await session.run("echo three > /work/b.txt")
            second = await session.acheckpoint()
            assert first != second
            assert await sandbox.has_image(first) and await sandbox.has_image(second)
            old = await sandbox.run_on(first, "cat /work/a.txt")
            assert old.stdout == "one"
            assert (await sandbox.run_on(first, "cat /work/b.txt")).exit_code != 0
            new = await sandbox.run_on(second, "cat /work/a.txt")
            assert new.stdout == "two"
            assert (await sandbox.run_on(second, "cat /work/b.txt")).stdout == "three\n"
            await session.aclose()

        run(body)

    def test_the_sync_checkpoint_matches_the_async_one(self, run):
        # Breaks if the sync twin (used when a graph runs with `invoke`, in a worker thread)
        # returns an id that does not hold the session's files.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            await session.write_files({"/work/a.txt": b"sync"})
            image = await asyncio.to_thread(session.checkpoint)
            assert await sandbox.has_image(image)
            assert (await sandbox.run_on(image, "cat /work/a.txt")).stdout == "sync"
            await session.aclose()

        run(body)

    def test_two_sessions_from_one_image_are_independent(self, run):
        # Breaks if sessions share a writable layer: a fork's repair would leak into the source
        # run, and two parallel runs would see each other's edits.
        async def body(sandbox, base):
            first = await sandbox.session(base)
            second = await sandbox.session(base)
            await first.write_files({"/work/only-first.txt": b"1"})
            assert (await second.run("cat /work/only-first.txt")).exit_code != 0
            await second.write_files({"/work/only-second.txt": b"2"})
            assert (await first.run("cat /work/only-second.txt")).exit_code != 0
            again = await sandbox.session(base)
            assert (await again.run("cat /work/only-first.txt")).exit_code != 0
            for session in (first, second, again):
                await session.aclose()

        run(body)

    def test_a_session_never_changes_the_image_it_started_from(self, run):
        # Breaks if writes land on the base image: the next run from the same base would start
        # dirty.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            await session.write_files({"/work/a.txt": b"x"})
            await session.run("echo y > /work/b.txt")
            await session.acheckpoint()
            assert (await sandbox.run_on(base, "cat /work/a.txt")).exit_code != 0
            assert (await sandbox.run_on(base, "cat /work/b.txt")).exit_code != 0
            await session.aclose()

        run(body)

    def test_run_on_sees_files_and_leaves_the_image_unchanged(self, run):
        # Breaks if run_on writes through to the image: scoring a task (which adds test files)
        # would change the state the next score reads.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            await session.write_files({"/work/keep.txt": b"kept"})
            image = await session.acheckpoint()
            seen = await sandbox.run_on(
                image, "cat /work/extra.txt /work/keep.txt", files={"/work/extra.txt": b"extra,"}
            )
            assert (seen.exit_code, seen.stdout) == (0, "extra,kept")
            await sandbox.run_on(image, "echo gone > /work/scratch.txt && rm /work/keep.txt")
            after = await sandbox.run_on(image, "cat /work/keep.txt")
            assert (after.exit_code, after.stdout) == (0, "kept")
            assert (await sandbox.run_on(image, "cat /work/extra.txt")).exit_code != 0
            assert (await sandbox.run_on(image, "cat /work/scratch.txt")).exit_code != 0
            await session.aclose()

        run(body)

    def test_a_closed_session_leaves_its_checkpoints_usable(self, run):
        # Breaks if aclose takes the images with it: a paired sweep forks from the source's
        # pre_image after the source run has ended and closed its session.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            await session.write_files({"/work/a.txt": b"left"})
            image = await session.acheckpoint()
            await session.aclose()
            await session.aclose()  # idempotent
            assert await sandbox.has_image(image)
            assert (await sandbox.run_on(image, "cat /work/a.txt")).stdout == "left"

        run(body)

    def test_a_checkpoint_can_start_a_new_session(self, run):
        # Breaks if checkpoint ids cannot be reopened: a fork opens a session on pre_image.
        async def body(sandbox, base):
            source = await sandbox.session(base)
            await source.write_files({"/work/a.txt": b"from source"})
            image = await source.acheckpoint()
            await source.aclose()
            fork = await sandbox.session(image)
            assert (await fork.run("cat /work/a.txt")).stdout == "from source"
            await fork.run("echo forked > /work/a.txt")
            assert (await sandbox.run_on(image, "cat /work/a.txt")).stdout == "from source"
            await fork.aclose()

        run(body)

    def test_the_agent_backend_executes_in_the_session(self, run):
        # Breaks if the agent's commands run on a different filesystem than the session's: the
        # scorer and the checkpoints would not see what the agent did.
        async def body(sandbox, base):
            session = await sandbox.session(base)
            backend = session.agent_backend(cwd="/work")
            await session.write_files({"/work/seed.txt": b"seed"})
            reply = await backend.aexecute("cat seed.txt")
            assert (reply.exit_code, reply.output) == (0, "seed")
            await backend.aexecute("echo made > made.txt")
            image = await session.acheckpoint()
            assert (await sandbox.run_on(image, "cat /work/made.txt")).stdout == "made\n"
            await session.aclose()

        run(body)

    def test_aclose_is_idempotent(self, make_sandbox):
        # Breaks if closing twice raises: the runner closes in `finally` and the CLI closes again.
        async def main():
            sandbox = make_sandbox()
            await sandbox.aclose()
            await sandbox.aclose()

        asyncio.run(main())
