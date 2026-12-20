"""A fake Contree SDK client, in memory: images are files dicts, every non-disposable run makes
a new image. It has only the calls the driver makes (`images.oci`, `images.use`, `.session()`,
`.run(...)`, `.apply_files(...)`, `.uuid`, `.result`), shaped as in contree_sdk 0.3.6.

Commands run in the mini shell of `proof/tests/fake_sandbox.py`. `sleep N` past the timeout
raises the SDK's `OperationTimedOutError`. `hold` (an Event) makes every run wait for it, so a
test can keep one command in flight.
"""

import asyncio
from collections.abc import Mapping
from types import SimpleNamespace
from uuid import UUID, uuid4

from contree_sdk.sdk.exceptions import NotFoundError, OperationTimedOutError

from nemogate.proof.sandbox import CommandTimedOutError
from nemogate.proof.tests.fake_sandbox import _Shell

Files = dict[str, bytes]
AUTO = object()  # "let the command decide" for a forced stdout or stderr


class FakeResult:
    """What `ContreeResult` gives: exit_code, stdout and stderr (str or None), truncated."""

    def __init__(self, exit_code: int, stdout, stderr, truncated: bool = False):
        self.exit_code, self.stdout, self.stderr, self.truncated = (
            exit_code,
            stdout,
            stderr,
            truncated,
        )


class FakeImage:
    def __init__(self, client: "FakeClient", uuid: UUID):
        self.client, self.uuid = client, uuid

    def session(self) -> "FakeSession":
        return FakeSession(self.client, self.uuid)

    async def run(self, **kwargs) -> SimpleNamespace:
        """A disposable run: the image is unchanged."""
        files = self.client.files_of(self.uuid)
        files.update(kwargs.get("files") or {})
        result = await self.client.execute(files, kwargs)
        return SimpleNamespace(result=result)


class FakeSession(FakeImage):
    """`ContreeSession`: runs and file writes move `uuid` to a new image."""

    result: FakeResult

    async def run(self, **kwargs) -> "FakeSession":
        files = self.client.files_of(self.uuid)
        result = await self.client.execute(files, kwargs)
        self.uuid = self.client.add(files)
        self.result = result
        return self

    async def apply_files(self, files: Mapping[str, bytes]) -> "FakeSession":
        self.client.calls.append(("apply_files", {"files": dict(files)}))
        merged = self.client.files_of(self.uuid)
        merged.update(files)
        self.uuid = self.client.add(merged)
        return self


class FakeClient:
    def __init__(
        self,
        refs: Mapping[str, Mapping[str, bytes]] | None = None,
        *,
        stdout=AUTO,
        stderr=AUTO,
    ):
        self.refs = {ref: dict(files) for ref, files in (refs or {}).items()}
        self.store: dict[UUID, Files] = {}
        self.calls: list[tuple[str, dict]] = []  # (what, keyword arguments) of each call
        self.hold: asyncio.Event | None = None
        self.entered = asyncio.Event()  # set when a run starts
        self.stdout, self.stderr = stdout, stderr  # force the raw parts of every result
        self.fail_use: Exception | None = None  # raised by `images.use`
        self.images = SimpleNamespace(use=self._use, oci=self._oci)

    def add(self, files: Mapping[str, bytes]) -> UUID:
        uuid = uuid4()
        self.store[uuid] = dict(files)
        return uuid

    def files_of(self, uuid: UUID) -> Files:
        if uuid not in self.store:
            raise NotFoundError()
        return dict(self.store[uuid])

    async def _oci(self, ref: str) -> FakeImage:
        self.calls.append(("oci", {"ref": ref}))
        return FakeImage(self, self.add(self.refs.get(ref, {})))

    async def _use(self, uuid: UUID, strict: bool = False) -> FakeImage:
        self.calls.append(("use", {"uuid": uuid, "strict": strict}))
        if self.fail_use is not None:
            raise self.fail_use
        if strict and uuid not in self.store:
            raise NotFoundError()
        return FakeImage(self, uuid)

    async def execute(self, files: Files, kwargs: dict) -> FakeResult:
        self.calls.append(("run", dict(kwargs)))
        self.entered.set()
        if self.hold is not None:
            await self.hold.wait()
        shell = _Shell(files, kwargs.get("cwd"), kwargs.get("env"), kwargs.get("timeout"))
        try:
            code, out, err = shell.run(kwargs["shell"])
        except CommandTimedOutError:
            raise OperationTimedOutError(operation_uuid=uuid4()) from None
        return FakeResult(
            code,
            out if self.stdout is AUTO else self.stdout,
            err if self.stderr is AUTO else self.stderr,
        )
