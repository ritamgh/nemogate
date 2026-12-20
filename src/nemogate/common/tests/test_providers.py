"""The provider registry behind `get_model(role)` (FR-021): stub built in, others registered."""

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from nemogate.common import llm, providers
from nemogate.common.llm import ConfigError, get_model
from nemogate.common.providers import register_provider
from nemogate.schemas.config import load_config
from nemogate.schemas.enums import Role

from .conftest import write_config


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    # A test's registrations never leak into the next one.
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))


class _Fake:
    def __init__(self):
        self.calls = []

    def __call__(self, role, settings):
        self.calls.append((role, settings))
        return llm.StubChatModel(
            role=f"fake-{role.value}", responses=[AIMessage(content="from fake")]
        )


def test_live_get_model_resolves_the_configured_provider(live, tmp_path):
    # Breaks if get_model ignores `provider` (it would build the Token Factory client, which
    # needs a base_url the fake config does not name) or does not pass role and settings through.
    fake = _Fake()
    register_provider("fake", fake)
    path = write_config(
        tmp_path / "c.yaml", provider="fake", providers={"fake": {"endpoint": "e1", "n": 3}}
    )
    model = get_model("planner", config_path=path)
    assert model.invoke("hi").content == "from fake"
    [(role, settings)] = fake.calls
    assert role is Role.planner
    assert settings.options == {"endpoint": "e1", "n": 3}
    assert settings.model.id == "m-planner"
    assert settings.config.provider == "fake"


def test_unknown_provider_error_lists_the_registered_names(live, tmp_path):
    # Breaks if an unknown name falls through to a default provider or the error hides which
    # names are available.
    register_provider("fake", _Fake())
    path = write_config(tmp_path / "c.yaml", provider="nope")
    with pytest.raises(ConfigError, match="nope") as err:
        get_model("sut", config_path=path)
    message = str(err.value)
    assert "fake" in message
    assert "stub" in message


def test_not_live_never_consults_the_registry(tmp_path):
    # Breaks if the offline path starts needing a config or a provider (tests would then spend
    # or fail without NEMOGATE_LIVE).
    fake = _Fake()
    register_provider("fake", fake)
    assert get_model("sut").invoke("hi").content == "stub reply from sut"
    assert fake.calls == []


def test_builtin_stub_provider_is_selectable_when_live(live, tmp_path):
    # Breaks if `stub` is not a registered built-in (a config could not name it).
    path = write_config(tmp_path / "c.yaml", provider="stub")
    assert get_model("helper", config_path=path).invoke("hi").content == "stub reply from helper"


def test_entry_point_provider_is_loaded_by_name(live, tmp_path, monkeypatch):
    # Breaks if the `nemogate.providers` entry-point group is not read: an installed adapter
    # package could then never be selected by config.
    fake = _Fake()

    class _EntryPoint:
        name = "ep_provider"

        def load(self):
            return fake

    def fake_entry_points(*, group):
        assert group == "nemogate.providers"
        return [_EntryPoint()]

    monkeypatch.setattr(providers.metadata, "entry_points", fake_entry_points)
    path = write_config(tmp_path / "c.yaml", provider="ep_provider")
    assert get_model("sut", config_path=path).invoke("hi").content == "from fake"
    assert len(fake.calls) == 1


def test_unknown_provider_error_also_lists_entry_point_names(live, tmp_path, monkeypatch):
    # Breaks if an installed-but-not-yet-loaded adapter is missing from the error text.
    class _EntryPoint:
        name = "ep_other"

        def load(self):
            raise AssertionError("must not be loaded just to list names")

    monkeypatch.setattr(providers.metadata, "entry_points", lambda *, group: [_EntryPoint()])
    path = write_config(tmp_path / "c.yaml", provider="nope")
    with pytest.raises(ConfigError, match="ep_other"):
        get_model("sut", config_path=path)


def test_committed_config_keeps_its_values_under_the_generic_shape():
    # Breaks if the migration of config.yaml changes the Token Factory URL or the provider.
    config = load_config(Path(__file__).resolve().parents[4] / "config.yaml")
    assert config.provider == "token_factory"
    assert config.providers["token_factory"] == {
        "base_url": "https://api.tokenfactory.nebius.com/v1"
    }


class _MissingDependencyEntryPoint:
    """An installed adapter whose optional package is absent: `load()` raises ImportError."""

    name = "needs_extra"

    def __init__(self, dist=None):
        self.dist = dist

    def load(self):
        raise ModuleNotFoundError("No module named 'missing_pkg'", name="missing_pkg")


class _Dist:
    metadata = {"Name": "somedist"}
    requires = [
        "other-pkg>=1; extra == 'other'",
        "missing-pkg>=2; extra == 'feature'",
        "plain-dependency>=1",
    ]


def test_missing_optional_dependency_names_the_provider_and_the_extra(monkeypatch):
    # Breaks if the entry point's ImportError escapes bare: the user would see only
    # "No module named 'missing_pkg'" with no provider name and no install hint.
    ep = _MissingDependencyEntryPoint(_Dist())
    monkeypatch.setattr(providers.metadata, "entry_points", lambda *, group: [ep])
    with pytest.raises(providers.ProviderUnavailableError) as caught:
        providers.get_provider("needs_extra")
    text = str(caught.value)
    assert "provider 'needs_extra' needs an optional package that is not installed" in text
    assert "No module named 'missing_pkg'" in text
    assert "pip install 'somedist[feature]'" in text


def test_missing_optional_dependency_without_metadata_gives_generic_words(monkeypatch):
    # Breaks if the hint invents an extra name when the entry point carries no metadata.
    ep = _MissingDependencyEntryPoint(None)
    monkeypatch.setattr(providers.metadata, "entry_points", lambda *, group: [ep])
    with pytest.raises(providers.ProviderUnavailableError) as caught:
        providers.get_provider("needs_extra")
    text = str(caught.value)
    assert "No module named 'missing_pkg'" in text
    assert "install the extra that provides this provider" in text


def test_live_get_model_turns_a_missing_dependency_into_a_config_error(live, tmp_path, monkeypatch):
    # Breaks if get_model lets the bare ImportError (or a non-ConfigError) out on a live run.
    ep = _MissingDependencyEntryPoint(_Dist())
    monkeypatch.setattr(providers.metadata, "entry_points", lambda *, group: [ep])
    path = write_config(tmp_path / "c.yaml", provider="needs_extra")
    with pytest.raises(ConfigError, match="provider 'needs_extra' needs an optional package"):
        get_model("sut", config_path=path)


def test_a_real_import_blocker_is_reported_the_same_way(monkeypatch):
    # Breaks if only a hand-made ModuleNotFoundError is handled: a genuine failing import inside
    # `load()` (a blocked top-level module) must give the same error.
    import importlib
    import sys

    class _Blocker:
        def find_spec(self, name, path=None, target=None):
            if name == "blocked_vendor_pkg":
                raise ModuleNotFoundError("No module named 'blocked_vendor_pkg'", name=name)

    class _Ep:
        name = "blocked"
        dist = None

        def load(self):
            return importlib.import_module("blocked_vendor_pkg")

    sys.meta_path.insert(0, _Blocker())
    try:
        monkeypatch.setattr(providers.metadata, "entry_points", lambda *, group: [_Ep()])
        with pytest.raises(providers.ProviderUnavailableError, match="blocked_vendor_pkg"):
            providers.get_provider("blocked")
    finally:
        sys.meta_path.pop(0)
