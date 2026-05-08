"""
Abstract base class for all LLM provider adapters.
Every provider implements this interface — gateway logic never touches provider-specific code.
"""
from abc import ABC, abstractmethod
from typing import AsyncGenerator
from app.models import GatewayRequest, GatewayResponse
import time


class BaseProvider(ABC):
    """
    Adapter pattern: each provider translates between canonical format and its own API.
    
    To add a new provider:
    1. Create a new file: app/providers/myprovider_provider.py
    2. Subclass BaseProvider
    3. Implement the 3 abstract methods
    4. Register in app/providers/registry.py
    
    That's it. Zero changes to routing, caching, or middleware.
    """

    def __init__(self, api_key: str):
        self.api_key = api_key
        self._avg_latency_ms: float = 500.0  # rolling average, updated after each call

    @property
    @abstractmethod
    def name(self) -> str:
        """Provider identifier: 'openai', 'anthropic', 'groq', etc."""
        ...

    @property
    @abstractmethod
    def supported_models(self) -> list[str]:
        """List of model names this provider supports."""
        ...

    @property
    def avg_latency_ms(self) -> float:
        return self._avg_latency_ms

    @abstractmethod
    async def complete(self, request: GatewayRequest) -> GatewayResponse:
        """
        Send a non-streaming completion request.
        Must translate request → provider format, call API, translate response → GatewayResponse.
        Must set: response.provider_used, response.usage, response.cost_usd
        """
        ...

    @abstractmethod
    async def stream(self, request: GatewayRequest) -> AsyncGenerator[str, None]:
        """
        Send a streaming completion request.
        Must yield SSE-formatted strings: "data: {json}\n\n"
        Final chunk must be: "data: [DONE]\n\n"
        """
        ...

    @abstractmethod
    async def health_check(self) -> bool:
        """Returns True if provider is reachable and responsive."""
        ...

    def update_latency(self, latency_ms: float, alpha: float = 0.2):
        """Exponential moving average for latency tracking."""
        self._avg_latency_ms = alpha * latency_ms + (1 - alpha) * self._avg_latency_ms

    def _messages_to_text(self, request: GatewayRequest) -> str:
        """Helper: extract system prompt and format messages for providers that need it."""
        parts = []
        for msg in request.messages:
            content = msg.content if isinstance(msg.content, str) else str(msg.content)
            parts.append(f"{msg.role}: {content}")
        return "\n".join(parts)

    def _extract_system_prompt(self, request: GatewayRequest) -> tuple[str | None, list]:
        """
        Extract system message from messages list.
        Anthropic needs system as a separate field, not in messages array.
        """
        system = None
        other_messages = []
        for msg in request.messages:
            if msg.role == "system":
                system = msg.content if isinstance(msg.content, str) else str(msg.content)
            else:
                other_messages.append(msg)
        return system, other_messages
