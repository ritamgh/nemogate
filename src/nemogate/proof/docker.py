"""The Docker sandbox: the proof's default backend, driven through the `docker` CLI.

Nothing here imports a Docker SDK: every call is an argv list handed to
`asyncio.create_subprocess_exec` (`_spawn`), never a shell on the host, so the core needs no new
dependency and no model, task or record text can reach a host shell. What each call does and what
the real daemon answered (Docker 29.9.2, containerd image store) is in docs/FACTS.md section 15;
`proof/tests/test_docker_live.py` runs the contract against a real daemon and
`proof/tests/test_docker_argv.py` pins the argv with a fake CLI.

A session is one container started with `sleep infinity` as PID 1. Each command is
`docker exec ... timeout -s KILL <t> sh -c <command>`, followed by `kill -KILL -1`, so no process
outlives a command and a checkpoint (`docker commit`) needs no pause. An image id is what
`docker image inspect` calls `Id`; a checkpoint is a new image of the container's root filesystem.
"""

import asyncio
import io
import json
import math
import os
import posixpath
import re
import shlex
import socket
import tarfile
import time
import uuid
from collections.abc import Callable, Coroutine, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, NoReturn

from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse, FileUploadResponse
from deepagents.backends.sandbox import BaseSandbox

from nemogate.proof.sandbox import (
    DEFAULT_TIMEOUT_S,
    MAX_OUTPUT,
    CommandResult,
    CommandTimedOutError,
    ImageNotFoundError,
    Isolation,
    SandboxError,
    SandboxUnavailableError,
    shielded,
)

MAX_LAYERS = 100  # an image with more is refused (design 7.2): overlay2 fails near 125
_HOST_GRACE_S = 30.0  # how long past the in-container timeout the docker client may take to return
_REAP_TIMEOUT_S = 60.0
_PULL_TIMEOUT_S = 3600.0
_PROBE_TIMEOUT_S = 30.0
_CLEANUP_TIMEOUT_S = 60.0
_START_TIMEOUT_S = 300.0
_CONTROL_CAP = 16 * 1024 * 1024  # bytes kept of what a docker call itself prints
_TRANSFER_TIMEOUT_S = 600.0  # docker cp and docker commit move a whole filesystem
_REAP = "kill -KILL -1 2>/dev/null; true"  # PID 1 (`sleep infinity`) ignores it (FACTS 15)
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_MEMORY = re.compile(r"\d+[bkmgBKMG]?")
_TOKEN = re.compile(r"[A-Za-z0-9_.-]+")
_OPTIONS = ("docker", "memory", "cpus", "sweep")
_TAR_OVERHEAD = 1024 * 1024  # room for tar headers and padding around a file of MAX_OUTPUT bytes

_spawn = asyncio.create_subprocess_exec  # the one place a process starts; tests replace it
_clock = time.monotonic  # tests replace it to place a kill before or at the timeout


@dataclass
class _Done:
    code: int
    stdout: bytes
    stderr: bytes
    truncated: bool
    hung: bool = False  # the client passed its deadline and was killed


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _daemon_down(message: str) -> bool:
    return "Cannot connect to the Docker daemon" in message or "docker daemon running" in message


def _message(done: _Done) -> str:
    return (_text(done.stderr).strip() or _text(done.stdout).strip() or "no output")[:2000]


def _fail(done: _Done, what: str) -> NoReturn:
    """Raise for a docker call that did not do what was asked: unavailable if the daemon is gone."""
    message = _message(done)
    if done.hung:
        raise SandboxUnavailableError(f"docker {what} did not return; the daemon may be stuck")
    if _daemon_down(message):
        raise SandboxUnavailableError(f"docker {what}: {message}")
    raise SandboxError(f"docker {what} failed (exit {done.code}): {message}")


async def _drain(reader: asyncio.StreamReader, cap: int) -> tuple[bytes, bool]:
    """Read a stream to its end, keeping at most `cap` bytes (the rest is discarded)."""
    kept = bytearray()
    cut = False
    while chunk := await reader.read(65536):
        room = cap - len(kept)
        kept += chunk[:room]
        cut = cut or len(chunk) > room
    return bytes(kept), cut


