"""The sandbox seam: what the proof engine needs from a place to run commands, and a registry.

A `Sandbox` turns an OCI reference into an image, opens `Session`s on an image, and runs one
disposable command on an image. A `Session` is one writable filesystem: it runs commands, takes
files, hands out an immutable image id of its state (`checkpoint`) and gives the agent its
deepagents backend. Backends (the built-in Docker one, installed adapters, the test fake)
register a factory under a name; the config's `sandbox` picks the name. The proof code names no
vendor.

Semantics every backend keeps (the contract suite in `proof/tests/sandbox_contract.py` checks them):
a checkpoint id never changes content; two sessions from one image share nothing writable; a
non-zero exit code is a result, not an error; `run_on` never changes its image.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from importlib import metadata
from typing import Any, Protocol, TypeVar

from deepagents.backends.protocol import SandboxBackendProtocol

from nemogate.common.providers import install_hint

MAX_OUTPUT = 10 * 1024 * 1024  # bytes of command output kept, as in the first backend
DEFAULT_TIMEOUT_S = 1000  # seconds; the first backend's operation timeout (FACTS 3)
ENTRY_POINT_GROUP = "nemogate.sandboxes"


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool


class SandboxError(RuntimeError):
    """A sandbox operation failed; the run that hit it errors."""


class SandboxUnavailableError(SandboxError):
    """No CLI, daemon down, missing credentials or extra: the whole sweep stops."""


class ImageNotFoundError(SandboxError):
    """An image id this backend no longer has (removed, or made on another machine)."""


class CommandTimedOutError(SandboxError):
    """A command passed its timeout. A backend with `timeout_kills_session` leaves the session
    unusable afterwards."""


class UnknownSandboxError(LookupError):
    """The configured sandbox name is neither registered nor an installed entry point."""


@dataclass(frozen=True)
class Isolation:
    """What a backend promises about its images and sessions; the runner checks the first field."""

    forks_share_nothing_writable: bool  # must be True: a session never changes an image or another
    captures: str  # what a checkpoint holds, e.g. "root filesystem except volumes"
    processes_survive_commands: bool  # False for both real backends: no state outside the files
    network_default: bool  # True when the backend cannot turn it off (FACTS 3), Docker False
    images_are_local: bool  # True: image ids are valid only on this daemon or machine
    timeout_kills_session: bool  # True when a timeout ends the session (FACTS 3), Docker False


class Session(Protocol):
    """One writable filesystem started from an image. Commands run one at a time."""

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
    ) -> CommandResult: ...

    async def write_files(self, files: Mapping[str, bytes]) -> None:
        """Write files at absolute paths (mode 0644, uid 0), creating parent directories."""
        ...

    async def acheckpoint(self) -> str:
        """The immutable image id of the filesystem now; waits for a running command."""
        ...

    def checkpoint(self) -> str:
        """Sync twin of `acheckpoint`, for graphs run with `invoke` (in a worker thread)."""
        ...

    def agent_backend(self, *, cwd: str | None) -> SandboxBackendProtocol:
        """The deepagents backend for this session; it shares the session's one-command lock."""
        ...

    async def aclose(self) -> None:
        """Idempotent. The images this session made stay: forks need them."""
        ...


class Sandbox(Protocol):
    name: str
    isolation: Isolation

    async def image_from(self, ref: str) -> str:
        """An OCI reference to an image id (pulled or imported if not already here)."""
        ...

    async def has_image(self, image: str) -> bool: ...

    async def session(self, image: str, *, network: bool = False) -> Session:
        """A new session on `image`. Raises `ImageNotFoundError` for an unknown id."""
        ...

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
        """Run one disposable command on `image`: it is unchanged, `files` are visible to the
        command, output is capped at `MAX_OUTPUT`."""
        ...

    async def aclose(self) -> None: ...


SandboxFactory = Callable[[Mapping[str, Any]], Sandbox]  # options = config `sandboxes.<name>`

_REGISTRY: dict[str, SandboxFactory] = {}


def register_sandbox(name: str, factory: SandboxFactory) -> None:
    """Register `factory` under `name`, replacing any earlier registration of that name."""
    if not name.strip():
        raise ValueError("a sandbox name must not be blank")
    _REGISTRY[name] = factory


def _entry_points() -> dict[str, metadata.EntryPoint]:
    return {ep.name: ep for ep in metadata.entry_points(group=ENTRY_POINT_GROUP)}


def registered_sandboxes() -> list[str]:
    """Every name `get_sandbox` can resolve: registered ones and installed entry points."""
    return sorted({*_REGISTRY, *_entry_points()})


def get_sandbox(name: str) -> SandboxFactory:
    """The factory for `name`: a registered one, else the installed entry point of that name."""
    if name in _REGISTRY:
        return _REGISTRY[name]
    entry_point = _entry_points().get(name)
    if entry_point is not None:
        try:
            factory = entry_point.load()
        except ImportError as exc:
            raise SandboxUnavailableError(
                f"sandbox {name!r} needs an optional package that is not installed ({exc}); "
                f"{install_hint(entry_point, exc)}"
            ) from exc
        _REGISTRY[name] = factory
        return factory
    raise UnknownSandboxError(
        f"unknown sandbox {name!r}; registered sandboxes: {', '.join(registered_sandboxes())}"
    )


_T = TypeVar("_T")


def _retrieve(task: asyncio.Future) -> None:
    # Reading the outcome stops asyncio logging "exception was never retrieved" for a
    # command whose caller has already gone.
    if not task.cancelled():
        task.exception()


async def shielded(lock: asyncio.Lock, coro: Awaitable[_T]) -> _T:
    """Await `coro` holding `lock`, as its own task, so a cancelled caller cannot cut it short.

    deepagents wraps some tools (grep, glob) in `asyncio.wait_for`. When it fires, the
    cancellation would land inside the backend's command and leave the session non-terminal;
    the next command then fails (FACTS 9, the first backend). Here the command finishes and
    keeps holding the lock, so the next command waits for it. The caller still sees the
    cancellation.
    """

    async def locked() -> _T:
        async with lock:
            return await coro

    task = asyncio.ensure_future(locked())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.add_done_callback(_retrieve)
        raise


def _docker(options: Mapping[str, Any]) -> Sandbox:
    # Imported here: `proof/docker.py` imports this module.
    from nemogate.proof.docker import DockerSandbox

    return DockerSandbox(options)


register_sandbox("docker", _docker)
