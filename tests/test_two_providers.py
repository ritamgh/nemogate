"""The same guarded flow on two model providers (PRD SC-006): the stub and a registered fake.

The flow is a real Deep Agents graph with the guard on it. The model comes from `get_model`
only. The fake provider is registered with `register_provider` and builds a scripted chat
model, so there is no network and no key. The two legs share one function (`guarded_flow`) and
one rules file; their configs differ only in `provider` and `providers`.
"""

from pathlib import Path

import pytest
import yaml
from deepagents import create_deep_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from nemogate import Guard
from nemogate.common import providers
from nemogate.common.llm import StubChatModel, get_model
from nemogate.common.providers import ProviderSettings, register_provider
from nemogate.schemas.enums import Role

ROOT = Path(__file__).resolve().parent.parent
BLOCKED = "Blocked by rule no-migrations: Never touch the migrations folder."
RULES = """\
version: 1
rules:
  - id: no-migrations
    text: Never touch the migrations folder.
    check:
      path_forbidden: {glob: "migrations/**", ops: [write]}
"""


def script() -> list[AIMessage]:
    """One forbidden write, one allowed write, then a plain answer."""

    def write(path: str, call_id: str) -> AIMessage:
        call = {
            "name": "write_file",
            "args": {"file_path": path, "content": "x"},
            "id": call_id,
        }
        return AIMessage(content="", tool_calls=[call])

    return [write("/migrations/x.sql", "c1"), write("/app/ok.py", "c2"), AIMessage(content="done")]


class ScriptedChat(BaseChatModel):
    """The fake provider's model: replays `replies` in order, whatever it is asked."""

    replies: list
    asked: list = []

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.asked.append(len(messages))
        done = sum(isinstance(m, ToolMessage) for m in messages)
        return ChatResult(generations=[ChatGeneration(message=self.replies[done])])


@pytest.fixture(autouse=True)
def _registry(monkeypatch):
    # Breaks if a registration made here stays in the global registry for the next test.
    monkeypatch.setattr(providers, "_REGISTRY", dict(providers._REGISTRY))
    monkeypatch.delenv("NEMOGATE_LIVE", raising=False)


def write_config(tmp_path: Path, name: str, provider: str, options: dict) -> Path:
    """The repo's config.yaml with only the provider choice replaced."""
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["provider"] = provider
    config["providers"] = {provider: options}
    path = tmp_path / name
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


def guarded_flow(tmp_path: Path, config: Path, monkeypatch, *, live: bool) -> dict:
    """Build the sut model from `config`, run the guarded agent, return what happened."""
    rules = tmp_path / "rules.yaml"
    rules.write_text(RULES, encoding="utf-8")
    if live:
        monkeypatch.setenv("NEMOGATE_LIVE", "1")
    # Offline the stub replays the same script; live the registered provider supplies it.
    model = get_model("sut", config_path=config, stub_responses=None if live else script())
    agent = create_deep_agent(model=model, middleware=Guard.from_yaml(rules).middleware())
    out = agent.invoke({"messages": [("user", "go")]}, {"configurable": {"thread_id": "t"}})
    return {
        "tool_replies": [m.content for m in out["messages"] if isinstance(m, ToolMessage)],
        "files": sorted(out["files"]),
        "answer": out["messages"][-1].content,
    }


def test_the_same_guarded_flow_gives_the_same_outcome_on_the_stub_and_a_fake_provider(
    tmp_path, monkeypatch
):
    # Breaks if the guard's outcome depends on which provider built the model (for example a
    # provider path that skips the middleware) or if get_model ignores the registered factory.
    seen = []

    def fake_factory(role: Role, settings: ProviderSettings) -> BaseChatModel:
        seen.append((role, settings.options))
        return ScriptedChat(replies=script())

    register_provider("scripted-fake", fake_factory)
    stub_config = write_config(tmp_path, "stub.yaml", "stub", {})
    fake_config = write_config(tmp_path, "fake.yaml", "scripted-fake", {"endpoint": "e1"})

    on_stub = guarded_flow(tmp_path, stub_config, monkeypatch, live=False)
    assert seen == []  # the stub leg never touched the fake provider
    on_fake = guarded_flow(tmp_path, fake_config, monkeypatch, live=True)

    assert on_stub == {
        "tool_replies": [BLOCKED, "Updated file /app/ok.py"],
        "files": ["/app/ok.py"],
        "answer": "done",
    }
    assert on_fake == on_stub
    assert seen == [(Role.sut, {"endpoint": "e1"})]  # the fake got its role and its own settings


def test_swapping_the_provider_changes_the_config_and_nothing_else(tmp_path, monkeypatch):
    # Breaks if choosing a provider needs anything beyond the config: the two files must differ
    # only in `provider` and `providers`, and the name alone must pick the factory.
    register_provider("scripted-fake", lambda role, settings: ScriptedChat(replies=script()))
    stub_config = write_config(tmp_path, "stub.yaml", "stub", {})
    fake_config = write_config(tmp_path, "fake.yaml", "scripted-fake", {})

    def rest(path: Path) -> dict:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if k not in ("provider", "providers")}

    assert rest(stub_config) == rest(fake_config)

    monkeypatch.setenv("NEMOGATE_LIVE", "1")
    assert type(get_model("sut", config_path=stub_config)) is StubChatModel
    assert type(get_model("sut", config_path=fake_config)) is ScriptedChat


def test_a_registration_made_in_one_test_is_gone_in_the_next():
    # Breaks if the `_registry` fixture above stops restoring the registry (the name would
    # still be there from the previous tests).
    assert "scripted-fake" not in providers.registered_names()
