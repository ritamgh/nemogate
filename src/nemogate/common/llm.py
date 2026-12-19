"""`get_model(role)`: the only place a model client is built (AGENTS.md rule 1).

Not live (default): a deterministic `StubChatModel`; no network, no spend.
Live (`NEMOGATE_LIVE=1`): the factory registered (common/providers.py) under the config's
`provider` name builds the model. A provider attaches `SpendHandler`, a callback that reserves the
call's estimated cost (refusing past the cap) before each request and settles it at the real usage
afterwards. A provider keeps client retries off, so every HTTP request is one reserve; a retry
made above the model starts a new call and is reserved again.
"""

import hashlib
import json
import logging
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
from langchain_core.callbacks import BaseCallbackHandler, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult, LLMResult
from pydantic import PrivateAttr

from nemogate.common.env import REPO_ROOT, is_live, repo_config_path
from nemogate.common.providers import (
    ProviderSettings,
    ProviderUnavailableError,
    UnknownProviderError,
    get_provider,
    register_provider,
)
from nemogate.common.spend import admit, append_spend, cost_usd
from nemogate.schemas.config import AppConfig, ModelConfig, load_config
from nemogate.schemas.enums import Role

logger = logging.getLogger(__name__)

RESERVE_OUTPUT_TOKENS = 4096  # output tokens reserved per call, before the real usage is known
CHARS_PER_TOKEN = 3  # deliberately low (real text is ~4): over-estimating the input is safe


class ConfigError(RuntimeError):
    """A live call needs a config value that config.yaml leaves null."""


_ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}


class StubChatModel(BaseChatModel):
    """Offline model: replays `responses` in order, else a fixed reply naming the role."""

    role: str
    responses: list[AIMessage] | None = None
    _next: int = PrivateAttr(default=0)

    @property
    def _llm_type(self) -> str:
        return "nemogate-stub"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "StubChatModel":
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.responses is None:
            reply = AIMessage(content=f"stub reply from {self.role}")
        elif self._next >= len(self.responses):
            raise RuntimeError(
                f"stub_responses exhausted after {len(self.responses)} replies "
                f"(role {self.role}): the code under test made one more model call than scripted"
            )
        else:
            reply = self.responses[self._next]
            self._next += 1
        if reply.usage_metadata is None:
            reply = reply.model_copy(update={"usage_metadata": dict(_ZERO_USAGE)})
        return ChatResult(generations=[ChatGeneration(message=reply)])


def _message_chars(message: BaseMessage) -> int:
    """Characters a message adds to the prompt: its content plus any tool calls it carries.

    Tool-call arguments count (a `write_file` call carries the whole file), so a long history of
    them is not under-estimated.
    """
    chars = len(str(message.content))
    if isinstance(message, AIMessage):
        for call in message.tool_calls:
            chars += len(call["name"]) + len(json.dumps(call["args"], default=str))
        # A client sends these too, as the raw (unparsed) arguments string.
        for bad in message.invalid_tool_calls:
            chars += len(bad["name"] or "") + len(bad["args"] or "")
    return chars


class SpendHandler(BaseCallbackHandler):
    """Reserve the estimated cost before a request is sent; settle at the real usage after.

    A response with no token usage is settled at its reserve, so the cap never loses the call.
    """

    raise_error = True  # an exception here must stop the call, not just log a warning

    def __init__(self, role: Role, model_cfg: ModelConfig, config: AppConfig) -> None:
        self.role = role
        self.model_cfg = model_cfg
        self.config = config
        self._reserved: dict[str, tuple[int, int]] = {}  # run_id -> (input, output) tokens

    def on_chat_model_start(
        self, serialized: Any, messages: Any, *, run_id: Any, **kwargs: Any
    ) -> None:
        chars = sum(_message_chars(m) for batch in messages for m in batch)
        params = kwargs.get("invocation_params") or {}
        tools = params.get("tools")
        if tools:
            chars += len(json.dumps(tools, default=str))
        est_input = math.ceil(chars / CHARS_PER_TOKEN)
        est_output = max(RESERVE_OUTPUT_TOKENS, params.get("max_tokens") or 0)
        admit(
            self.config,
            self.role,
            str(self.model_cfg.id),
            str(run_id),
            est_input,
            est_output,
            self.model_cfg,
        )
        self._reserved[str(run_id)] = (est_input, est_output)

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        # The on-disk reserve stays counted (never settled); only the in-memory entry goes.
        self._reserved.pop(str(run_id), None)

    def on_llm_end(self, response: LLMResult, *, run_id: Any, **kwargs: Any) -> None:
        reserved = self._reserved.pop(str(run_id), None)
        usage = self._usage(response)
        if usage is None:
            if reserved is None:
                return  # no settle line: the reserve stays counted in full
            logger.warning(
                "The %s response carried no token usage; settled at its reserve "
                "(%d input + %d output tokens)",
                self.role.value,
                *reserved,
            )
            usage = reserved
        input_tokens, output_tokens = usage
        append_spend(
            self.role,
            str(self.model_cfg.id),
            input_tokens,
            output_tokens,
            cost_usd(input_tokens, output_tokens, self.model_cfg),
            call_id=str(run_id),
        )

    def _usage(self, response: LLMResult) -> tuple[int, int] | None:
        # Only the first generation: with n > 1 the response's one usage object is copied onto
        # every candidate, so summing them would bill the request n times.
        first = response.generations[0][0] if response.generations[0] else None
        usage = (
            first.message.usage_metadata
            if isinstance(first, ChatGeneration) and isinstance(first.message, AIMessage)
            else None
        )
        if usage:
            return usage["input_tokens"], usage["output_tokens"]
        token_usage = (response.llm_output or {}).get("token_usage") or {}
        if "prompt_tokens" in token_usage and "completion_tokens" in token_usage:
            return token_usage["prompt_tokens"], token_usage["completion_tokens"]
        return None


