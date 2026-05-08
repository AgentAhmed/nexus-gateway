"""
Provider Registry — Single source of truth for all available providers.
The routing engine queries this to find healthy, available providers.
"""
from typing import Optional
from app.providers.base import BaseProvider
from app.providers.openai_provider import OpenAIProvider
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.groq_provider import GroqProvider
from app.config import get_settings

_registry: dict[str, BaseProvider] = {}


def initialize_registry() -> None:
    """
    Called at gateway startup.
    Only registers providers whose API keys are configured.
    This means the gateway works even if you only have Groq (free).
    """
    settings = get_settings()

    if settings.groq_api_key:
        _registry["groq"] = GroqProvider(api_key=settings.groq_api_key)

    if settings.openai_api_key:
        _registry["openai"] = OpenAIProvider(api_key=settings.openai_api_key)

    if settings.anthropic_api_key:
        _registry["anthropic"] = AnthropicProvider(api_key=settings.anthropic_api_key)

    # Together AI uses OpenAI-compatible API with different base URL
    # You can extend OpenAIProvider for this
    if settings.together_api_key:
        from app.providers.openai_provider import OpenAIProvider
        together = OpenAIProvider(api_key=settings.together_api_key)
        together._base_url = "https://api.together.xyz/v1"  # type: ignore
        _registry["together"] = together

    available = list(_registry.keys())
    if not available:
        raise RuntimeError(
            "No LLM providers configured. Set at least one API key in .env. "
            "GROQ_API_KEY is free to obtain at console.groq.com"
        )

    print(f"✅ Gateway initialized with providers: {available}")


def get_provider(name: str) -> Optional[BaseProvider]:
    """Get a specific provider by name."""
    return _registry.get(name)


def get_all_providers() -> dict[str, BaseProvider]:
    """Get all registered providers."""
    return _registry.copy()


def get_available_providers() -> list[str]:
    """List of provider names that are configured."""
    return list(_registry.keys())


def provider_supports_model(provider_name: str, model: str) -> bool:
    """Check if a provider can serve a specific model."""
    provider = _registry.get(provider_name)
    if not provider:
        return False
    return model in provider.supported_models
