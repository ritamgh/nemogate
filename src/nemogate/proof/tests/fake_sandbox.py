"""An in-memory `Sandbox` for tests: no Docker, no Contree, no credit.

Images are frozen dicts of absolute path to bytes. A session copies its image's dict on open and
never touches the image; `acheckpoint` freezes a fresh copy under a new id, so a checkpoint never
changes. Commands run in a tiny shell interpreter that knows only what the tests need:

    cat P...   echo ARGS [> P | >> P]   rm P   pwd   true   exit N   sleep N

`$NAME` in an argument expands from `env`. `sleep N` takes no time: it raises
`CommandTimedOutError` when N exceeds the timeout. Anything else is "command not found" (127).
A command such as `frobnicate` fails loudly instead of passing on nothing. `a && b` is supported.

One more command is recognised: fsdiff's snapshot script (`python3 -c <fsdiff.SCRIPT> ROOT`). It
is answered in-process from the files, by the same rules as the script (a test in test_fsdiff.py
runs both on one tree and checks they agree), so runner tests get real before/after snapshots
without a python subprocess per image.

The agent backend executes the same mini shell, so `BaseSandbox` helpers that need python
(read, edit, grep) do not work on it; tests of those need a real backend.
"""

import asyncio
import hashlib
import json
import posixpath
import re
import shlex
from collections.abc import Mapping

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from nemogate.proof import fsdiff
from nemogate.proof.sandbox import (
    MAX_OUTPUT,
    CommandResult,
    CommandTimedOutError,
    ImageNotFoundError,
    Isolation,
    SandboxError,
    shielded,
)

Files = dict[str, bytes]


def _snapshot(files: Files, root: str) -> tuple[int, str, str]:
    """What `fsdiff.SCRIPT` prints for `root` over `files`; no symlinks exist in a fake image.

    A directory is any prefix of a file's path, so a root with no file under it is "not a
    directory", as for the script on a path that is missing.
    """
    prefix = posixpath.normpath(root).rstrip("/") + "/"
    out: dict[str, str] = {}
    exists = False
    for path, data in sorted(files.items()):
        if not path.startswith(prefix):
            continue
        exists = True
        parts = path[len(prefix) :].split("/")
        if any(part in fsdiff.SKIP_DIRS for part in parts[:-1]):
            continue
        if parts[-1].endswith(tuple(fsdiff.SKIP_SUFFIXES)):
            continue
        blank = len(data) <= fsdiff.BLANK_LIMIT and not data.strip()
        out["/".join(parts)] = (
            "sha256:" + hashlib.sha256(data).hexdigest() + (fsdiff.BLANK_MARK if blank else "")
        )
    if not exists:
        return 1, "", f"snapshot root is not a directory: {root}\n"
    return 0, json.dumps(out), ""


class _Shell:
    """Runs one command string against a mutable `Files` dict."""

    def __init__(self, files: Files, cwd: str | None, env: Mapping[str, str] | None, timeout):
        self.files = files
        self.cwd = cwd or "/"
        self.env = dict(env or {})
        self.timeout = timeout

    def path(self, raw: str) -> str:
        return posixpath.normpath(posixpath.join(self.cwd, raw))

    def expand(self, word: str) -> str:
        return re.sub(r"\$(\w+)", lambda m: self.env.get(m.group(1), ""), word)

    def run(self, command: str) -> tuple[int, str, str]:
        if command.startswith("python3 -c "):
            argv = shlex.split(command)
            if len(argv) == 4 and argv[2] == fsdiff.SCRIPT:
                return _snapshot(self.files, self.path(argv[3]))
        out, err, code = [], [], 0
        for part in command.split("&&"):
            code, o, e = self.one(part)
            out.append(o)
            err.append(e)
            if code != 0:
                break
        return code, "".join(out), "".join(err)

    def one(self, command: str) -> tuple[int, str, str]:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=">")
        lexer.whitespace_split = True
        words = [self.expand(w) for w in lexer]
        redirect = None
        for symbol in (">>", ">"):
            if symbol in words:
                at = words.index(symbol)
                redirect = (symbol, self.path(words[at + 1]))
                words = words[:at]
                break
        if not words:
            return 0, "", ""
        name, args = words[0], words[1:]
        code, out, err = 0, "", ""
        if name == "cat":
            for arg in args:
                data = self.files.get(self.path(arg))
                if data is None:
                    err += f"cat: {arg}: No such file or directory\n"
                    code = 1
                else:
                    out += data.decode("utf-8", errors="replace")
        elif name == "echo":
            out = " ".join(args) + "\n"
        elif name == "rm":
            for arg in args:
                if self.files.pop(self.path(arg), None) is None:
                    err += f"rm: cannot remove '{arg}': No such file or directory\n"
                    code = 1
        elif name == "pwd":
            out = self.cwd + "\n"
        elif name == "true":
            pass
        elif name == "exit":
            code = int(args[0]) if args else 0
        elif name == "sleep":
            if self.timeout is not None and float(args[0]) > self.timeout:
                raise CommandTimedOutError(f"{command!r} passed its {self.timeout}s timeout")
        else:
            return 127, "", f"sh: 1: {name}: not found\n"
        if redirect is not None:
            symbol, target = redirect
            old = self.files.get(target, b"") if symbol == ">>" else b""
            self.files[target] = old + out.encode()
            out = ""
        return code, out, err


