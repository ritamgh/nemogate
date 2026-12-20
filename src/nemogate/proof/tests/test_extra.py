"""A missing `proof` extra fails with the install command, at the point the extra is needed."""

import asyncio
import sys

import pytest

from nemogate.proof import import_extra, runner

INSTALL = r"pip install nemogate\[proof\]"


def test_import_extra_names_the_install_command_for_a_missing_module(monkeypatch):
    # Breaks if import_extra lets the bare ModuleNotFoundError through: a core install would show
    # "No module named ..." and not say which extra to install. The default extra is `proof`.
    monkeypatch.setitem(sys.modules, "some_extra_module", None)
    with pytest.raises(ImportError, match=INSTALL) as info:
        import_extra("some_extra_module")
    assert "some_extra_module is not installed" in str(info.value)


def test_import_extra_names_the_extra_it_is_given(monkeypatch):
    # Breaks if the hint is fixed to `proof`: a sandbox adapter's modules would send users to an
    # extra that does not install what they are missing.
    monkeypatch.setitem(sys.modules, "some_adapter_module", None)
    with pytest.raises(ImportError, match=r"pip install nemogate\[some-adapter\]"):
        import_extra("some_adapter_module", "some-adapter")


def test_import_extra_returns_an_installed_module():
    # Breaks if import_extra wraps or alters a module that is there.
    assert import_extra("json") is sys.modules["json"]


def test_a_run_asks_for_the_extra_when_the_sqlite_checkpointer_is_missing(monkeypatch):
    # Breaks if Runner._invoke imports the sqlite checkpointer without the install hint. The
    # import is the first thing the method does, so nothing else needs to be built.
    monkeypatch.setitem(sys.modules, "langgraph.checkpoint.sqlite.aio", None)
    bare_runner = runner.Runner.__new__(runner.Runner)
    with pytest.raises(ImportError, match=INSTALL):
        asyncio.run(bare_runner._invoke(None, None, None, None, "thread", None, None))
