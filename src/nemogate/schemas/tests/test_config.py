from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from nemogate.schemas.config import AppConfig, load_config
from nemogate.schemas.enums import Role

REPO_ROOT = Path(__file__).resolve().parents[4]


def _committed_config_data():
    return yaml.safe_load((REPO_ROOT / "config.yaml").read_text(encoding="utf-8"))


def test_committed_config_yaml_loads():
    # Breaks if config.yaml and AppConfig drift apart (a typo'd key, a wrong type).
    config = load_config(REPO_ROOT / "config.yaml")
    assert set(config.models) == {Role.helper, Role.sut, Role.planner}
    assert config.budget.total_usd == 60
    assert config.budget.stop_at_fraction == 0.8
    assert config.models[Role.helper].temperature == 0
    assert config.models[Role.planner].temperature == 0
    # The model card's sampling for Super (2026-10-11); helper and planner leave top_p unset.
    assert config.models[Role.sut].temperature == 1.0
    assert config.models[Role.sut].top_p == 0.95
    assert config.models[Role.helper].top_p is None
    assert config.models[Role.planner].top_p is None
    # Exact IDs from GET /v1/models (docs/FACTS.md §2); the casing differs per model on purpose.
    assert config.models[Role.helper].id == "nvidia/Nemotron-3_5-Lightning"
    assert config.models[Role.sut].id == "nvidia/nemotron-3-super-120b-a12b"
    assert config.models[Role.planner].id == "nvidia/Nemotron-3-Ultra-550b-a55b"
    assert config.models[Role.planner].output_usd_per_mtok == 3.0
    assert config.provider == "token_factory"
    assert config.providers["token_factory"] == {
        "base_url": "https://api.tokenfactory.nebius.com/v1"
    }
    # The C0 safe config (docs/FACTS.md §6): Super fails json_object; thinking off for every role.
    assert config.safe_config.response_format == "json_schema"
    assert config.safe_config.thinking is False
    assert config.safe_config.hash == "8c5a0a1ec16e"


def test_config_with_unknown_top_level_key_is_rejected():
    # Breaks if extra="forbid" is lost, which would hide a misspelled section name.
    with pytest.raises(ValidationError):
        AppConfig.model_validate({**_committed_config_data(), "budgt": {"total_usd": 1}})


def test_config_missing_a_model_role_is_rejected():
    data = _committed_config_data()
    del data["models"]["planner"]
    with pytest.raises(ValidationError, match="planner"):
        AppConfig.model_validate(data)


def test_stop_at_fraction_above_one_is_rejected():
    data = _committed_config_data()
    data["budget"]["stop_at_fraction"] = 1.5
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_non_positive_total_budget_is_rejected():
    data = _committed_config_data()
    data["budget"]["total_usd"] = 0
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_unknown_response_format_is_rejected():
    data = _committed_config_data()
    data["safe_config"]["response_format"] = "free_text"
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


@pytest.mark.parametrize("field", ["input_usd_per_mtok", "output_usd_per_mtok", "temperature"])
@pytest.mark.parametrize("bad", [-0.5, float("inf"), float("nan")])
def test_negative_or_non_finite_price_and_temperature_are_rejected(field, bad):
    # Breaks if a negative or non-finite price slips in: the spend guard would then
    # compute a negative or infinite cost and under- or over-count the credit.
    data = _committed_config_data()
    data["models"]["helper"][field] = bad
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


@pytest.mark.parametrize("bad", [0, -1])
def test_non_positive_context_window_is_rejected(bad):
    data = _committed_config_data()
    data["models"]["helper"]["context_window"] = bad
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


@pytest.mark.parametrize("bad", [float("inf"), float("nan")])
def test_non_finite_total_budget_is_rejected(bad):
    # Breaks if an infinite budget disables the 80% stop.
    data = _committed_config_data()
    data["budget"]["total_usd"] = bad
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_zero_price_and_zero_temperature_are_accepted():
    # Guards against over-tightening: free models and greedy decoding are legitimate.
    data = _committed_config_data()
    data["models"]["helper"].update(
        input_usd_per_mtok=0, output_usd_per_mtok=0.0, temperature=0, context_window=1
    )
    helper = AppConfig.model_validate(data).models[Role.helper]
    assert (helper.input_usd_per_mtok, helper.temperature, helper.context_window) == (0, 0, 1)


@pytest.mark.parametrize("bad", [2.01, 10, float("inf")])
def test_temperature_above_two_is_rejected(bad):
    # Breaks if temperature loses its upper bound: the API rejects > 2 only after a paid call.
    data = _committed_config_data()
    data["models"]["sut"]["temperature"] = bad
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


def test_temperature_of_exactly_two_is_accepted():
    # Breaks if the bound is made exclusive: 2 is the highest value the API takes.
    data = _committed_config_data()
    data["models"]["sut"]["temperature"] = 2
    assert AppConfig.model_validate(data).models[Role.sut].temperature == 2


