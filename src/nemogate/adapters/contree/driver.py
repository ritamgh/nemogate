"""The Contree driver: the sandbox seam (`nemogate.proof.sandbox`) over the Contree SDK.

An image id is the Contree image UUID as text. A session wraps one `ContreeSession`: each
non-disposable command or file write moves it to a new image, so a checkpoint is its current
`uuid`. Contree has no network switch (every command has network), and a command that hits its
timeout kills the session (FACTS 3), so `Isolation` says so and `network=` is ignored.
"""

import asyncio
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from deepagents.backends.protocol import SandboxBackendProtocol

from nemogate.adapters.contree.agent_backend import ShieldedContreeSandbox
from nemogate.proof import import_extra
from nemogate.proof.sandbox import (
    MAX_OUTPUT,
    CommandResult,
    CommandTimedOutError,
    ImageNotFoundError,
    Isolation,
    SandboxError,
    shielded,
)

_exceptions = import_extra("contree_sdk.sdk.exceptions", "contree")
NotFoundError = _exceptions.NotFoundError
OperationTimedOutError = _exceptions.OperationTimedOutError


def _uuid(image: str) -> UUID:
    try:
        return UUID(image)
    except ValueError:
        raise ImageNotFoundError(f"{image!r} is not a Contree image id") from None


def _text(part: Any) -> str:
    return "" if part is None else str(part)


def _result(result: Any) -> CommandResult:
    # The SDK has already decoded stdout and stderr as strict UTF-8 (`ContreeResult._parse_io`).
    return CommandResult(
        exit_code=result.exit_code,
        stdout=_text(result.stdout),
        stderr=_text(result.stderr),
        truncated=bool(result.truncated),
    )


class ContreeDriver:
    name = "contree"
    reads_unnamed_recordings = True  # every run before sandboxes were named ran on this one
    isolation = Isolation(
        forks_share_nothing_writable=True,
        captures="the whole image filesystem",
        processes_survive_commands=False,
        network_default=True,
        images_are_local=False,
        timeout_kills_session=True,
    )

    def __init__(self, client: Any):
        self._client = client

    async def image_from(self, ref: str) -> str:
        return str((await self._client.images.oci(ref)).uuid)

    async def has_image(self, image: str) -> bool:
        try:
            uuid = _uuid(image)
        except ImageNotFoundError:
            return False
        try:
            await self._client.images.use(uuid, strict=True)
        except NotFoundError:
            return False
        return True

    async def session(self, image: str, *, network: bool = False) -> "ContreeDriverSession":
        # Contree cannot turn the network off, so `network` changes nothing (see Isolation).
        uuid = _uuid(image)
        try:
            found = await self._client.images.use(uuid, strict=True)
        except NotFoundError:
            raise ImageNotFoundError(f"Contree has no image {image}") from None
        return ContreeDriverSession(found.session())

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
        uuid = _uuid(image)
        try:
            found = await self._client.images.use(uuid)
            done = await found.run(
                shell=command,
                cwd=cwd,
                env=dict(env) if env else None,
                files=dict(files) if files else None,
                timeout=timeout,
                disposable=True,
                truncate_output_at=MAX_OUTPUT,
            )
        except NotFoundError:
            raise ImageNotFoundError(f"Contree has no image {image}") from None
        except OperationTimedOutError as exc:
            raise CommandTimedOutError(f"{command!r} passed its {timeout}s timeout") from exc
        return _result(done.result)

    async def aclose(self) -> None:
        """Nothing to release: the client holds no process, and images stay on the platform."""


class ContreeDriverSession:
    def __init__(self, session: Any):
        self._session = session
        self._lock = asyncio.Lock()
        self._closed = False

    def _open(self) -> None:
        if self._closed:
            raise SandboxError("the Contree session is closed")

    async def run(
        self,
        command: str,
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
    ) -> CommandResult:
        self._open()

        async def command_task() -> CommandResult:
            try:
                done = await self._session.run(
                    shell=command,
                    cwd=cwd,
                    env=dict(env) if env else None,
                    timeout=timeout,
                    disposable=False,
                    truncate_output_at=MAX_OUTPUT,
                )
            except OperationTimedOutError as exc:
                raise CommandTimedOutError(f"{command!r} passed its {timeout}s timeout") from exc
            return _result(done.result)

        return await shielded(self._lock, command_task())

    async def write_files(self, files: Mapping[str, bytes]) -> None:
        self._open()
        for path in files:
            if not path.startswith("/"):
                raise ValueError(f"write_files needs an absolute path, got {path!r}")
        if not files:
            return

        async def write_task() -> None:
            await self._session.apply_files(dict(files))

        await shielded(self._lock, write_task())

    def checkpoint(self) -> str:
        """The session's current image. Sync, for graphs run with `invoke` in a worker thread, so
        it cannot wait for a running command; the recorder calls it between commands."""
        self._open()
        return str(self._session.uuid)

    async def acheckpoint(self) -> str:
        self._open()

        async def read_task() -> str:
            return str(self._session.uuid)

        return await shielded(self._lock, read_task())

    def agent_backend(self, *, cwd: str | None) -> SandboxBackendProtocol:
        return ShieldedContreeSandbox(self._session, cwd=cwd, lock=self._lock)

    async def aclose(self) -> None:
        self._closed = True
