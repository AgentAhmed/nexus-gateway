"""
Anthropic Provider — Claude models.
KEY DIFFERENCE FROM OPENAI: system prompt is a separate top-level field,
not part of the messages array. This is a common integration gotcha.
Also uses different streaming event format.
"""
import httpx
import json
import time
import uuid
from typing import AsyncGenerator
from app.providers.base import BaseProvider
from app.models import GatewayRequest, GatewayResponse, Choice, Message, TokenUsage, ChoiceDelta
from app.config import calculate_cost

ANTHROPIC_API_BASE = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"


class AnthropicProvider(BaseProvider):

    @property
    def name(self) -> str:
        return "anthropic"

    @property
    def supported_models(self) -> list[str]:
        return [
            "claude-3-5-sonnet-20241022",
            "claude-3-5-haiku-20241022",
            "claude-3-opus-20240229",
            "claude-3-sonnet-20240229",
            "claude-3-haiku-20240307",
        ]

    def _build_payload(self, request: GatewayRequest) -> dict:
        """
        Translate canonical OpenAI format → Anthropic format.
        
        Key differences:
        1. system prompt extracted from messages → top-level 'system' field
        2. max_tokens is REQUIRED by Anthropic (we default to 1024)
        3. model names are different strings
        4. tool format is slightly different
        """
        system_prompt, messages = self._extract_system_prompt(request)

        payload = {
            "model": request.model,
            "messages": [
                {"role": m.role, "content": m.content}
                for m in messages
            ],
            "max_tokens": request.max_tokens or 1024,  # Anthropic requires max_tokens
            "temperature": min(request.temperature, 1.0),  # Anthropic max is 1.0
            "stream": request.stream,
        }

        if system_prompt:
            payload["system"] = system_prompt

        if request.tools:
            payload["tools"] = [
                {
                    "name": t.function.name,
                    "description": t.function.description,
                    "input_schema": t.function.parameters,
                }
                for t in request.tools
            ]

        return payload

    async def complete(self, request: GatewayRequest) -> GatewayResponse:
        start = time.monotonic()

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{ANTHROPIC_API_BASE}/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": ANTHROPIC_VERSION,
                    "Content-Type": "application/json",
                },
                json=self._build_payload(request),
            )
            resp.raise_for_status()
            data = resp.json()

        latency_ms = int((time.monotonic() - start) * 1000)
        self.update_latency(latency_ms)

        # Anthropic response → canonical format
        usage = data.get("usage", {})
        prompt_tokens = usage.get("input_tokens", 0)
        completion_tokens = usage.get("output_tokens", 0)
        model_used = data.get("model", request.model)

        # Extract text content from Anthropic's content blocks
        content_text = ""
        for block in data.get("content", []):
            if block.get("type") == "text":
                content_text += block.get("text", "")

        return GatewayResponse(
            id=data.get("id", f"msg-{uuid.uuid4().hex[:8]}"),
            model=model_used,
            choices=[
                Choice(
                    index=0,
                    message=Message(role="assistant", content=content_text),
                    finish_reason=data.get("stop_reason", "stop"),
                )
            ],
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
            provider_used="anthropic",
            cost_usd=calculate_cost("anthropic", model_used, prompt_tokens, completion_tokens),
            latency_ms=latency_ms,
        )

    async def stream(self, request: GatewayRequest) -> AsyncGenerator[str, None]:
        """
        Anthropic uses a different streaming format (event-based SSE).
        We translate it to OpenAI SSE format for the client.
        """
        stream_request = request.model_copy(update={"stream": True})
        response_id = f"chatcmpl-{uuid.uuid4().hex[:8]}"
        model = request.model

        async with httpx.AsyncClient(timeout=120) as client:
            async with client.stream(
                "POST",
                f"{ANTHROPIC_API_BASE}/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": ANTHROPIC_VERSION,
                },
                json=self._build_payload(stream_request),
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    raw = line[6:]
                    if not raw.strip():
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    # Translate Anthropic event → OpenAI SSE format
                    event_type = event.get("type")

                    if event_type == "content_block_delta":
                        delta_text = event.get("delta", {}).get("text", "")
                        if delta_text:
                            chunk = {
                                "id": response_id,
                                "object": "chat.completion.chunk",
                                "model": model,
                                "choices": [{
                                    "index": 0,
                                    "delta": {"content": delta_text},
                                    "finish_reason": None,
                                }]
                            }
                            yield f"data: {json.dumps(chunk)}\n\n"

                    elif event_type == "message_stop":
                        chunk = {
                            "id": response_id,
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
                        }
                        yield f"data: {json.dumps(chunk)}\n\n"
                        yield "data: [DONE]\n\n"
                        break

    async def health_check(self) -> bool:
        try:
            # Anthropic doesn't have a /models endpoint, so we do a minimal message call
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.post(
                    f"{ANTHROPIC_API_BASE}/messages",
                    headers={
                        "x-api-key": self.api_key,
                        "anthropic-version": ANTHROPIC_VERSION,
                    },
                    json={
                        "model": "claude-3-haiku-20240307",
                        "max_tokens": 1,
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                return resp.status_code in (200, 400)  # 400 is ok — means API is up
        except Exception:
            return False