@pytest.mark.parametrize("bad", [0, -0.1, 1.5, float("inf"), float("nan")])
def test_top_p_outside_zero_exclusive_to_one_is_rejected(bad):
    # Breaks if top_p loses its range: 0 or >1 would be sent to the API and fail late.
    data = _committed_config_data()
    data["models"]["sut"]["top_p"] = bad
    with pytest.raises(ValidationError):
        AppConfig.model_validate(data)


@pytest.mark.parametrize("good", [None, 0.95, 1])
def test_top_p_accepts_none_and_values_up_to_one(good):
    # Breaks if the range is over-tightened, or None (= not sent) stops being allowed.
    data = _committed_config_data()
    data["models"]["helper"]["top_p"] = good
    assert AppConfig.model_validate(data).models[Role.helper].top_p == good


BLANKABLE = pytest.mark.parametrize(
    "path",
    [("models", "sut", "id"), ("safe_config", "hash")],
    ids=["model_id", "safe_config_hash"],
)


def _with_value(path, value):
    data = _committed_config_data()
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return data


@BLANKABLE
@pytest.mark.parametrize("blank", ["", " ", "\n"], ids=["empty", "space", "newline"])
def test_blank_config_strings_are_rejected(path, blank):
    # Breaks if these go back to plain `str`: a blank model id or URL would pass validation and
    # only fail at the first live call.
    with pytest.raises(ValidationError):
        AppConfig.model_validate(_with_value(path, blank))


@BLANKABLE
def test_config_strings_may_still_be_null(path):
    # Breaks if None stops being allowed: values stay null until the spike fills them.
    AppConfig.model_validate(_with_value(path, None))


@pytest.mark.parametrize("blank", ["", " ", None], ids=["empty", "space", "null"])
def test_blank_provider_name_is_rejected(blank):
    # Breaks if `provider` goes back to plain `str` or becomes nullable: get_model would look up
    # a blank name and fail with a confusing registry error.
    with pytest.raises(ValidationError):
        AppConfig.model_validate(_with_value(("provider",), blank))


def test_config_without_provider_is_rejected_naming_the_field():
    # Breaks if `provider` gets a default again (it used to be "stub"): a live run whose config
    # forgot `provider` would then silently build the fake model instead of failing.
    data = _committed_config_data()
    del data["provider"]
    with pytest.raises(ValidationError, match="provider"):
        AppConfig.model_validate(data)


def test_config_with_explicit_stub_provider_and_no_providers_is_valid():
    # Breaks if the stub stops being selectable by name, or `providers` becomes required.
    data = _committed_config_data()
    data["provider"] = "stub"
    del data["providers"]
    config = AppConfig.model_validate(data)
    assert config.provider == "stub"
    assert config.providers == {}


def test_config_names_no_vendor_in_its_schema_fields():
    # Breaks if a vendor block (e.g. a `token_factory` section) is added back to AppConfig: the
    # schema must stay provider-neutral, vendor settings live under `providers`.
    assert set(AppConfig.model_fields) == {
        "provider",
        "providers",
        "sandbox",
        "sandboxes",
        "models",
        "safe_config",
        "budget",
    }
    with pytest.raises(ValidationError):
        AppConfig.model_validate({**_committed_config_data(), "token_factory": {"base_url": "x"}})


LITERAL_CONFIG = {
    "provider": "token_factory",
    "models": {
        "helper": {"temperature": 0},
        "sut": {"temperature": 1.0, "top_p": 0.95},
        "planner": {"temperature": 0},
    },
    "safe_config": {"response_format": "json_schema", "thinking": False},
    "budget": {"total_usd": 60, "stop_at_fraction": 0.8},
}


def test_a_config_without_sandbox_loads_as_docker():
    # Breaks if `sandbox` becomes required (every existing config.yaml stops loading) or if the
    # default is not the built-in docker backend.
    config = AppConfig.model_validate(LITERAL_CONFIG)
    assert config.sandbox == "docker"
    assert config.sandboxes == {}


def test_config_names_the_sandbox_and_its_options():
    config = AppConfig.model_validate(
        {**LITERAL_CONFIG, "sandbox": "contree", "sandboxes": {"contree": {"region": "eu"}}}
    )
    assert config.sandbox == "contree"
    assert config.sandboxes == {"contree": {"region": "eu"}}


def test_a_blank_sandbox_name_is_rejected():
    # Breaks if `sandbox` loses NonEmptyStr: a blank name would reach get_sandbox.
    with pytest.raises(ValidationError):
        AppConfig.model_validate({**LITERAL_CONFIG, "sandbox": ""})


def test_the_sandbox_settings_do_not_change_safe_config_hash():
    # Breaks if sandbox/sandboxes leak into safe_config_hash: every recorded run's hash would
    # stop matching and get_model would refuse the config.
    from nemogate.common.llm import safe_config_hash

    plain = AppConfig.model_validate(LITERAL_CONFIG)
    named = AppConfig.model_validate(
        {**LITERAL_CONFIG, "sandbox": "contree", "sandboxes": {"contree": {"region": "eu"}}}
    )
    assert safe_config_hash(plain) == "8c5a0a1ec16e"
    assert safe_config_hash(named) == "8c5a0a1ec16e"


def test_the_committed_config_names_docker():
    assert load_config(REPO_ROOT / "config.yaml").sandbox == "docker"
