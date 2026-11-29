"""Plugin protocols for custom EOD price and gap-fill providers."""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from ..universe import Security


@runtime_checkable
class GapFillProvider(Protocol):
    """Protocol for registering custom or private single-session gap-fill feeds.

    Implementations return a dict with keys ``{"Date", "Close", "Volume", "Source"}``
    (plus optional ``"Price basis"``) or ``None`` if the provider does not cover the
    security or has no close for ``session``.
    """

    name: str

    def fetch_close(self, security: Security, session: date) -> dict | None: ...


class ProviderRegistry:
    """Ordered registry of GapFillProvider plugins."""

    def __init__(self) -> None:
        self._providers: list[GapFillProvider] = []

    def register(self, provider: GapFillProvider) -> None:
        self._providers.append(provider)

    @property
    def providers(self) -> tuple[GapFillProvider, ...]:
        return tuple(self._providers)

    def fill(self, security: Security, session: date) -> dict | None:
        for provider in self._providers:
            result = provider.fetch_close(security, session)
            if result is not None:
                return result
        return None
