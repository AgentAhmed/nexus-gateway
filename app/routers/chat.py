"""
Chat Router — The primary /v1/chat/completions endpoint.
OpenAI-compatible so any client that works with OpenAI works with NexusAI Gateway.
"""
import json
import time
from typing import Optional
from fastapi import APIRouter, Depends, Request, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.security.api_key import APIKeyHeader
import redis.asyncio as aioredis

from app.models import GatewayRequest, GatewayResponse, APIKeyInfo, AgentPipelineRequest
from app.routing.router import SmartRouter
from app.routing.circuit_breaker import CircuitBreaker
from app.middleware.rate_limiter import RateLimiter
from app.middleware.auth import AuthMiddleware
from app.cache.redis_cache import ResponseCache
from app.agents.orchestrator import AgentOrchestrator

router = APIRouter()
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def get_redis(request: Request) -> aioredis.Redis:
    return request.app.state.redis


async def get_api_key_info(
    request: Request,
    api_key: Optional[str] = Depends(api_key_header),
) -> APIKeyInfo:
    redis = get_redis(request)
    auth = AuthMiddleware(redis)
    return await auth.validate_key(api_key)


@router.post("/v1/chat/completions")
async def chat_completions(
    gateway_request: GatewayRequest,
    request: Request,
    api_key_info: APIKeyInfo = Depends(get_api_key_info),
):
    """
    Unified chat completions endpoint.
    Compatible with any OpenAI client — just change the base_url.

    Headers:
      X-API-Key:        Your gateway API key
      X-Strategy:       cost_optimized | latency_optimized | quality_first (optional)
      X-Force-Provider: groq | openai | anthropic (optional override)
    """
    redis = get_redis(request)
    rate_limiter = RateLimiter(redis)
    cache = ResponseCache(redis)
    smart_router = SmartRouter(redis)
    circuit_breaker = CircuitBreaker(redis)

    # Allow strategy override via header
    strategy_header = request.headers.get("X-Strategy")
    if strategy_header:
        from app.models import RoutingStrategy
        try:
            gateway_request = gateway_request.model_copy(
                update={"strategy": RoutingStrategy(strategy_header)}
            )
        except ValueError:
            pass  # Ignore invalid strategy header

    force_provider_header = request.headers.get("X-Force-Provider")
    if force_provider_header:
        gateway_request = gateway_request.model_copy(
            update={"force_provider": force_provider_header}
        )

    # 1. Rate limit check (pre-request)
    await rate_limiter.check_and_increment(api_key_info, estimated_tokens=500)

    # 2. Cache check
    if not gateway_request.stream:
        cached = await cache.get(gateway_request)
        if cached:
            return _add_gateway_headers(cached, request)

    # 3. Select provider via smart routing
    try:
        provider, model = await smart_router.select(gateway_request, api_key_info)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail={"error": "no_healthy_provider", "message": str(e)})

    # Inject the resolved model into the request
    routed_request = gateway_request.model_copy(update={"model": model})
    routed_request.routing_strategy = gateway_request.strategy.value if hasattr(routed_request, 'routing_strategy') else None

    # 4. Execute request
    if gateway_request.stream:
        return await _handle_streaming(routed_request, provider, circuit_breaker, rate_limiter, api_key_info)

    return await _handle_non_streaming(
        routed_request, provider, circuit_breaker,
        rate_limiter, cache, api_key_info, request
    )


async def _handle_non_streaming(routed_request, provider, circuit_breaker, rate_limiter, cache, api_key_info, http_request):
    start = time.monotonic()
    try:
        response = await provider.complete(routed_request)
        await circuit_breaker.record_success(provider.name)
    except Exception as e:
        await circuit_breaker.record_failure(provider.name)
        # Try to find a fallback provider
        raise HTTPException(
            status_code=502,
            detail={
                "error": "provider_error",
                "provider": provider.name,
                "message": str(e),
                "suggestion": "Try again — failover will route to next healthy provider.",
            }
        )

    # Record actual usage
    actual_tokens = response.usage.total_tokens if response.usage else 500
    await rate_limiter.record_usage(api_key_info, actual_tokens, response.cost_usd)

    # Cache the response
    await cache.set(routed_request, response)

    return _add_gateway_headers(response, http_request)


async def _handle_streaming(routed_request, provider, circuit_breaker, rate_limiter, api_key_info):
    async def event_stream():
        try:
            async for chunk in provider.stream(routed_request):
                yield chunk
            await circuit_breaker.record_success(provider.name)
            # For streaming, we estimate token usage (can't know exact until done)
            await rate_limiter.record_usage(api_key_info, 500, 0.001)
        except Exception as e:
            await circuit_breaker.record_failure(provider.name)
            error_chunk = json.dumps({"error": {"message": str(e), "type": "stream_error"}})
            yield f"data: {error_chunk}\n\n"
            yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "X-Provider-Used": provider.name,
            "X-Model-Used": routed_request.model,
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


def _add_gateway_headers(response: GatewayResponse, request: Request):
    """Add gateway metadata as response headers for observability."""
    from fastapi.responses import JSONResponse
    return JSONResponse(
        content=response.model_dump(),
        headers={
            "X-Provider-Used": response.provider_used or "unknown",
            "X-Cache-Hit": str(response.cache_hit).lower(),
            "X-Cost-USD": str(response.cost_usd),
            "X-Latency-Ms": str(response.latency_ms),
        }
    )


@router.post("/v1/agents/run")
async def run_agent_pipeline(
    pipeline_request: AgentPipelineRequest,
    request: Request,
    api_key_info: APIKeyInfo = Depends(get_api_key_info),
):
    """
    Run a multi-agent pipeline.
    Supports sequential, parallel, and debate modes.
    """
    redis = get_redis(request)
    orchestrator = AgentOrchestrator(redis)
    rate_limiter = RateLimiter(redis)

    await rate_limiter.check_and_increment(api_key_info, estimated_tokens=2000)

    try:
        result = await orchestrator.run(pipeline_request, api_key_info)
    except Exception as e:
        raise HTTPException(status_code=500, detail={"error": "agent_pipeline_failed", "message": str(e)})

    await rate_limiter.record_usage(api_key_info, result.total_tokens, result.total_cost_usd)
    return result


@router.get("/v1/usage")
async def get_usage(
    request: Request,
    api_key_info: APIKeyInfo = Depends(get_api_key_info),
):
    """Get current rate limit usage for your API key."""
    redis = get_redis(request)
    rate_limiter = RateLimiter(redis)
    return await rate_limiter.get_current_usage(api_key_info)