async def _call(
    binary: str,
    argv: list[str],
    *,
    data: bytes | None = None,
    deadline: float | None = None,
    cap: int = _CONTROL_CAP,
) -> _Done:
    """Run `binary argv`, feed `data` to its stdin, and collect up to `cap` bytes per stream.

    A client still running at `deadline` seconds is killed and reported as `hung`. A cancelled
    caller kills the client too, so no `docker` process outlives the call that wanted it.
    """
    try:
        proc = await _spawn(
            binary,
            *argv,
            stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise SandboxUnavailableError(
            f"the docker CLI {binary!r} cannot be run ({exc}); install Docker or put it on PATH"
        ) from exc

    async def talk() -> _Done:
        if data is not None:
            with suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(data)
                await proc.stdin.drain()
                proc.stdin.close()
        (out, out_cut), (err, err_cut) = await asyncio.gather(
            _drain(proc.stdout, cap), _drain(proc.stderr, cap)
        )
        return _Done(await proc.wait(), out, err, out_cut or err_cut)

    try:
        return await asyncio.wait_for(talk(), deadline)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return _Done(-1, b"", b"", False, hung=True)
    except BaseException:
        with suppress(ProcessLookupError):
            proc.kill()
        raise


def _tar(files: Mapping[str, bytes]) -> bytes:
    """One tar of files only: Docker applies a directory entry to a directory that exists, and
    /tmp would lose its sticky bit (FACTS 15). Missing parents are created by the extraction."""
    buffer = io.BytesIO()
    now = int(time.time())
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for path, content in files.items():
            if not posixpath.isabs(path):
                raise ValueError(f"write_files needs absolute paths, got {path!r}")
            name = posixpath.normpath(path).lstrip("/")
            if not name:
                raise ValueError(f"write_files needs a file path, got {path!r}")
            member = tarfile.TarInfo(name)
            member.size = len(content)
            member.mode = 0o644
            member.mtime = now
            tar.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def _limit(timeout: int | None) -> int:
    """Seconds for `timeout -s KILL`: a missing or zero value means the default, never none,
    because coreutils reads 0 as "no timeout" and a hung command would hang the run."""
    return max(1, int(timeout)) if timeout else DEFAULT_TIMEOUT_S


def _from_thread[T](
    loop: asyncio.AbstractEventLoop, make: Callable[[], Coroutine[Any, Any, T]], sync: str
) -> T:
    """Run an async method from a worker thread (a graph run with `invoke` calls sync hooks
    there). On the loop's own thread it would wait for itself, so that is an error."""
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        raise SandboxError(f"{sync}() would block the event loop's own thread; use a{sync}() there")
    return asyncio.run_coroutine_threadsafe(make(), loop).result()


class DockerSandbox:
    """`Sandbox` over the `docker` CLI. Options (config `sandboxes.docker`): `docker` (CLI path),
    `memory` and `cpus` (limits per container), `sweep` (the label token; random by default)."""

    name = "docker"
    isolation = Isolation(
        forks_share_nothing_writable=True,
        captures="the container's root filesystem (docker commit); volumes and processes are not",
        processes_survive_commands=False,
        network_default=False,
        images_are_local=True,
        timeout_kills_session=False,
    )

    def __init__(self, options: Mapping[str, Any] | None = None):
        options = dict(options or {})
        unknown = sorted(set(options) - set(_OPTIONS))
        if unknown:
            raise ValueError(
                f"unknown docker sandbox option(s) {unknown}; allowed: {', '.join(_OPTIONS)}"
            )
        self._binary = str(options.get("docker") or "docker")
        memory, cpus = options.get("memory"), options.get("cpus")
        if memory is not None and not _MEMORY.fullmatch(str(memory)):
            raise ValueError(f"docker sandbox option memory {memory!r} is not like '512m' or '2g'")
        if cpus is not None and not _positive_number(str(cpus)):
            raise ValueError(f"docker sandbox option cpus {cpus!r} is not a positive number")
        sweep = str(options.get("sweep") or uuid.uuid4().hex[:12])
        if not _TOKEN.fullmatch(sweep):
            raise ValueError(f"docker sandbox option sweep {sweep!r} must match [A-Za-z0-9_.-]+")
        self._limits = [
            *(["--memory", str(memory)] if memory is not None else []),
            *(["--cpus", str(cpus)] if cpus is not None else []),
        ]
        self._labels = [
            *("--label", f"nemogate.owner={socket.gethostname()}:{os.getpid()}"),
            *("--label", f"nemogate.sweep={sweep}"),
        ]
        self._sweep = sweep
        self._ready = False
        self._sessions: set[DockerSession] = set()

    # -- the CLI ---------------------------------------------------------------------------
    async def _probe(self) -> None:
        done = await _call(
            self._binary,
            ["version", "--format", "{{.Server.Version}}"],
            deadline=_PROBE_TIMEOUT_S,
        )
        if done.hung or done.code != 0:
            raise SandboxUnavailableError(
                "the Docker daemon is not reachable"
                + ("" if done.hung else f": {_message(done)}")
                + "; start it (and check `docker info`)"
            )
        self._ready = True

    async def _docker(
        self,
        *argv: str,
        data: bytes | None = None,
        deadline: float | None = 120.0,
        cap: int = _CONTROL_CAP,
    ) -> _Done:
        if not self._ready:
            await self._probe()
        return await _call(self._binary, list(argv), data=data, deadline=deadline, cap=cap)

    def _flags(self, network: bool) -> list[str]:
        return ["--network", "bridge" if network else "none", *self._labels, *self._limits]

    async def _remove(self, container: str) -> None:
        """`docker rm -f`; a container that is already gone is not an error."""
        done = await self._docker("rm", "-f", container, deadline=_CLEANUP_TIMEOUT_S)
        if done.hung or (done.code != 0 and "No such container" not in _message(done)):
            _fail(done, f"rm -f {container[:12]}")

    # -- images ----------------------------------------------------------------------------
    async def _inspect(self, image: str) -> dict | None:
        """`docker image inspect` as a dict, or None if the daemon has no such image."""
        if not image or image.startswith("-"):
            return None
        done = await self._docker("image", "inspect", image)
        if done.hung or done.code != 0:
            if not done.hung and "no such image" in _message(done).lower():
                return None
            _fail(done, f"image inspect {image}")
        try:
            return json.loads(done.stdout)[0]
        except (ValueError, IndexError, TypeError) as exc:
            raise SandboxError(f"docker image inspect {image} printed no image: {exc}") from exc

    async def _existing(self, image: str) -> dict:
        info = await self._inspect(image)
        if info is None:
            raise ImageNotFoundError(
                f"image {image!r} is not on this Docker daemon "
                "(removed, or made on another machine)"
            )
        return info

    @staticmethod
    def _refuse_volumes(info: dict, image: str) -> None:
        volumes = (info.get("Config") or {}).get("Volumes")
        if volumes:
            raise SandboxError(
                f"image {image} declares volumes {sorted(volumes)}: writes under a volume are not "
                "part of a checkpoint, so a fork would lose them"
            )

    async def _layers(self, image: str) -> int:
        return len((await self._existing(image)).get("RootFS", {}).get("Layers", []))

    async def image_from(self, ref: str) -> str:
        if not ref or ref.startswith("-"):
            raise ImageNotFoundError(f"{ref!r} is not an image reference")
        info = await self._inspect(ref)
        if info is None:
            done = await self._docker("pull", ref, deadline=_PULL_TIMEOUT_S)
            if done.hung or done.code != 0:
                raise SandboxUnavailableError(
                    f"docker pull {ref} failed ({'hung' if done.hung else _message(done)}); "
                    "the base image must be on this machine before a sweep starts"
                )
            info = await self._existing(ref)
        self._refuse_volumes(info, ref)
        return info["Id"]

    async def has_image(self, image: str) -> bool:
        return await self._inspect(image) is not None

    # -- sessions and one-off commands -----------------------------------------------------
    async def session(self, image: str, *, network: bool = False) -> "DockerSession":
        info = await self._existing(image)
        self._refuse_volumes(info, image)
        layers = len(info.get("RootFS", {}).get("Layers", []))
        if layers > MAX_LAYERS:
            raise SandboxError(
                f"image {image} has {layers} layers (limit {MAX_LAYERS}): a longer fork chain "
                "would fail in the storage driver; start from a fresh base image instead"
            )
        done = await self._docker(
            "run",
            "-d",
            "--entrypoint",
            "sleep",
            *self._flags(network),
            image,
            "infinity",
            deadline=_START_TIMEOUT_S,
        )
        container = _text(done.stdout).strip().splitlines()[-1:] or [""]
        if done.hung or done.code != 0 or not _CONTAINER_ID.fullmatch(container[0]):
            _fail(done, f"run {image}")
        session = DockerSession(self, container[0])
        self._sessions.add(session)
        return session

    async def run_on(
        self,
        image: str,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        files: Mapping[str, bytes] | None = None,
        timeout: int | None = None,
    ) -> CommandResult:
        await self._existing(image)
        limit = _limit(timeout)
        archive = _tar(files) if files else None
        name = f"nemogate-{self._sweep}-{uuid.uuid4().hex[:12]}"
        script = f"timeout -s KILL {limit} sh -c {shlex.quote(command)}"
        create = [
            "create",
            *("--name", name),
            *("--entrypoint", "sh"),
            *self._flags(False),
            *(["-w", cwd] if cwd else []),
            *(arg for key, value in (env or {}).items() for arg in ("-e", f"{key}={value}")),
            image,
            "-c",
            script,
        ]
        try:
            done = await self._docker(*create)
            if done.hung or done.code != 0:
                _fail(done, f"create {image}")
            if archive is not None:
                done = await self._docker(
                    "cp", "-", f"{name}:/", data=archive, deadline=_TRANSFER_TIMEOUT_S
                )
                if done.hung or done.code != 0:
                    _fail(done, "cp")
            started = _clock()
            done = await self._docker(
                "start", "-a", name, deadline=limit + _HOST_GRACE_S, cap=MAX_OUTPUT
            )
            elapsed = _clock() - started
        finally:
            # A leftover disposable container is labelled and `gc` removes it; losing the score
            # (or masking the error that is in flight) over it would be worse.
            cleanup = asyncio.ensure_future(self._remove(name))
            cleanup.add_done_callback(lambda task: task.cancelled() or task.exception())
            with suppress(SandboxError):
                await asyncio.shield(cleanup)
        return _result(done, limit, elapsed, "start")

    async def aclose(self) -> None:
        """Remove every container still open; one failing does not leave the others behind."""
        first: SandboxError | None = None
        for session in list(self._sessions):
            try:
                await session.aclose()
            except SandboxError as exc:
                first = first or exc
        if first is not None:
            raise first


def _positive_number(text: str) -> bool:
    try:
        return math.isfinite(float(text)) and float(text) > 0
    except ValueError:
        return False


def _result(done: _Done, limit: int, elapsed: float, what: str) -> CommandResult:
    """Turn a finished `exec` or `start -a` into the command's result, or the error it was."""
    if done.hung:
        raise CommandTimedOutError(
            f"command did not return {_HOST_GRACE_S:g}s after its {limit}s timeout; client killed"
        )
    if done.code == 137 and elapsed >= limit:
        raise CommandTimedOutError(f"command exceeded its {limit}s timeout and was killed")
    out, err = _text(done.stdout), _text(done.stderr)
    if done.code in (126, 127) and out.startswith("OCI runtime exec failed"):
        raise SandboxError(out.strip())  # Docker 29 prints this on stdout (FACTS 15)
    if done.code != 0 and (err.startswith("Error response from daemon:") or _daemon_down(err)):
        _fail(done, what)
    return CommandResult(done.code, out, err, done.truncated)


class DockerSession:
    """One container: a writable filesystem kept between commands, one command at a time."""

    def __init__(self, sandbox: DockerSandbox, container: str):
        self._sandbox = sandbox
        self._container = container
        self._lock = asyncio.Lock()
        self._loop = asyncio.get_running_loop()
        self._closed = False

    def _open(self) -> None:
        if self._closed:
            raise SandboxError("the session is closed")

    async def _reap(self, *, raising: bool) -> None:
        """Kill whatever the last command left running. With an error already in flight a failure
        here is dropped, so the first error is the one the caller sees."""
        try:
            done = await self._sandbox._docker(
                "exec", self._container, "sh", "-c", _REAP, deadline=_REAP_TIMEOUT_S
            )
            if done.hung or done.code != 0:
                _fail(done, "exec (process clean-up)")
        except SandboxError:
            if raising:
                raise

    async def _exec(
        self, command: str, cwd: str | None, env: Mapping[str, str] | None, timeout: int | None
    ) -> CommandResult:
        self._open()
        limit = _limit(timeout)
        argv = [
            "exec",
            *(["-w", cwd] if cwd else []),
            *(arg for key, value in (env or {}).items() for arg in ("-e", f"{key}={value}")),
            self._container,
            *("timeout", "-s", "KILL", str(limit), "sh", "-c", command),
        ]
        started = _clock()
        try:
            done = await self._sandbox._docker(
                *argv, deadline=limit + _HOST_GRACE_S, cap=MAX_OUTPUT
            )
        except BaseException:
            await self._reap(raising=False)
            raise
        elapsed = _clock() - started
        await self._reap(raising=True)
        return _result(done, limit, elapsed, "exec")

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
    ) -> CommandResult:
        return await shielded(self._lock, self._exec(command, cwd, env, timeout))

    async def _copy(self, archive: bytes) -> None:
        self._open()
        done = await self._sandbox._docker(
            "cp", "-", f"{self._container}:/", data=archive, deadline=_TRANSFER_TIMEOUT_S
        )
        if done.hung or done.code != 0:
            _fail(done, "cp")

    async def write_files(self, files: Mapping[str, bytes]) -> None:
        if not files:
            return
        await shielded(self._lock, self._copy(_tar(files)))

    async def _copy_out(self, path: str) -> _Done:
        self._open()
        # -L: a symlink is followed, so the agent reads what the path leads to, like `cat`.
        return await self._sandbox._docker(
            "cp",
            "-L",
            f"{self._container}:{path}",
            "-",
            deadline=_TRANSFER_TIMEOUT_S,
            cap=MAX_OUTPUT + _TAR_OVERHEAD,
        )

    async def read_file(self, path: str) -> _Done:
        """`docker cp CID:path -`: the raw answer, a tar of the file (or of the directory)."""
        return await shielded(self._lock, self._copy_out(path))

    async def _commit(self) -> str:
        self._open()
        # `--pause=false` (Docker 29 calls it deprecated and prints a notice before the id):
        # no process outlives a command, and skipping the pause avoids the cgroup freezer.
        done = await self._sandbox._docker(
            "commit", "--pause=false", self._container, deadline=_TRANSFER_TIMEOUT_S
        )
        if done.hung or done.code != 0:
            _fail(done, "commit")
        ids = _IMAGE_ID.findall(_text(done.stdout))
        if not ids:
            raise SandboxError(f"docker commit printed no image id: {_message(done)}")
        return ids[-1]

    async def acheckpoint(self) -> str:
        return await shielded(self._lock, self._commit())

    def checkpoint(self) -> str:
        return _from_thread(self._loop, self.acheckpoint, "checkpoint")

    def agent_backend(self, *, cwd: str | None) -> "DockerAgentBackend":
        return DockerAgentBackend(self, cwd)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._sandbox._sessions.discard(self)
        await asyncio.shield(asyncio.ensure_future(self._sandbox._remove(self._container)))


