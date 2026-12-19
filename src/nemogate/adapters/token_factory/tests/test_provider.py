"""The provider wiring, offline: a settings dict and a fake env key, no request is ever sent."""

from importlib import metadata

import pytest

from nemogate.adapters import token_factory
from nemogate.adapters.token_factory import API_KEY_ENV, create_chat_model
from nemogate.common.env import MissingEnvError
from nemogate.common.llm import ConfigError, SpendHandler
from nemogate.common.providers import ENTRY_POINT_GROUP, ProviderSettings, get_provider
from nemogate.common.tests.conftest import FAKE_KEY, write_config
from nemogate.schemas.config import load_config
from nemogate.schemas.enums import Role

BASE = "https://tf.example.invalid/v1"


def _settings(tmp_path, options: dict | None = None) -> ProviderSettings:
    config = load_config(write_config(tmp_path / "c.yaml"))
    opts = {"base_url": BASE} if options is None else options
    return ProviderSettings(config=config, model=config.models[Role.sut], options=opts)


def test_the_key_env_name_is_the_nebius_one():
    # Breaks if the env name changes: the runner, preflight and every .env file name this one.
    assert API_KEY_ENV == "NEBIUS_API_KEY"


def test_the_factory_wires_base_url_model_key_and_spend_handler(tmp_path, monkeypatch):
    # Breaks if the factory drops the configured base_url, the role's model id, the key from
    # the env, the one-request-per-reserve retry setting or the spend handler.
    monkeypatch.setenv(API_KEY_ENV, FAKE_KEY)
    model = create_chat_model(Role.sut, _settings(tmp_path))
    assert type(model).__name__ == "_TokenFactoryChat"
    assert model.openai_api_base == BASE
    assert model.model_name == "m-sut"
    assert model.openai_api_key.get_secret_value() == FAKE_KEY
    assert model.max_retries == 0
    assert [type(h) for h in model.callbacks] == [SpendHandler]
    assert model._thinking is False
    assert model._structured_method == "json_schema"


def test_sampling_values_reach_the_client_only_when_set(tmp_path, monkeypatch):
    # Breaks if a null temperature is sent as 0, or a set one (helper: 0) is dropped.
    monkeypatch.setenv(API_KEY_ENV, FAKE_KEY)
    config = load_config(write_config(tmp_path / "c.yaml"))
    for role, temperature in ((Role.sut, None), (Role.helper, 0.0)):
        settings = ProviderSettings(
            config=config, model=config.models[role], options={"base_url": BASE}
        )
        assert create_chat_model(role, settings).temperature == temperature


def test_a_missing_key_names_the_env_variable(tmp_path, monkeypatch):
    # Breaks if a live run without the key fails later, on the wire, instead of up front.
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    with pytest.raises(MissingEnvError, match="NEBIUS_API_KEY"):
        create_chat_model(Role.sut, _settings(tmp_path))


@pytest.mark.parametrize("options", [{}, {"base_url": None}, {"base_url": "  "}])
def test_a_missing_or_blank_base_url_is_a_config_error(tmp_path, monkeypatch, options):
    # Breaks if a blank URL reaches the client now that provider settings are free-form.
    monkeypatch.setenv(API_KEY_ENV, FAKE_KEY)
    with pytest.raises(ConfigError, match="base_url"):
        create_chat_model(Role.sut, _settings(tmp_path, options))


def test_the_entry_point_declares_the_factory_and_the_registry_resolves_it():
    # Breaks if pyproject.toml stops declaring the provider (an installed nemogate would then
    # know no `token_factory`) or declares a different callable.
    [entry] = metadata.entry_points(group=ENTRY_POINT_GROUP, name="token_factory")
    assert entry.value == "nemogate.adapters.token_factory:create_chat_model"
    assert entry.load() is create_chat_model is token_factory.create_chat_model
    assert get_provider("token_factory") is create_chat_model
