"""The adapter's tests use the core's offline fixtures and keep the SDK off real credentials."""

import pytest

from nemogate.common.tests.conftest import _isolated, live  # noqa: F401


@pytest.fixture(autouse=True)
def _contree_home(tmp_path, monkeypatch):
    # Breaks if a test reads the developer's real Contree credentials.
    monkeypatch.setenv("CONTREE_HOME", str(tmp_path / "contree-home"))
    monkeypatch.delenv("NEBIUS_API_KEY", raising=False)
