"""
Auth Middleware — API key validation and tier resolution.

In production: keys are stored in Postgres with tier, budget, user info.
The gateway's own keys (X-API-Key header) are different from provider keys.
Your application gets a gateway key; provider keys never leave the gateway.
"""
import hashlib
import json
from typing import Optional
from fastapi import HTTPException, Security
from fastapi.security.api_key import APIKeyHeader
import redis.asyncio as aioredis

from app.models import APIKeyInfo, UserTier
from app.config import get_settings

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


class AuthMiddleware:

    def __init__(self, redis_client: aioredis.Redis):
        self.redis = redis_client
        self.s = get_settings()

    async def validate_key(self, api_key: Optional[str]) -> APIKeyInfo:
        """
        Validate API key and return key info including tier.
        Keys are stored in Redis (cache) backed by Postgres (source of truth).
        """
        if not api_key:
            raise HTTPException(
                status_code=401,
                detail={"error": "missing_api_key", "message": "Provide X-API-Key header"},
            )

        # Check Redis cache first (avoids DB hit on every request)
        cache_key = f"auth:key:{hashlib.sha256(api_key.encode()).hexdigest()}"
        cached = await self.redis.get(cache_key)

        if cached:
            data = json.loads(cached)
            if not data.get("is_active", True):
                raise HTTPException(status_code=401, detail={"error": "api_key_revoked"})
            return APIKeyInfo(**data)

        # Not in cache — check the hardcoded dev keys or Postgres
        # In production, replace this with a Postgres lookup
        key_info = self._get_dev_key(api_key)
        if key_info is None:
            raise HTTPException(
                status_code=401,
                detail={"error": "invalid_api_key", "message": "API key not found"},
            )

        # Cache for 5 minutes
        await self.redis.setex(cache_key, 300, json.dumps(key_info.model_dump()))
        return key_info

    def _get_dev_key(self, api_key: str) -> Optional[APIKeyInfo]:
        """
        Dev/demo keys — replace with Postgres lookup in production.
        
        Example keys for local testing:
          nexus-free-demo      → free tier
          nexus-premium-demo   → premium tier
          nexus-enterprise-demo → enterprise tier
        """
        dev_keys = {
            "nexus-free-demo": APIKeyInfo(
                key="nexus-free-demo",
                tier=UserTier.FREE,
                user_id="demo-free-user",
                name="Demo Free User",
                is_active=True,
            ),
            "nexus-premium-demo": APIKeyInfo(
                key="nexus-premium-demo",
                tier=UserTier.PREMIUM,
                user_id="demo-premium-user",
                name="Demo Premium User",
                is_active=True,
            ),
            "nexus-enterprise-demo": APIKeyInfo(
                key="nexus-enterprise-demo",
                tier=UserTier.ENTERPRISE,
                user_id="demo-enterprise-user",
                name="Demo Enterprise User",
                is_active=True,
            ),
        }
        return dev_keys.get(api_key)
