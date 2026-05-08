"""
Smart Routing Engine — THE core of the gateway.

Decides which provider + model to use for every request based on:
  1. User tier (free / premium / enterprise)
  2. Current traffic load (RPS from Redis sliding window)
  3. Circuit breaker state (skip broken providers)
  4. Routing strategy (cost / latency / quality / auto)
  5. Provider average latency (live-tracked)

This is what separates a real gateway from just a proxy.
"""
import time
import json
from typing import Optional
import redis.asyncio as aioredis

from app.models import GatewayRequest, GatewayResponse, APIKeyInfo, RoutingStrategy, UserTier
from app.providers.base import BaseProvider
from app.providers.registry import get_provider, get_all_providers
from app.routing.circuit_breaker import CircuitBreaker
from app.config import (
    get_settings,
    TIER_MODEL_PREFERENCES,
    HIGH_TRAFFIC_FALLBACK,
    PROVIDER_PRICING,
    calculate_cost,
)


class TrafficMonitor:
    """
    Tracks requests-per-second using a Redis sliding window.
    Every request increments a counter; we read the last 60s to get RPS.
    """

    def __init__(self, redis_client: aioredis.Redis):
        self.redis = redis_client

    async def record_request(self) -> None:
        now = int(time.time())
        key = f"traffic:rps:{now}"
        await self.redis.incr(key)
        await self.redis.expire(key, 120)  # 2 min TTL

    async def get_current_rps(self) -> float:
        now = int(time.time())
        keys = [f"traffic:rps:{now - i}" for i in range(60)]
        values = await self.redis.mget(*keys)
        total = sum(int(v) for v in values if v)
        return total / 60.0

    async def get_traffic_tier(self) -> str:
        """Returns 'low', 'medium', 'high', or 'critical'."""
        s = get_settings()
        rps = await self.get_current_rps()
        if rps < s.traffic_low_rps:
            return "low"
        elif rps < s.traffic_medium_rps:
            return "medium"
        elif rps < s.traffic_high_rps:
            return "high"
        else:
            return "critical"


