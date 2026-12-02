"""Null AI provider — raises on use, keeping the default config safe."""

from __future__ import annotations

from .base import AIProvider

NOT_CONFIGURED_MESSAGE = (
    "No AI provider configured. Configure one in Administration -> AI Provider. "
    "(Azure OpenAI / local-model support is planned but not implemented yet.)"
)


class NullProvider(AIProvider):
    def complete(
        self, system: str, user: str, *, max_tokens: int = 8192, timeout: float | None = None
    ) -> str:
        raise RuntimeError(NOT_CONFIGURED_MESSAGE)

    @property
    def identity(self) -> str:
        return "none"
