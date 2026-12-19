"""The model-provider registry behind `get_model(role)`.

A provider is a factory `factory(role, settings) -> BaseChatModel` registered under a name. The
config's `provider` picks the name. Built in: `stub`. Others come from the Python entry-point
group `nemogate.providers` (an adapter package declares one) or from `register_provider`, which
tests use. The core names no vendor: it only looks the configured name up here.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from typing import Any

import httpx
from langchain_core.language_models import BaseChatModel

from nemogate.schemas.config import AppConfig, ModelConfig
from nemogate.schemas.enums import Role

ENTRY_POINT_GROUP = "nemogate.providers"


@dataclass(frozen=True)
class ProviderSettings:
    """What a provider factory gets besides the role.

    `options` is the free settings dict of `providers.<name>` in config.yaml. `model` is the
    role's `models.<role>` entry and `config` the whole validated config (the factory attaches
    the spend handler from them). The two http clients exist so tests can route a provider's
    HTTP through a mock transport; a provider that makes no HTTP calls ignores them.
    """

    config: AppConfig
    model: ModelConfig
    options: dict[str, Any]
    http_client: httpx.Client | None = None
    http_async_client: httpx.AsyncClient | None = None


ProviderFactory = Callable[[Role, ProviderSettings], BaseChatModel]

_REGISTRY: dict[str, ProviderFactory] = {}


class UnknownProviderError(LookupError):
    """The configured provider name is neither registered nor an installed entry point."""


class ProviderUnavailableError(RuntimeError):
    """An installed provider's optional package is missing, so its entry point cannot load."""


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Register `factory` under `name`, replacing any earlier registration of that name."""
    if not name.strip():
        raise ValueError("a provider name must not be blank")
    _REGISTRY[name] = factory


def _entry_points() -> dict[str, metadata.EntryPoint]:
    return {ep.name: ep for ep in metadata.entry_points(group=ENTRY_POINT_GROUP)}


def registered_names() -> list[str]:
    """Every name `get_provider` can resolve: registered ones and installed entry points."""
    return sorted({*_REGISTRY, *_entry_points()})


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "_", name).lower()


def _install_hint(entry_point: Any, error: ImportError) -> str:
    """`install with: pip install '<dist>[<extra>]'` from the distribution's own metadata.

    The extra is the one whose requirements include the package the failed import named. With no
    metadata, or no matching extra, the generic words.
    """
    generic = "install the extra that provides this provider"
    dist = getattr(entry_point, "dist", None)
    missing = _normalise((error.name or "").split(".")[0])
    if dist is None or not missing:
        return generic
    for requirement in dist.requires or []:
        package, _, marker = requirement.partition(";")
        extra = re.search(r"extra\s*==\s*['\"]([^'\"]+)['\"]", marker)
        if extra and _normalise(re.split(r"[\s\[<>=!~(]", package.strip())[0]) == missing:
            return f"install it with: pip install '{dist.metadata['Name']}[{extra.group(1)}]'"
    return generic


def get_provider(name: str) -> ProviderFactory:
    """The factory for `name`: a registered one, else the installed entry point of that name."""
    if name in _REGISTRY:
        return _REGISTRY[name]
    entry_point = _entry_points().get(name)
    if entry_point is not None:
        try:
            factory = entry_point.load()
        except ImportError as exc:
            raise ProviderUnavailableError(
                f"provider {name!r} needs an optional package that is not installed ({exc}); "
                f"{_install_hint(entry_point, exc)}"
            ) from exc
        _REGISTRY[name] = factory
        return factory
    raise UnknownProviderError(
        f"unknown model provider {name!r}; registered providers: {', '.join(registered_names())}"
    )
