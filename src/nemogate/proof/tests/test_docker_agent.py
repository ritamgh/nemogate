"""The deepagents backend of a Docker session, against a real daemon.

Marked `docker`: skipped, not failed, when `docker info` does not answer. What the argv looks like
without a daemon is in `test_docker_argv.py`. Every container and image a test makes carries that
test's own sweep label, and the fixture removes exactly those.
"""

import asyncio
import uuid

import pytest

from nemogate.proof.docker import DockerSandbox

from .docker_support import DOCKER, remove_labelled
from .sandbox_contract import go

pytestmark = DOCKER

BASE = "python:3.12-slim"


@pytest.fixture
def sweep():
    token = "pytest-" + uuid.uuid4().hex[:12]
    yield token
    remove_labelled(token)


def with_backend(sweep, body):
    """Run `body(session, backend)` where `backend` is the agent backend at cwd /repo."""

    async def inner(sandbox, base):
        session = await sandbox.session(base)
        await session.run("mkdir -p /repo")
        return await body(session, session.agent_backend(cwd="/repo"))

    return go(lambda: DockerSandbox({"sweep": sweep}), BASE, inner)


def test_write_read_edit_grep_glob_round_trip_at_the_repo_directory(sweep):
    # Breaks if any file tool is not wired to the container: `upload_files` is what write and
    # edit use, `execute` at cwd /repo is what read, grep and glob use. The path-less grep and the
    # relative glob only find the file if commands start in /repo (a backend without cwd would
    # search the image's default directory).
    async def body(session, backend):
        written = await backend.awrite("/repo/pkg/mod.py", "alpha = 1\nbeta = 2\n")
        assert (written.error, written.path) == (None, "/repo/pkg/mod.py")

        read = await backend.aread("/repo/pkg/mod.py")
        assert read.error is None
        assert read.file_data["content"] == "alpha = 1\nbeta = 2"

        edited = await backend.aedit("/repo/pkg/mod.py", "beta = 2", "beta = 3")
        assert (edited.error, edited.path, edited.occurrences) == (None, "/repo/pkg/mod.py", 1)
        assert (await backend.aread("/repo/pkg/mod.py")).file_data["content"].endswith("beta = 3")

        found = await backend.agrep("beta")
        assert found.error is None
        assert [(m["path"], m["line"], m["text"]) for m in found.matches] == [
            ("./pkg/mod.py", 2, "beta = 3")
        ]

        globbed = await backend.aglob("**/*.py", "/repo")
        assert globbed.error is None
        assert [m["path"] for m in globbed.matches] == ["/repo/pkg/mod.py"]

        # the container, not a host file, now holds the edit
        shown = await session.run("cat /repo/pkg/mod.py")
        assert shown.stdout == "alpha = 1\nbeta = 3\n"

    with_backend(sweep, body)


def test_the_blocking_file_tools_work_from_a_worker_thread(sweep):
    # Breaks if the sync `write`, `read` and `edit` (what a graph run with `invoke` calls, off the
    # loop's thread) cannot reach the container: they hop onto the session's own loop.
    async def body(session, backend):
        def tools():
            assert backend.write("/repo/t.txt", "one\ntwo\n").error is None
            assert backend.edit("/repo/t.txt", "two", "2").occurrences == 1
            return backend.read("/repo/t.txt").file_data["content"]

        assert await asyncio.to_thread(tools) == "one\n2"

    with_backend(sweep, body)


def test_a_large_edit_goes_through_two_uploads_and_a_replace_in_the_container(sweep):
    # Breaks if `upload_files` mishandles the temp files of a big edit (`/tmp/.deepagents_edit_*`
    # past the inline limit): the replacement would fail or touch the wrong text.
    async def body(session, backend):
        big = "line\n" * 200_000 + "needle\n"
        assert (await backend.awrite("/repo/big.txt", big)).error is None
        done = await backend.aedit("/repo/big.txt", "needle", "N" * 300_000)
        assert (done.error, done.occurrences) == (None, 1)
        size = await session.run("wc -c < /repo/big.txt")
        assert size.stdout.strip() == str(len(big) - len("needle") + 300_000)
        leftovers = await session.run("ls -A /tmp | grep deepagents_edit | wc -l")
        assert leftovers.stdout.strip() == "0"

    with_backend(sweep, body)