def _upload_error(exc: SandboxError) -> str:
    """The protocol's error code for a failed copy-in when Docker's reason matches one, else the
    reason itself (a backend-specific string is allowed)."""
    text = str(exc).lower()
    if "permission denied" in text or "read-only" in text:
        return "permission_denied"
    if "is a directory" in text or "cannot overwrite directory" in text:
        return "is_directory"
    return str(exc)


def _download(path: str, done: _Done) -> FileDownloadResponse:
    """Turn the tar of `docker cp CID:path -` into the file's bytes, or the protocol's error."""
    if done.hung or done.code != 0:
        message = _message(done)
        lowered = message.lower()
        if not done.hung and ("could not find" in lowered or "no such file" in lowered):
            return FileDownloadResponse(path=path, content=None, error="file_not_found")
        if not done.hung and "permission denied" in lowered:
            return FileDownloadResponse(path=path, content=None, error="permission_denied")
        try:
            _fail(done, "cp")
        except SandboxUnavailableError:
            raise
        except SandboxError as exc:
            return FileDownloadResponse(path=path, content=None, error=str(exc))
    try:
        with tarfile.open(fileobj=io.BytesIO(done.stdout), mode="r|") as tar:
            member = tar.next()
            if member is None:
                return FileDownloadResponse(path=path, content=None, error="file_not_found")
            if member.isdir():
                return FileDownloadResponse(path=path, content=None, error="is_directory")
            if not member.isreg():
                error = f"{path} is not a regular file"
                return FileDownloadResponse(path=path, content=None, error=error)
            if done.truncated:
                error = f"{path} is larger than {MAX_OUTPUT} bytes"
                return FileDownloadResponse(path=path, content=None, error=error)
            content = tar.extractfile(member).read()
    except tarfile.TarError as exc:
        return FileDownloadResponse(path=path, content=None, error=f"unreadable tar: {exc}")
    return FileDownloadResponse(path=path, content=content, error=None)


