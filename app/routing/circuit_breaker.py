"""
Circuit Breaker — Prevents cascading failures when a provider degrades.

States:
  CLOSED   → Normal. Requests go through.
  OPEN     → Provider is down. Skip instantly, fail fast.
  HALF-OPEN → Timeout elapsed. Send one probe request.
              If success → CLOSED. If fail → OPEN again.

All state lives in Redis so multiple gateway instances share the same view.
"""
import json
import time
from enum import Enum
from dataclasses import dataclass
from typing import Optional
import redis.asyncio as aioredis

from app.models import CircuitState
from app.config import get_settings


@dataclass
class CircuitStatus:
    state: CircuitState
    failure_count: int
    last_failure_time: Optional[float]
    last_success_time: Optional[float]


class CircuitBreaker:
    """
    One instance manages circuit state for ALL providers.
    State is stored in Redis so it's shared across gateway instances.
    """

    def __init__(self, redis_client: aioredis.Redis):
        self.redis = redis_client
        s = get_settings()
        self.failure_threshold = s.cb_failure_threshold
        self.window_seconds = s.cb_window_seconds
        self.recovery_timeout = s.cb_recovery_timeout

    def _state_key(self, provider: str) -> str:
        return f"circuit:{provider}:state"

    def _failures_key(self, provider: str) -> str:
        return f"circuit:{provider}:failures"

    async def get_status(self, provider: str) -> CircuitStatus:
        state_raw = await self.redis.get(self._state_key(provider))
        if state_raw is None:
            return CircuitStatus(
                state=CircuitState.CLOSED,
                failure_count=0,
                last_failure_time=None,
                last_success_time=None,
            )
        data = json.loads(state_raw)
        return CircuitStatus(
            state=CircuitState(data["state"]),
            failure_count=data.get("failure_count", 0),
            last_failure_time=data.get("last_failure_time"),
            last_success_time=data.get("last_success_time"),
        )

    async def is_available(self, provider: str) -> bool:
        """Returns True if requests should be sent to this provider."""
        status = await self.get_status(provider)

        if status.state == CircuitState.CLOSED:
            return True

        if status.state == CircuitState.OPEN:
            # Check if recovery timeout has elapsed → move to HALF_OPEN
            if status.last_failure_time and \
               time.time() - status.last_failure_time > self.recovery_timeout:
                await self._set_half_open(provider)
                return True  # Allow the one probe request
            return False

        if status.state == CircuitState.HALF_OPEN:
            # Only allow one probe at a time — subsequent requests are blocked
            # (In production, use a Redis lock here for true single-probe guarantee)
            return True

        return False

    async def record_success(self, provider: str) -> None:
        """Called after a successful provider response."""
        status = await self.get_status(provider)

        if status.state in (CircuitState.HALF_OPEN, CircuitState.OPEN):
            # Recovery confirmed — close the circuit
            await self._set_closed(provider)
        else:
            # Just update last success timestamp
            await self._update_state(provider, CircuitState.CLOSED,
                                     failure_count=0,
                                     last_success_time=time.time())

    async def record_failure(self, provider: str) -> None:
        """Called after a provider error (5xx, timeout, connection refused)."""
        # Increment failure counter with sliding window TTL
        failures_key = self._failures_key(provider)
        failure_count = await self.redis.incr(failures_key)
        await self.redis.expire(failures_key, self.window_seconds)

        status = await self.get_status(provider)

        if failure_count >= self.failure_threshold:
            if status.state != CircuitState.OPEN:
                await self._set_open(provider)
                print(f"🔴 Circuit OPENED for {provider} after {failure_count} failures")
        else:
            await self._update_state(
                provider,
                CircuitState.CLOSED,
                failure_count=failure_count,
                last_failure_time=time.time(),
            )

    async def _set_open(self, provider: str) -> None:
        await self._update_state(
            provider, CircuitState.OPEN,
            failure_count=self.failure_threshold,
            last_failure_time=time.time(),
        )

    async def _set_half_open(self, provider: str) -> None:
        status = await self.get_status(provider)
        await self._update_state(
            provider, CircuitState.HALF_OPEN,
            failure_count=status.failure_count,
            last_failure_time=status.last_failure_time,
        )
        print(f"🟡 Circuit HALF-OPEN for {provider}, probing...")

    async def _set_closed(self, provider: str) -> None:
        await self._update_state(
            provider, CircuitState.CLOSED,
            failure_count=0,
            last_success_time=time.time(),
        )
        await self.redis.delete(self._failures_key(provider))
        print(f"🟢 Circuit CLOSED for {provider}, recovered")

    async def _update_state(self, provider: str, state: CircuitState, **kwargs) -> None:
        current = await self.get_status(provider)
        data = {
            "state": state.value,
            "failure_count": kwargs.get("failure_count", current.failure_count),
            "last_failure_time": kwargs.get("last_failure_time", current.last_failure_time),
            "last_success_time": kwargs.get("last_success_time", current.last_success_time),
        }
        await self.redis.set(
            self._state_key(provider),
            json.dumps(data),
            ex=86400,  # 24h TTL — auto-clean stale state
        )

    async def get_all_statuses(self) -> dict[str, CircuitStatus]:
        """Get circuit state for all known providers."""
        from app.providers.registry import get_available_providers
        return {
            p: await self.get_status(p)
            for p in get_available_providers()
        }
