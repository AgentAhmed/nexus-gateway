"""
Rate Limiter — Token bucket algorithm using Redis.

Why token bucket over request counting:
  One LLM request = anywhere from 10 to 100,000 tokens.
  Request-count limits are too crude. Token-count limits are fair.

Limits enforced:
  - RPM  (requests per minute) — prevents abuse of short requests
  - TPM  (tokens per minute)   — the main cost control
  - Daily budget (USD)         — hard financial guardrail

All counters stored in Redis with minute-window TTL.
"""
import time
import json
from fastapi import HTTPException
import redis.asyncio as aioredis

from app.models import APIKeyInfo, UserTier
from app.config import get_settings, calculate_cost


class RateLimiter:

    def __init__(self, redis_client: aioredis.Redis):
        self.redis = redis_client
        self.s = get_settings()

    def _limits_for_tier(self, tier: UserTier) -> dict:
        if tier == UserTier.FREE:
            return {
                "rpm": self.s.free_rpm,
                "tpm": self.s.free_tpm,
                "daily_budget": self.s.free_daily_budget,
            }
        elif tier == UserTier.PREMIUM:
            return {
                "rpm": self.s.premium_rpm,
                "tpm": self.s.premium_tpm,
                "daily_budget": self.s.premium_daily_budget,
            }
        else:  # enterprise
            return {
                "rpm": self.s.enterprise_rpm,   # 0 = unlimited
                "tpm": self.s.enterprise_tpm,
                "daily_budget": self.s.enterprise_daily_budget,
            }

    async def check_and_increment(
        self,
        api_key_info: APIKeyInfo,
        estimated_tokens: int = 500,
    ) -> None:
        """
        Check limits BEFORE sending request.
        Raises HTTPException(429) if any limit exceeded.
        Also checks daily budget.
        """
        limits = self._limits_for_tier(api_key_info.tier)
        key = api_key_info.key
        minute_window = int(time.time() // 60)

        # 1. Check RPM
        if limits["rpm"] > 0:
            rpm_key = f"rl:rpm:{key}:{minute_window}"
            current_rpm = await self.redis.incr(rpm_key)
            await self.redis.expire(rpm_key, 70)  # slightly over 60s to be safe

            if current_rpm > limits["rpm"]:
                retry_after = 60 - (int(time.time()) % 60)
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error": "rate_limit_exceeded",
                        "limit_type": "requests_per_minute",
                        "current": current_rpm,
                        "limit": limits["rpm"],
                        "retry_after_seconds": retry_after,
                        "upgrade_message": "Upgrade to Premium for higher limits." if api_key_info.tier == UserTier.FREE else None,
                    }
                )

        # 2. Check TPM (using estimated tokens for pre-check)
        if limits["tpm"] > 0:
            tpm_key = f"rl:tpm:{key}:{minute_window}"
            current_tpm = int(await self.redis.get(tpm_key) or 0)

            if current_tpm + estimated_tokens > limits["tpm"]:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error": "rate_limit_exceeded",
                        "limit_type": "tokens_per_minute",
                        "current_tokens": current_tpm,
                        "limit": limits["tpm"],
                        "retry_after_seconds": 60 - (int(time.time()) % 60),
                    }
                )

        # 3. Check daily budget
        if limits["daily_budget"] > 0:
            today = time.strftime("%Y-%m-%d")
            budget_key = f"rl:budget:{key}:{today}"
            spent = float(await self.redis.get(budget_key) or 0)

            if spent >= limits["daily_budget"]:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "error": "daily_budget_exceeded",
                        "spent_usd": round(spent, 6),
                        "limit_usd": limits["daily_budget"],
                        "resets_at": "midnight UTC",
                        "upgrade_message": "Upgrade your plan for a higher daily budget." if api_key_info.tier == UserTier.FREE else None,
                    }
                )

    async def record_usage(
        self,
        api_key_info: APIKeyInfo,
        actual_tokens: int,
        cost_usd: float,
    ) -> None:
        """
        Called AFTER a successful response to record actual usage.
        Updates TPM counter and daily budget.
        """
        key = api_key_info.key
        minute_window = int(time.time() // 60)
        today = time.strftime("%Y-%m-%d")

        # Update TPM counter with actual token count
        tpm_key = f"rl:tpm:{key}:{minute_window}"
        await self.redis.incrby(tpm_key, actual_tokens)
        await self.redis.expire(tpm_key, 70)

        # Update daily spend
        budget_key = f"rl:budget:{key}:{today}"
        # INCRBYFLOAT supports decimals in Redis
        await self.redis.incrbyfloat(budget_key, cost_usd)
        await self.redis.expire(budget_key, 86400 * 2)  # 2 days TTL

    async def get_current_usage(self, api_key_info: APIKeyInfo) -> dict:
        """Return current usage stats for a key — useful for the client."""
        key = api_key_info.key
        minute_window = int(time.time() // 60)
        today = time.strftime("%Y-%m-%d")
        limits = self._limits_for_tier(api_key_info.tier)

        rpm_used = int(await self.redis.get(f"rl:rpm:{key}:{minute_window}") or 0)
        tpm_used = int(await self.redis.get(f"rl:tpm:{key}:{minute_window}") or 0)
        budget_spent = float(await self.redis.get(f"rl:budget:{key}:{today}") or 0)

        return {
            "rpm": {"used": rpm_used, "limit": limits["rpm"]},
            "tpm": {"used": tpm_used, "limit": limits["tpm"]},
            "daily_budget_usd": {
                "spent": round(budget_spent, 6),
                "limit": limits["daily_budget"],
            },
            "tier": api_key_info.tier,
        }
