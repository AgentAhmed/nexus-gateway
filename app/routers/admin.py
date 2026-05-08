"""
Admin Router — Observability, health monitoring, and operations.
Protected by admin secret header.
"""
from fastapi import APIRouter, Request, HTTPException, Header
from typing import Optional
import redis.asyncio as aioredis
from fastapi import Depends

from app.routing.router import SmartRouter, TrafficMonitor
from app.routing.circuit_breaker import CircuitBreaker
from app.cache.redis_cache import ResponseCache
from app.providers.registry import get_all_providers
from app.models import ProviderHealth, TrafficStats
from app.config import get_settings

router = APIRouter(prefix="/admin")


def _check_admin_auth(x_admin_secret: Optional[str] = Header(None)):
    if x_admin_secret != get_settings().admin_secret:
        raise HTTPException(status_code=403, detail="Invalid admin secret")


def get_redis(request: Request) -> aioredis.Redis:
    return request.app.state.redis


@router.get("/health")
async def provider_health(request: Request, _=Depends(_check_admin_auth)):
    """
    Real-time health status of all configured providers.
    Shows circuit breaker states and average latency.
    """
    redis = get_redis(request)
    cb = CircuitBreaker(redis)
    providers = get_all_providers()
    health = []

    for name, provider in providers.items():
        status = await cb.get_status(name)
        health.append(ProviderHealth(
            provider=name,
            status=status.state,
            last_latency_ms=int(provider.avg_latency_ms),
        ))

    return {"providers": [h.model_dump() for h in health], "total": len(health)}


@router.get("/traffic")
async def traffic_stats(request: Request, _=Depends(_check_admin_auth)):
    """Current traffic load, cache stats, and model distribution."""
    redis = get_redis(request)
    monitor = TrafficMonitor(redis)
    cache = ResponseCache(redis)

    rps = await monitor.get_current_rps()
    traffic_tier = await monitor.get_traffic_tier()
    cache_stats = await cache.get_stats()

    # Count requests per provider in last hour (from Redis)
    providers = list(get_all_providers().keys())

    return {
        "current_rps": round(rps, 2),
        "traffic_tier": traffic_tier,
        "cache": cache_stats,
        "active_providers": providers,
    }


@router.post("/cache/clear")
async def clear_cache(request: Request, _=Depends(_check_admin_auth)):
    """Clear the response cache. Use after bulk data updates."""
    redis = get_redis(request)
    cache = ResponseCache(redis)
    cleared = await cache.invalidate()
    return {"cleared_entries": cleared}


@router.post("/circuit/{provider}/reset")
async def reset_circuit(provider: str, request: Request, _=Depends(_check_admin_auth)):
    """Manually reset a circuit breaker (e.g. after confirming provider recovery)."""
    redis = get_redis(request)
    cb = CircuitBreaker(redis)
    await cb.record_success(provider)
    return {"message": f"Circuit for {provider} reset to CLOSED"}


@router.get("/providers")
async def list_providers(request: Request, _=Depends(_check_admin_auth)):
    """List all configured providers and their supported models."""
    providers = get_all_providers()
    return {
        name: {"models": provider.supported_models, "avg_latency_ms": int(provider.avg_latency_ms)}
        for name, provider in providers.items()
    }


