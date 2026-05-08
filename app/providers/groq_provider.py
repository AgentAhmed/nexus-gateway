"""
Groq Provider — OpenAI-compatible API with extremely fast inference.
Key differentiator: ~10x faster than OpenAI due to custom LPU hardware.
Free tier available. Ideal for high-traffic fallback and free users.
"""
import httpx
import json
import time
import uuid
from typing import AsyncGenerator
from app.providers.base import BaseProvider
from app.models import GatewayRequest, GatewayResponse, Choice, Message, TokenUsage
from app.config import calculate_cost

GROQ_API_BASE = "https://api.groq.com/openai/v1"


class GroqProvider(BaseProvider):

    @property
    def name(self) -> str:
        return "groq"

    @property
    def supported_models(self) -> list[str]:
        return [
            "llama-3.1-70b-versatile",
            "llama-3.1-8b-instant",
            "mixtral-8x7b-32768",
            "gemma2-9b-it",
            "llama3-70b-8192",
        ]

    def _build_payload(self, request: GatewayRequest) -> dict:
        """Groq is OpenAI-compatible — minimal translation needed."""
        payload = {
            "model": request.model,
            "messages": [
                {"role": m.role, "content": m.content}
                for m in request.messages
            ],
            "temperature": request.temperature,
            "stream": request.stream,
        }
        if request.max_tokens:
            payload["max_tokens"] = request.max_tokens
        if request.tools:
            payload["tools"] = [t.model_dump() for t in request.tools]
        return payload

    async def complete(self, request: GatewayRequest) -> GatewayResponse:
        start = time.monotonic()

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{GROQ_API_BASE}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=self._build_payload(request),
            )
            resp.raise_for_status()
            data = resp.json()

        latency_ms = int((time.monotonic() - start) * 1000)
        self.update_latency(latency_ms)

        usage = data.get("usage", {})
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        model_used = data.get("model", request.model)

        return GatewayResponse(
            id=data.get("id", f"chatcmpl-{uuid.uuid4().hex[:8]}"),
            model=model_used,
            choices=[
                Choice(
                    index=c["index"],
                    message=Message(
                        role=c["message"]["role"],
                        content=c["message"]["content"] or "",
                    ),
                    finish_reason=c.get("finish_reason"),
                )
                for c in data["choices"]
            ],
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
            provider_used="groq",
            cost_usd=calculate_cost("groq", model_used, prompt_tokens, completion_tokens),
            latency_ms=latency_ms,
        )

    async def stream(self, request: GatewayRequest) -> AsyncGenerator[str, None]:
        stream_request = request.model_copy(update={"stream": True})

        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream(
                "POST",
                f"{GROQ_API_BASE}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=self._build_payload(stream_request),
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if line.startswith("data: "):
                        yield f"{line}\n\n"
                        if line == "data: [DONE]":
                            break

    async def health_check(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(
                    f"{GROQ_API_BASE}/models",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
                return resp.status_code == 200
        except Exception:
            return False
