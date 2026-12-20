"""The runner's default Contree pieces: the client it builds and the agents' backend."""

import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

from nemogate.common import env
from nemogate.proof import runner
from nemogate.proof.runner import Runner

INSTALL = r"pip install nemogate\[contree\]"


def _module(name: str, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _fake_contree(monkeypatch, seen: list):
    class Contree:
        def __init__(self):
            import os

            seen.append((os.environ.get("NEBIUS_API_KEY"), os.environ.get("NEBIUS_PROJECT_ID")))

    monkeypatch.setitem(sys.modules, "contree_sdk", _module("contree_sdk", Contree=Contree))


def test_default_client_loads_the_env_file_before_constructing_contree(monkeypatch):
    def fake_load_dotenv(path=None):  # stands for a `.env` that holds both variables
        monkeypatch.setenv("NEBIUS_API_KEY", "k-from-file")
        monkeypatch.setenv("NEBIUS_PROJECT_ID", "p-from-file")

    monkeypatch.delenv("NEBIUS_PROJECT_ID", raising=False)
    monkeypatch.setattr(env, "load_dotenv", fake_load_dotenv)
    seen: list = []
    _fake_contree(monkeypatch, seen)
    runner._default_client()
    assert seen == [("k-from-file", "p-from-file")]


def test_default_client_refuses_missing_credentials_without_constructing_contree(monkeypatch):
    monkeypatch.setattr(env, "load_dotenv", lambda path=None: None)  # never read a real `.env`
    monkeypatch.delenv("NEBIUS_PROJECT_ID", raising=False)
    seen: list = []
    _fake_contree(monkeypatch, seen)
    with pytest.raises(env.MissingEnvError, match="NEBIUS_API_KEY.*NEBIUS_PROJECT_ID"):
        runner._default_client()
    assert seen == []


def test_the_default_client_asks_for_the_contree_extra_when_the_sdk_is_missing(monkeypatch):
    # Breaks if the runner reaches for contree_sdk without the install hint, or names `proof`:
    # a live run on a core install would end in a bare "No module named 'contree_sdk'".
    monkeypatch.setitem(sys.modules, "contree_sdk", None)
    with pytest.raises(ImportError, match=INSTALL):
        runner._default_client()


class RecordingSession:
    """A session that records where each command ran; stands in for a ContreeSession."""

    uuid = "00000000-0000-0000-0000-00000000000b"

    def __init__(self):
        self.cwds: list[str | None] = []

    async def run(self, *, shell, timeout, disposable, truncate_output_at, cwd=None):
        self.cwds.append(cwd)
        result = SimpleNamespace(stdout="", stderr="", exit_code=0, truncated=False)
        return SimpleNamespace(result=result)


def test_default_backend_runs_agent_commands_from_the_apps_repo_root(monkeypatch):
    """Catches the agents' sandbox starting in the image default directory, not the repo."""
    monkeypatch.setattr("contree_sdk.langchain.sandbox.ContreeSession", RecordingSession)
    bare = object.__new__(Runner)  # only `app.repo_root` matters to the default backend
    bare.app = SimpleNamespace(repo_root="/srv/checkout")
    session = RecordingSession()

    backend = bare._default_backend(session)
    asyncio.run(backend.aexecute("grep -rHnF needle ."))

    assert session.cwds == ["/srv/checkout"]