def require_value(value: Any, field: str, role: Role) -> Any:
    """`value`, or a ConfigError naming `field`: a live call needs every config value it reads."""
    if value is None:
        raise ConfigError(f"config.yaml has no {field} for role {role.value}; a live call needs it")
    return value


def safe_config_hash(config: AppConfig) -> str:
    """First 12 hex digits of sha256 over the settings that make runs comparable.

    The hashed text is compact JSON with sorted keys (no spaces) of

        {"response_format": <str|null>, "thinking": <bool|null>,
         "sampling": {"helper": {"temperature": <number|null>, "top_p": <number|null>},
                      "planner": {...}, "sut": {...}}}

    so a change to the safe config or to any role's temperature or top_p changes the hash that
    every trace line and run record carries. Unset values hash as null. Prices, ids and the
    stored `safe_config.hash` itself are not covered.
    """
    sampling = {
        role.value: {
            "temperature": config.models[role].temperature,
            "top_p": config.models[role].top_p,
        }
        for role in (Role.helper, Role.sut, Role.planner)
    }
    settings = {
        "response_format": config.safe_config.response_format,
        "thinking": config.safe_config.thinking,
        "sampling": sampling,
    }
    text = json.dumps(settings, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _stub_provider(role: Role, settings: ProviderSettings) -> BaseChatModel:
    return StubChatModel(role=role.value)


# The only built-in provider; every other one is an adapter package's entry point.
register_provider("stub", _stub_provider)


def get_model(
    role: Role | str,
    *,
    stub_responses: Sequence[str | AIMessage] | None = None,
    config_path: Path | None = None,
    http_client: httpx.Client | None = None,
    http_async_client: httpx.AsyncClient | None = None,
) -> BaseChatModel:
    """Return the chat model for `role`: a stub unless NEMOGATE_LIVE=1, else the configured one.

    `http_client` / `http_async_client` exist only so tests can route the live path through an
    httpx MockTransport.
    """
    role = Role(role)
    if not is_live():
        replies = (
            None
            if stub_responses is None
            else [r if isinstance(r, AIMessage) else AIMessage(content=r) for r in stub_responses]
        )
        return StubChatModel(role=role.value, responses=replies)

    if stub_responses is not None:
        raise ValueError(
            "stub_responses given while NEMOGATE_LIVE=1: a test meant for the stub must never spend"
        )
    config = load_config(config_path or repo_config_path(REPO_ROOT))
    model_cfg = config.models[role]
    require_value(model_cfg.id, "id", role)
    require_value(model_cfg.input_usd_per_mtok, "input_usd_per_mtok", role)
    require_value(model_cfg.output_usd_per_mtok, "output_usd_per_mtok", role)
    safe = config.safe_config
    require_value(safe.response_format, "safe_config.response_format", role)
    require_value(safe.thinking, "safe_config.thinking", role)
    stored_hash = require_value(safe.hash, "safe_config.hash", role)
    current_hash = safe_config_hash(config)
    if stored_hash != current_hash:
        raise ConfigError(
            f"config.yaml safe_config.hash is {stored_hash} but the safe config and sampling "
            f"hash to {current_hash}; update the hash with the settings"
        )
    try:
        factory = get_provider(config.provider)
    except (UnknownProviderError, ProviderUnavailableError) as exc:
        raise ConfigError(f"config.yaml provider: {exc}") from None
    settings = ProviderSettings(
        config=config,
        model=model_cfg,
        options=dict(config.providers.get(config.provider, {})),
        http_client=http_client,
        http_async_client=http_async_client,
    )
    return factory(role, settings)