class DockerAgentBackend(BaseSandbox):
    """The deepagents backend over a session: `execute` runs in the session's container at `cwd`.

    `BaseSandbox` builds every file tool (read, write, edit, grep, glob, ls) on `execute` plus
    the two transfer methods here. Every call goes through the session's one-command lock and is
    shielded from a cancelled caller (deepagents wraps grep and glob in `asyncio.wait_for`), so a
    cancelled tool call leaves the container intact and the next call waits for the first.
    `upload_files` and `download_files` are the blocking forms; the `a`-forms run on the loop.

    `cwd` is the directory every command starts in (the repo), so a path-less grep or a relative
    path means the repo, not the image's default directory. A path given to a file tool is
    absolute and is not changed.
    """

    def __init__(self, session: DockerSession, cwd: str | None):
        self._session = session
        self._cwd = cwd

    @property
    def id(self) -> str:
        return f"docker-{self._session._container[:12]}"

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        result = await self._session.run(command, cwd=self._cwd, timeout=timeout)
        return ExecuteResponse(
            output=result.stdout + result.stderr,
            exit_code=result.exit_code,
            truncated=result.truncated,
        )

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return _from_thread(
            self._session._loop, lambda: self.aexecute(command, timeout=timeout), "execute"
        )

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        # One tar per file: a path that fails (relative, or through a regular file) fails only
        # its own entry. A daemon that is gone is not a per-file error: it stops the sweep.
        responses = []
        for path, content in files:
            try:
                await self._session.write_files({path: content})
            except ValueError:
                responses.append(FileUploadResponse(path=path, error="invalid_path"))
            except SandboxUnavailableError:
                raise
            except SandboxError as exc:
                responses.append(FileUploadResponse(path=path, error=_upload_error(exc)))
            else:
                responses.append(FileUploadResponse(path=path, error=None))
        return responses

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return _from_thread(self._session._loop, lambda: self.aupload_files(files), "upload_files")

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        responses = []
        for path in paths:
            if not posixpath.isabs(path):
                responses.append(
                    FileDownloadResponse(path=path, content=None, error="invalid_path")
                )
                continue
            responses.append(_download(path, await self._session.read_file(path)))
        return responses

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return _from_thread(
            self._session._loop, lambda: self.adownload_files(paths), "download_files"
        )
