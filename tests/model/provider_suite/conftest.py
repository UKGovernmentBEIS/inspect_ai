import pytest

from .player import bypass_proxies


@pytest.fixture(autouse=True)
def loopback_without_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every request to the player on loopback, whatever proxy is set."""
    bypass_proxies(monkeypatch)
