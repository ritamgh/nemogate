"""The Token Factory provider: `ChatOpenAI` on Chat Completions against the configured base URL.

Registered as `token_factory` (pyproject.toml, entry-point group `nemogate.providers`). The model
carries a `SpendHandler` that reserves each call's estimated cost before the request and settles it
at the real usage; SDK retries are off, so every HTTP request is one reserve.
"""

import os
from collections.abc import AsyncIterator, Iterator
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable
from langchain_openai import ChatOpenAI
from pydantic import PrivateAttr

from nemogate.common.env import require_env
from nemogate.common.llm import ConfigError, SpendHandler, require_value
from nemogate.common.providers import ProviderSettings
from nemogate.schemas.enums import Role

API_KEY_ENV = "NEBIUS_API_KEY"

# safe_config.response_format -> the name ChatOpenAI.with_structured_output calls that method
_METHOD_FOR_RESPONSE_FORMAT = {"json_schema": "json_schema", "json_object": "json_mode"}


class _TokenFactoryChat(ChatOpenAI):
    """ChatOpenAI that never lets the API key out through a provider error message, and always
    sends the safe config's thinking switch and structured-output method."""

    _thinking: bool = PrivateAttr()
    _structured_method: str = PrivateAttr()

    def with_structured_output(
        self, schema: Any = None, *, method: Any = None, **kwargs: Any
    ) -> Runnable:
        # The base class defaults to function_calling, and a caller can ask for json_mode, which
        # Super answers with prose (docs/FACTS.md decision log). Only the safe config's method goes.
        configured = _METHOD_FOR_RESPONSE_FORMAT[self._structured_method]
        if method is not None and method != configured:
            raise ValueError(
                f"with_structured_output(method={method!r}) conflicts with the safe config's "
                f"{self._structured_method!r} ({configured!r}); omit method to use it"
            )
        return super().with_structured_output(schema, method=configured, **kwargs)

    def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict:
        # Every call path builds its request here. A bound extra_body replaces the default one
        # wholesale, so the switch is merged in last, and the safe config wins over the caller.
        payload = super()._get_request_payload(*args, **kwargs)
        extra = dict(payload.get("extra_body") or {})
        # A response_format in either place reaches the wire (extra_body overrides the field), and
        # only the safe config's type may go. A request that sets none (chat, tools) is fine.
        for sent in (payload.get("response_format"), extra.get("response_format")):
            if sent is None:
                continue
            # A pydantic class here is turned into a json_schema format by the SDK.
            kind = sent.get("type") if isinstance(sent, dict) else "json_schema"
            if kind != self._structured_method:
                raise ValueError(
                    f"response_format type {kind!r} conflicts with the safe config's "
                    f"{self._structured_method!r}; only the configured one may be sent"
                )
        template = {**(extra.get("chat_template_kwargs") or {}), "enable_thinking": self._thinking}
        payload["extra_body"] = {**extra, "chat_template_kwargs": template}
        return payload

    def _redacted(self, exc: Exception) -> RuntimeError | None:
        key = self.openai_api_key.get_secret_value() if self.openai_api_key else ""
        text = f"{exc!s} {exc!r}"
        if not key or key not in text:
            return None
        return RuntimeError(f"{type(exc).__name__}: {str(exc).replace(key, '***')}")

    # Each override catches, then raises *after* the except block so the new error carries no
    # __context__ (the original exception, with the key in it, is dropped).

    def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:
        safe = None
        try:
            return super()._generate(*args, **kwargs)
        except Exception as exc:
            safe = self._redacted(exc)
            if safe is None:
                raise
        raise safe from None

    async def _agenerate(self, *args: Any, **kwargs: Any) -> ChatResult:
        safe = None
        try:
            return await super()._agenerate(*args, **kwargs)
        except Exception as exc:
            safe = self._redacted(exc)
            if safe is None:
                raise
        raise safe from None

    def _stream(self, *args: Any, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        safe = None
        try:
            yield from super()._stream(*args, **kwargs)
        except Exception as exc:
            safe = self._redacted(exc)
            if safe is None:
                raise
        if safe is not None:
            raise safe from None

    async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        safe = None
        try:
            async for chunk in super()._astream(*args, **kwargs):
                yield chunk
        except Exception as exc:
            safe = self._redacted(exc)
            if safe is None:
                raise
        if safe is not None:
            raise safe from None


def create_chat_model(role: Role, settings: ProviderSettings) -> BaseChatModel:
    """The `token_factory` provider: ChatOpenAI against `providers.token_factory.base_url`."""
    require_env(API_KEY_ENV)
    model_cfg, config = settings.model, settings.config
    base_url = require_value(
        settings.options.get("base_url"), "providers.token_factory.base_url", role
    )
    if not str(base_url).strip():
        raise ConfigError(
            f"config.yaml providers.token_factory.base_url is blank (role {role.value})"
        )
    safe = config.safe_config
    kwargs: dict[str, Any] = {}
    if model_cfg.temperature is not None:
        kwargs["temperature"] = model_cfg.temperature
    if model_cfg.top_p is not None:
        kwargs["top_p"] = model_cfg.top_p
    if settings.http_client is not None:
        kwargs["http_client"] = settings.http_client
    if settings.http_async_client is not None:
        kwargs["http_async_client"] = settings.http_async_client
    model = _TokenFactoryChat(
        model=model_cfg.id,
        base_url=base_url,
        api_key=os.environ[API_KEY_ENV],
        use_responses_api=False,
        stream_usage=True,
        timeout=120,
        max_retries=0,  # one HTTP request per reserve; the SDK must not resend on its own
        callbacks=[SpendHandler(role, model_cfg, config)],
        **kwargs,
    )
    # Thinking is on by default on Token Factory (docs/FACTS.md section 2); always send the switch.
    model._thinking = safe.thinking
    model._structured_method = safe.response_format
    return model