class SmartRouter:
    """
    Selects the optimal (provider, model) pair for a request.

    Decision tree:
    ┌─ Is a specific provider forced? → Use it (or error if unavailable)
    ├─ Is model explicitly set (not 'auto')? → Find provider that serves it
    └─ Auto routing:
       ├─ Get traffic tier (low/medium/high/critical)
       ├─ If HIGH/CRITICAL → override to fast fallback models regardless of tier
       ├─ Get tier preferences (free vs premium vs enterprise)
       ├─ Apply strategy filter (cost / latency / quality)
       └─ Pick first available (circuit breaker check)
    """

    def __init__(self, redis_client: aioredis.Redis):
        self.redis = redis_client
        self.circuit_breaker = CircuitBreaker(redis_client)
        self.traffic_monitor = TrafficMonitor(redis_client)

    async def select(
        self,
        request: GatewayRequest,
        api_key_info: APIKeyInfo,
    ) -> tuple[BaseProvider, str]:
        """
        Returns (provider, model_name) to use for this request.
        Raises RuntimeError if no healthy provider is available.
        """
        # Record this request for traffic monitoring
        await self.traffic_monitor.record_request()

        # 1. Hard override: caller explicitly picked a provider
        if request.force_provider:
            return await self._get_forced_provider(request)

        # 2. Explicit model (not 'auto'): find who can serve it
        if request.model != "auto":
            return await self._route_by_model(request.model)

        # 3. Auto routing — the interesting path
        return await self._auto_route(request, api_key_info)

    async def _get_forced_provider(
        self, request: GatewayRequest
    ) -> tuple[BaseProvider, str]:
        provider = get_provider(request.force_provider)
        if not provider:
            raise RuntimeError(f"Forced provider '{request.force_provider}' is not configured.")
        if not await self.circuit_breaker.is_available(provider.name):
            raise RuntimeError(f"Forced provider '{provider.name}' circuit is OPEN (down).")
        model = request.model if request.model != "auto" else provider.supported_models[0]
        return provider, model

    async def _route_by_model(self, model: str) -> tuple[BaseProvider, str]:
        """Find a healthy provider that serves the requested model."""
        for name, provider in get_all_providers().items():
            if model in provider.supported_models:
                if await self.circuit_breaker.is_available(name):
                    return provider, model
        raise RuntimeError(f"No healthy provider found for model '{model}'")

    async def _auto_route(
        self,
        request: GatewayRequest,
        api_key_info: APIKeyInfo,
    ) -> tuple[BaseProvider, str]:
        """
        The main routing logic. Selects provider+model based on:
        traffic load → user tier → routing strategy → circuit breaker
        """
        traffic_tier = await self.traffic_monitor.get_traffic_tier()

        # Under HIGH or CRITICAL load, even premium users get fast fallback
        # This protects SLA — Groq at 300ms beats OpenAI at 3000ms under load
        if traffic_tier in ("high", "critical"):
            candidates = HIGH_TRAFFIC_FALLBACK
        else:
            candidates = self._get_tier_candidates(api_key_info.tier, traffic_tier)

        # Apply routing strategy to sort/filter candidates
        candidates = await self._apply_strategy(candidates, request.strategy, traffic_tier)

        # Pick first candidate whose circuit is closed
        for provider_name, model in candidates:
            if not await self.circuit_breaker.is_available(provider_name):
                continue
            provider = get_provider(provider_name)
            if provider is None:
                continue
            return provider, model

        raise RuntimeError(
            "All providers are unavailable (circuits open). "
            "This is a serious incident — check provider dashboards."
        )

    def _get_tier_candidates(
        self, tier: UserTier, traffic_tier: str
    ) -> list[tuple[str, str]]:
        """
        Get ordered list of (provider, model) based on user tier.
        Under medium traffic, premium users get slightly downgraded.
        """
        prefs = TIER_MODEL_PREFERENCES.get(tier.value, TIER_MODEL_PREFERENCES["free"])

        if traffic_tier == "medium" and tier == UserTier.PREMIUM:
            # Medium traffic: skip the most expensive models, use mid-tier
            prefs = [
                p for p in prefs
                if p[1] not in ("gpt-4o", "claude-3-5-sonnet-20241022", "claude-3-opus-20240229")
            ] + [p for p in prefs if p[1] in ("gpt-4o", "claude-3-5-sonnet-20241022")]

        return prefs

    async def _apply_strategy(
        self,
        candidates: list[tuple[str, str]],
        strategy: RoutingStrategy,
        traffic_tier: str,
    ) -> list[tuple[str, str]]:
        """Re-order candidates based on routing strategy."""

        if strategy == RoutingStrategy.AUTO:
            # Auto: under load → prioritize latency, otherwise quality
            if traffic_tier in ("low",):
                return self._sort_by_quality(candidates)
            else:
                return await self._sort_by_latency(candidates)

        elif strategy == RoutingStrategy.COST_OPTIMIZED:
            return self._sort_by_cost(candidates)

        elif strategy == RoutingStrategy.LATENCY_OPTIMIZED:
            return await self._sort_by_latency(candidates)

        elif strategy == RoutingStrategy.QUALITY_FIRST:
            return self._sort_by_quality(candidates)

        elif strategy == RoutingStrategy.FORCE_FREE:
            # Only Groq and Together (cheap/free)
            return [c for c in candidates if c[0] in ("groq", "together")]

        return candidates

    def _sort_by_cost(self, candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Sort by cheapest average cost (input + output per 1M tokens)."""
        def cost_score(item: tuple[str, str]) -> float:
            provider, model = item
            pricing = PROVIDER_PRICING.get(provider, {}).get(model)
            if not pricing:
                return 999.0
            return (pricing["input"] + pricing["output"]) / 2

        return sorted(candidates, key=cost_score)

    async def _sort_by_latency(
        self, candidates: list[tuple[str, str]]
    ) -> list[tuple[str, str]]:
        """Sort by provider's rolling average latency (fastest first)."""
        from app.providers.registry import get_provider as _gp

        def latency_score(item: tuple[str, str]) -> float:
            provider_name, _ = item
            p = _gp(provider_name)
            return p.avg_latency_ms if p else 9999.0

        return sorted(candidates, key=latency_score)

    def _sort_by_quality(self, candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """
        Quality ranking — subjective but based on benchmark data.
        In production you'd pull this from your own eval results.
        """
        quality_rank = {
            ("anthropic", "claude-3-5-sonnet-20241022"): 1,
            ("openai", "gpt-4o"): 2,
            ("anthropic", "claude-3-opus-20240229"): 3,
            ("openai", "gpt-4o-mini"): 4,
            ("anthropic", "claude-3-5-haiku-20241022"): 5,
            ("gemini", "gemini-1.5-pro"): 6,
            ("groq", "llama-3.1-70b-versatile"): 7,
            ("gemini", "gemini-1.5-flash"): 8,
            ("together", "meta-llama/Meta-Llama-3.1-70B-Instruct-Turbo"): 9,
            ("groq", "llama-3.1-8b-instant"): 10,
        }
        return sorted(candidates, key=lambda c: quality_rank.get(c, 99))

    async def get_routing_debug_info(self, api_key_info: APIKeyInfo) -> dict:
        """Returns routing state info — useful for the admin dashboard."""
        traffic_tier = await self.traffic_monitor.get_traffic_tier()
        rps = await self.traffic_monitor.get_current_rps()
        cb_statuses = await self.circuit_breaker.get_all_statuses()

        return {
            "current_rps": round(rps, 2),
            "traffic_tier": traffic_tier,
            "user_tier": api_key_info.tier,
            "circuit_breakers": {
                p: s.state.value for p, s in cb_statuses.items()
            },
        }
