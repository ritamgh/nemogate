"""Contree sandbox adapter (`pip install nemogate[contree]`).

The entry point `nemogate.sandboxes: contree` names `create_sandbox`. This module imports no SDK
at load, so listing or naming the adapter never needs it; `default_client` and the driver ask for
the extra when they run.
"""

from collections.abc import Mapping
from typing import Any

from nemogate.common import env
from nemogate.proof import import_extra
from nemogate.proof.sandbox import Sandbox, SandboxUnavailableError

CREDENTIALS = ("NEBIUS_API_KEY", "NEBIUS_PROJECT_ID")


def default_client() -> Any:
    """A `Contree` client, built only once `.env` is loaded and both credentials are set."""
    # imported here so a core install never needs the SDK
    Contree = import_extra("contree_sdk", "contree").Contree

    # contree-sdk resolves its credentials when `Contree()` is built and sends an unset
    # variable's name as the credential (FACTS 3, 9), so load `.env` and check first.
    env.load_dotenv()
    env.require_env(*CREDENTIALS)
    return Contree()


def create_sandbox(options: Mapping[str, Any]) -> Sandbox:
    """The sandbox factory the `nemogate.sandboxes` entry point names. `options` is unused."""
    try:
        client = default_client()
        from nemogate.adapters.contree.driver import ContreeDriver
    except ImportError as exc:
        raise SandboxUnavailableError(str(exc)) from exc
    return ContreeDriver(client)
