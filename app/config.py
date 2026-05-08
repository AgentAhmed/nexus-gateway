"""
Central configuration for NexusAI Gateway.
All settings come from environment variables (12-factor app).
"""
from pydantic_settings import BaseSettings
from typing import Optional
from functools import lru_cache


class Settings(BaseSettings):
    # ── Provider API Keys ──────────────────────────────────────────
    openai_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    groq_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    together_api_key: Optional[str] = None

    # ── Infrastructure ─────────────────────────────────────────────
    redis_url: str = "redis://localhost:6379"
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/nexus_gateway"

    # ── Gateway Auth ───────────────────────────────────────────────
    gateway_api_key_header: str = "X-API-Key"
    admin_secret: str = "change-me-in-production"

    # ── Rate Limits ────────────────────────────────────────────────
    free_rpm: int = 10          # requests per minute
    free_tpm: int = 10_000      # tokens per minute
    free_daily_budget: float = 0.10   # USD

    premium_rpm: int = 100
    premium_tpm: int = 500_000
    premium_daily_budget: float = 10.00

    enterprise_rpm: int = 0     # 0 = unlimited
    enterprise_tpm: int = 0
    enterprise_daily_budget: float = 0.0  # 0 = no limit

    # ── Circuit Breaker ────────────────────────────────────────────
    cb_failure_threshold: int = 5       # failures before OPEN
    cb_window_seconds: int = 60         # window to count failures
    cb_recovery_timeout: int = 120      # seconds before HALF-OPEN probe

    # ── Traffic Thresholds (RPS) ───────────────────────────────────
    traffic_low_rps: float = 2.0
    traffic_medium_rps: float = 8.0
    traffic_high_rps: float = 15.0

    # ── Caching ────────────────────────────────────────────────────
    exact_cache_ttl: int = 3600         # 1 hour
    semantic_cache_enabled: bool = True
    semantic_cache_threshold: float = 0.95  # cosine similarity

    # ── Timeouts ──────────────────────────────────────────────────
    provider_timeout: int = 30          # seconds
    streaming_timeout: int = 120

    # ── Logging ───────────────────────────────────────────────────
    log_level: str = "INFO"
    log_requests: bool = True

    class Config:
        env_file = ".env"


@lru_cache()
def get_settings() -> Settings:
    return Settings()


# ── Provider Pricing Table (USD per 1M tokens) ──────────────────────
# Keep this updated as providers change prices
PROVIDER_PRICING = {
    # provider: {model: {input: $/1M, output: $/1M}}
    "openai": {
        "gpt-4o":           {"input": 2.50,  "output": 10.00},
        "gpt-4o-mini":      {"input": 0.15,  "output": 0.60},
        "gpt-3.5-turbo":    {"input": 0.50,  "output": 1.50},
    },
    "anthropic": {
        "claude-3-5-sonnet-20241022": {"input": 3.00, "output": 15.00},
        "claude-3-5-haiku-20241022":  {"input": 0.80, "output": 4.00},
        "claude-3-opus-20240229":     {"input": 15.00,"output": 75.00},
    },
    "groq": {
        "llama-3.1-70b-versatile":    {"input": 0.59, "output": 0.79},
        "llama-3.1-8b-instant":       {"input": 0.05, "output": 0.08},
        "mixtral-8x7b-32768":         {"input": 0.24, "output": 0.24},
        "gemma2-9b-it":               {"input": 0.20, "output": 0.20},
    },
    "gemini": {
        "gemini-1.5-flash":       {"input": 0.075, "output": 0.30},
        "gemini-1.5-pro":         {"input": 3.50,  "output": 10.50},
        "gemini-1.0-pro":         {"input": 0.50,  "output": 1.50},
    },
    "together": {
        "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo": {"input": 0.88, "output": 0.88},
        "mistralai/Mixtral-8x7B-Instruct-v0.1":          {"input": 0.60, "output": 0.60},
    },
}


def calculate_cost(provider: str, model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Calculate cost in USD for a request."""
    pricing = PROVIDER_PRICING.get(provider, {}).get(model)
    if not pricing:
        return 0.0
    cost = (prompt_tokens / 1_000_000 * pricing["input"] +
            completion_tokens / 1_000_000 * pricing["output"])
    return round(cost, 8)


# ── Tier-to-Model Mapping ────────────────────────────────────────────
# What models each tier gets access to, ordered by preference
TIER_MODEL_PREFERENCES = {
    "free": [
        ("groq", "llama-3.1-70b-versatile"),
        ("groq", "llama-3.1-8b-instant"),
        ("groq", "gemma2-9b-it"),
        ("together", "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo"),
    ],
    "premium": [
        ("openai", "gpt-4o"),
        ("anthropic", "claude-3-5-sonnet-20241022"),
        ("openai", "gpt-4o-mini"),
        ("anthropic", "claude-3-5-haiku-20241022"),
        ("gemini", "gemini-1.5-flash"),
        ("groq", "llama-3.1-70b-versatile"),   # fallback under load
    ],
    "enterprise": [
        ("anthropic", "claude-3-5-sonnet-20241022"),
        ("openai", "gpt-4o"),
        ("anthropic", "claude-3-opus-20240229"),
        ("openai", "gpt-4o-mini"),
        ("groq", "llama-3.1-70b-versatile"),
    ],
}

# Under HIGH traffic, even premium users get downgraded to these
HIGH_TRAFFIC_FALLBACK = [
    ("groq", "llama-3.1-70b-versatile"),
    ("groq", "llama-3.1-8b-instant"),
    ("together", "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo"),
]
