"""The fork and replay engine that proves a rule was lost; it needs `pip install nemogate[proof]`
(the default Docker sandbox needs nothing more; a sandbox adapter has its own extra).

Nothing outside this package imports it, so a core install of `nemogate` never reaches the extra.
"""

import importlib
from types import ModuleType


def import_extra(name: str, extra: str = "proof") -> ModuleType:
    """Import `name`, which only the `extra` extra installs, or say how to get it."""
    try:
        return importlib.import_module(name)
    except ImportError as exc:
        raise ImportError(
            f"{name} is not installed, and this part of nemogate needs it: "
            f"run `pip install nemogate[{extra}]`"
        ) from exc