def test_upload_reports_each_file_on_its_own(sweep):
    # Breaks if one bad path fails the batch or raises (the protocol asks for partial success):
    # a relative path is `invalid_path`, the good file is still written, and a path through a
    # regular file fails on its own with Docker's reason.
    async def body(session, backend):
        await backend.aupload_files([("/repo/file", b"x")])
        responses = await backend.aupload_files(
            [("relative.txt", b"a"), ("/repo/ok.bin", b"\x00\xff"), ("/repo/file/inner", b"c")]
        )
        assert [(r.path, r.error) for r in responses][:2] == [
            ("relative.txt", "invalid_path"),
            ("/repo/ok.bin", None),
        ]
        assert responses[2].path == "/repo/file/inner"
        assert responses[2].error and responses[2].error != "invalid_path"
        again = await backend.adownload_files(["/repo/ok.bin"])
        assert again[0].content == b"\x00\xff"

    with_backend(sweep, body)


def test_download_returns_bytes_and_names_what_is_missing_or_a_directory(sweep):
    # Breaks if a missing file or a directory comes back as content or as an exception: the
    # protocol wants `file_not_found` and `is_directory` per path, the others still delivered.
    async def body(session, backend):
        await session.run("printf 'hello' > /repo/a.txt; mkdir -p /repo/d; ln -s a.txt /repo/link")
        got = await backend.adownload_files(
            ["/repo/a.txt", "/repo/nope", "/repo/d", "/repo/link", "rel.txt"]
        )
        assert [(r.path, r.content, r.error) for r in got] == [
            ("/repo/a.txt", b"hello", None),
            ("/repo/nope", None, "file_not_found"),
            ("/repo/d", None, "is_directory"),
            ("/repo/link", b"hello", None),
            ("rel.txt", None, "invalid_path"),
        ]

    with_backend(sweep, body)


def test_a_cancelled_aexecute_does_not_break_the_next_command(sweep):
    # Breaks if cancelling the caller (deepagents wraps grep and glob in `asyncio.wait_for`)
    # leaves the container half-run or its lock free: the next command must wait for the first,
    # then run normally (the failure FACTS 9 records for Contree).
    async def body(session, backend):
        first = asyncio.ensure_future(backend.aexecute("sleep 2; echo first >> /repo/log"))
        await asyncio.sleep(0.5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = await backend.aexecute("echo second >> /repo/log; cat /repo/log")
        assert (second.exit_code, second.output) == (0, "first\nsecond\n")

    with_backend(sweep, body)


def test_a_timeout_from_wait_for_around_a_tool_leaves_the_backend_usable(sweep):
    # Breaks if `asyncio.wait_for` around a backend call (what the grep tool does) breaks the
    # session: the next call must still work.
    async def body(session, backend):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(backend.aexecute("sleep 3"), 0.5)
        assert (await backend.aexecute("echo ok")).output == "ok\n"

    with_backend(sweep, body)


def test_a_background_process_started_by_a_command_is_gone_after_it(sweep):
    # Breaks if the agent's own `command &` outlives its command: the next command and every
    # checkpoint would carry process state that a fork cannot restore.
    async def body(session, backend):
        started = await backend.aexecute("sleep 600 &\necho started")
        assert (started.exit_code, started.output) == (0, "started\n")
        listing = await backend.aexecute("cat /proc/[0-9]*/cmdline | tr '\\0' ' '")
        assert "sleep infinity" in listing.output  # PID 1 is spared
        assert "sleep 600" not in listing.output

    with_backend(sweep, body)


def test_commands_start_in_the_repo_directory_and_report_their_exit_code(sweep):
    # Breaks if `cwd` is dropped (pwd would be the image's directory) or a failing command is
    # raised instead of returned with its code.
    async def body(session, backend):
        shown = await backend.aexecute("pwd")
        assert (shown.exit_code, shown.output.strip()) == (0, "/repo")
        failed = await backend.aexecute("echo oops >&2; exit 3")
        assert (failed.exit_code, failed.output) == (3, "oops\n")
        assert backend.id.startswith("docker-") and len(backend.id) == len("docker-") + 12

    with_backend(sweep, body)
