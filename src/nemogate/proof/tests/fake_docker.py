"""A recorded-argv stand-in for the `docker` CLI: no daemon, no process, no credit.

`FakeDocker` replaces `nemogate.proof.docker._spawn` (the one place that starts a process). Every
call is recorded as the argv after the binary, and answered like the real CLI where the Docker
tests observed it (docs/FACTS.md section 15): `image inspect` of an unknown id exits 1 with "No such
image", `commit --pause=false` prints a deprecation notice before the id, `start -a` carries the
container's exit code. A test overrides one answer with `when(...)` and reads `calls` afterwards.
"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field

IMAGE = "sha256:" + "a" * 64  # what `python:3.12-slim` resolves to in the fake
DEPRECATION = "Flag --pause has been deprecated, and enabled by default. Use --no-pause to disable"


@dataclass
class Reply:
    code: int = 0
    out: str | bytes = ""
    err: str | bytes = ""
    delay: float = 0.0  # seconds the process takes before it exits
    hang: bool = False  # never exits on its own: only `kill` ends it


def _bytes(value: str | bytes) -> bytes:
    return value if isinstance(value, bytes) else value.encode()


class _Stdin:
    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class FakeProc:
    def __init__(self, reply: Reply, stdin: bool):
        self._reply = reply
        self.returncode: int | None = None
        self.killed = False
        self._ended = asyncio.Event()
        self.stdin = _Stdin() if stdin else None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(_bytes(reply.out))
        self.stderr.feed_data(_bytes(reply.err))
        if not reply.hang:
            self.stdout.feed_eof()
            self.stderr.feed_eof()

    async def wait(self) -> int:
        if self._reply.hang:
            await self._ended.wait()
        elif self._reply.delay:
            await asyncio.sleep(self._reply.delay)
        if self.returncode is None:
            self.returncode = self._reply.code
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._ended.set()


Match = tuple[str, ...] | Callable[[list[str]], bool]


@dataclass
class FakeDocker:
    layers: int = 4  # layers of the image `python:3.12-slim`
    volumes: dict | None = None  # its Config.Volumes
    calls: list[list[str]] = field(default_factory=list)
    procs: list[FakeProc] = field(default_factory=list)
    images: dict[str, int] = field(default_factory=dict)  # id -> layer count
    _overrides: list[tuple[Match, Reply | Callable[[list[str]], Reply]]] = field(
        default_factory=list
    )
    _count: int = 0

    def __post_init__(self) -> None:
        self.images[IMAGE] = self.layers

    def when(self, match: Match, reply: Reply | Callable[[list[str]], Reply]) -> None:
        """Answer calls whose argv starts with `match` (or for which `match(argv)` is true)."""
        self._overrides.append((match, reply))

    def verbs(self) -> list[str]:
        """The first word of each call, in order: `["version", "image", "run", "exec", ...]`."""
        return [call[0] for call in self.calls]

    def named(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if tuple(call[: len(prefix)]) == prefix]

    def stdin_of(self, *prefix: str) -> bytes:
        """What was written to the stdin of the one call that starts with `prefix`."""
        found = [
            proc.stdin.data
            for call, proc in zip(self.calls, self.procs, strict=True)
            if tuple(call[: len(prefix)]) == prefix and proc.stdin is not None
        ]
        assert len(found) == 1, f"{len(found)} calls start with {prefix}"
        return found[0]

    def _next(self, prefix: str) -> str:
        self._count += 1
        return f"{prefix}{self._count:04d}".ljust(64, "0")

    def _default(self, args: list[str]) -> Reply:
        verb = args[0]
        if verb == "version":
            return Reply(out="29.9.2\n")
        if args[:2] == ["image", "inspect"]:
            ref = args[-1]
            ref = IMAGE if ref == "python:3.12-slim" else ref
            if ref not in self.images:
                return Reply(1, "[]\n", f"Error response from daemon: No such image: {ref}\n")
            config = {"Volumes": self.volumes} if self.volumes else {"Image": ref}
            root = {"Layers": [f"sha256:{i:064d}" for i in range(self.images[ref])]}
            return Reply(out=json.dumps([{"Id": ref, "Config": config, "RootFS": root}]))
        if verb in ("run", "create"):
            image = (
                args[-2] if verb == "run" else args[-3]
            )  # `... IMAGE infinity` / `IMAGE -c SCRIPT`
            if image not in self.images:
                return Reply(125, "", f"docker: Error response from daemon: No such image: {image}")
            return Reply(out=self._next("c") + "\n")
        if verb == "commit":
            image = "sha256:" + self._next("b")[:64]
            self.images[image] = self.layers + 1
            return Reply(out=DEPRECATION + "\n" + image + "\n")
        if verb == "rm":
            return Reply(out=args[-1] + "\n")
        return Reply()

    async def __call__(self, binary: str, *args: str, stdin=None, stdout=None, stderr=None):
        argv = list(args)
        self.calls.append(argv)
        reply = None
        for match, answer in self._overrides:
            hit = match(argv) if callable(match) else tuple(argv[: len(match)]) == match
            if hit:
                reply = answer(argv) if callable(answer) else answer
                break
        piped = stdin == asyncio.subprocess.PIPE
        proc = FakeProc(reply or self._default(argv), stdin=piped)
        self.procs.append(proc)
        return proc