class FakeSandbox:
    name = "fake"
    isolation = Isolation(
        forks_share_nothing_writable=True,
        captures="every file in the in-memory filesystem",
        processes_survive_commands=False,
        network_default=False,
        images_are_local=True,
        timeout_kills_session=False,
    )

    def __init__(
        self,
        refs: Mapping[str, Mapping[str, bytes]] | None = None,
        *,
        max_output: int = MAX_OUTPUT,
    ):
        """`refs` maps an OCI reference to the files of its image; an unlisted ref is empty."""
        self._refs = {ref: dict(files) for ref, files in (refs or {}).items()}
        self._by_ref: dict[str, str] = {}
        self._images: dict[str, Files] = {}
        self._max_output = max_output
        self.sessions: list[FakeSession] = []
        self.closed = False

    def _freeze(self, files: Mapping[str, bytes]) -> str:
        image = f"fake-image-{len(self._images) + 1}"
        self._images[image] = dict(files)
        return image

    def files_of(self, image: str) -> Files:
        """A copy of an image's files, for assertions."""
        return dict(self._image(image))

    def _image(self, image: str) -> Files:
        try:
            return self._images[image]
        except KeyError:
            raise ImageNotFoundError(f"fake sandbox has no image {image!r}") from None

    def _result(self, code: int, out: str, err: str) -> CommandResult:
        limit = self._max_output
        return CommandResult(code, out[:limit], err[:limit], len(out) > limit or len(err) > limit)

    async def image_from(self, ref: str) -> str:
        if ref not in self._by_ref:
            self._by_ref[ref] = self._freeze(self._refs.get(ref, {}))
        return self._by_ref[ref]

    async def has_image(self, image: str) -> bool:
        return image in self._images

    async def session(self, image: str, *, network: bool = False) -> "FakeSession":
        session = FakeSession(self, dict(self._image(image)), network, image)
        self.sessions.append(session)
        return session

    async def run_on(
        self,
        image: str,
        command: str,
        *,
        cwd=None,
        env=None,
        files: Mapping[str, bytes] | None = None,
        timeout: int | None = None,
    ) -> CommandResult:
        scratch = dict(self._image(image))
        scratch.update(files or {})
        return self._result(*_Shell(scratch, cwd, env, timeout).run(command))

    async def aclose(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, sandbox: FakeSandbox, files: Files, network: bool, image: str):
        self.sandbox = sandbox
        self.files = files
        self.network = network
        self.image = image  # the image it started from, for tests that ask where a run began
        self.closed = False
        self.commands: list[str] = []
        self.lock = asyncio.Lock()

    def _exec(self, command, cwd, env, timeout) -> CommandResult:
        if self.closed:
            raise SandboxError("the fake session is closed")
        self.commands.append(command)
        return self.sandbox._result(*_Shell(self.files, cwd, env, timeout).run(command))

    async def run(self, command, *, cwd=None, env=None, timeout=None) -> CommandResult:
        async def command_task():
            return self._exec(command, cwd, env, timeout)

        return await shielded(self.lock, command_task())

    async def write_files(self, files: Mapping[str, bytes]) -> None:
        if self.closed:
            raise SandboxError("the fake session is closed")
        for path in files:
            if not path.startswith("/"):
                raise ValueError(f"write_files needs an absolute path, got {path!r}")
        self.files.update(files)

    def checkpoint(self) -> str:
        if self.closed:
            raise SandboxError("the fake session is closed")
        return self.sandbox._freeze(self.files)

    async def acheckpoint(self) -> str:
        async def snapshot():
            return self.checkpoint()

        return await shielded(self.lock, snapshot())

    def agent_backend(self, *, cwd: str | None) -> "FakeAgentBackend":
        return FakeAgentBackend(self, cwd)

    async def aclose(self) -> None:
        self.closed = True


class FakeAgentBackend(BaseSandbox):
    def __init__(self, session: FakeSession, cwd: str | None):
        self._session = session
        self._cwd = cwd

    @property
    def id(self) -> str:
        return f"fake-{id(self._session):x}"

    def _reply(self, result: CommandResult) -> ExecuteResponse:
        return ExecuteResponse(
            output=result.stdout + result.stderr,
            exit_code=result.exit_code,
            truncated=result.truncated,
        )

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return self._reply(self._session._exec(command, self._cwd, None, timeout))

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return self._reply(await self._session.run(command, cwd=self._cwd, timeout=timeout))

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        replies = []
        for path, data in files:
            if path.startswith("/"):
                self._session.files[path] = data
                replies.append(FileUploadResponse(path=path, error=None))
            else:
                replies.append(FileUploadResponse(path=path, error="invalid_path"))
        return replies

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        replies = []
        for path in paths:
            data = self._session.files.get(path)
            if data is None:
                replies.append(
                    FileDownloadResponse(path=path, content=None, error="file_not_found")
                )
            else:
                replies.append(FileDownloadResponse(path=path, content=data, error=None))
        return replies
