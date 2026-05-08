# NexusAI Gateway 🚀

A production-grade LLM Gateway — your single intelligent proxy for every AI provider.
OpenAI-compatible API with smart routing, failover, caching, rate limiting, and agent orchestration.

## Why This Exists

Every company building with LLMs hits the same wall:
- OpenAI outage → total downtime
- No cost visibility per user/team
- Free users abusing paid APIs
- Switching providers requires rewriting code
- Identical requests are re-paid, over and over

NexusAI Gateway solves all of this in one layer.

---

## Quickstart (5 minutes)

**Minimum setup: just Groq (free)**

```bash
# 1. Clone and setup
git clone <your-repo>
cd nexus-gateway
cp .env.example .env

# 2. Add your Groq key (free at console.groq.com)
echo "GROQ_API_KEY=your_key_here" >> .env

# 3. Start everything
docker compose up

# Gateway is now running at http://localhost:8000
# Docs at http://localhost:8000/docs
```

**Test it:**
```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "X-API-Key: nexus-free-demo" \
  -d '{
    "model": "auto",
    "messages": [{"role": "user", "content": "Hello! Which model am I talking to?"}]
  }'
```

---

## Usage

### Drop-in OpenAI replacement

```python
from openai import OpenAI

# Just change the base_url — everything else stays the same
client = OpenAI(
    api_key="nexus-premium-demo",
    base_url="http://localhost:8000/v1",
)

response = client.chat.completions.create(
    model="auto",          # Gateway picks the best model for your tier
    messages=[{"role": "user", "content": "Explain async Python in 2 sentences."}]
)
print(response.choices[0].message.content)
```

### Force a specific provider

```python
response = client.chat.completions.create(
    model="llama-3.1-70b-versatile",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers={"X-Force-Provider": "groq"}
)
```

### Use routing strategies

```python
# Cost-optimized: use cheapest healthy provider
response = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Summarize this..."}],
    extra_headers={"X-Strategy": "cost_optimized"}
)

# Latency-optimized: use fastest provider (usually Groq)
response = client.chat.completions.create(
    model="auto",
    messages=[...],
    extra_headers={"X-Strategy": "latency_optimized"}
)
```

### Streaming

```python
stream = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Write a short poem."}],
    stream=True,
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="")
```

### Agent Pipelines

```python
import httpx

# Sequential: researcher → analyst → writer
response = httpx.post(
    "http://localhost:8000/v1/agents/run",
    headers={"X-API-Key": "nexus-premium-demo"},
    json={
        "agents": [
            {
                "role": "researcher",
                "task": "Find key facts about transformer architecture",
                "model": "auto",
                "max_tokens": 500
            },
            {
                "role": "analyst",
                "task": "Identify the 3 most important innovations",
                "model": "auto",
                "max_tokens": 300
            },
            {
                "role": "writer",
                "task": "Write a 200-word blog intro from these insights",
                "model": "auto",
                "max_tokens": 300
            }
        ],
        "mode": "sequential",
        "context": "Target audience: software engineers new to ML"
    }
)
print(response.json()["final_output"])
```

```python
# Debate: multiple agents compete, judge picks best
response = httpx.post(
    "http://localhost:8000/v1/agents/run",
    headers={"X-API-Key": "nexus-premium-demo"},
    json={
        "agents": [
            {"role": "custom", "name": "Agent A", "task": "Explain RAG", "model": "auto"},
            {"role": "custom", "name": "Agent B", "task": "Explain RAG", "model": "auto"},
            {"role": "judge", "task": "Pick the clearest explanation"}
        ],
        "mode": "debate",
        "context": "Explain RAG to a junior developer"
    }
)
```

---

## Demo API Keys (local dev)

| Key | Tier | RPM | TPM | Daily Budget |
|---|---|---|---|---|
| `nexus-free-demo` | Free | 10 | 10,000 | $0.10 |
| `nexus-premium-demo` | Premium | 100 | 500,000 | $10.00 |
| `nexus-enterprise-demo` | Enterprise | Unlimited | Unlimited | Unlimited |

---

## How Smart Routing Works

```
Request arrives
    │
    ├─ Cache hit? ──────────────────────────────► Return instantly (free)
    │
    ├─ Measure traffic load (Redis sliding window)
    │   low (<2 RPS) → medium (2-8) → high (8-15) → critical (>15)
    │
    ├─ Get user tier (free / premium / enterprise)
    │
    ├─ Apply routing strategy:
    │   auto         → quality at low traffic, latency at high traffic
    │   cost_optimized → cheapest healthy provider
    │   latency_optimized → fastest (usually Groq ~300ms)
    │   quality_first → best model regardless of cost
    │
    ├─ Filter by circuit breaker state (skip OPEN providers)
    │
    └─ Execute on first available provider
```

**Traffic-Adaptive Model Switching:**

| Traffic | Free Users | Premium Users |
|---|---|---|
| Low (<2 RPS) | Groq Llama-3.1-70b | GPT-4o / Claude-3.5-Sonnet |
| Medium (2-8) | Groq Llama-3.1-70b | GPT-4o-mini / Claude Haiku |
| High (>8) | Groq Llama-3.1-8b | Groq Llama-3.1-70b |
| Critical (>15) | Queue / Throttle | Groq (fastest) |

---

## Admin API

```bash
# Provider health + circuit breaker states
curl http://localhost:8000/admin/health \
  -H "X-Admin-Secret: change-me"

# Traffic stats + cache hit rate
curl http://localhost:8000/admin/traffic \
  -H "X-Admin-Secret: change-me"

# Clear response cache
curl -X POST http://localhost:8000/admin/cache/clear \
  -H "X-Admin-Secret: change-me"

# Manually reset a circuit breaker
curl -X POST http://localhost:8000/admin/circuit/openai/reset \
  -H "X-Admin-Secret: change-me"
```

---

## Project Structure

```
nexus-gateway/
├── app/
│   ├── main.py                    # FastAPI app, startup/shutdown
│   ├── config.py                  # Settings, pricing table, tier preferences
│   ├── models.py                  # Pydantic schemas (canonical format)
│   ├── providers/
│   │   ├── base.py                # Abstract provider interface
│   │   ├── openai_provider.py     # OpenAI adapter
│   │   ├── anthropic_provider.py  # Anthropic adapter (different format!)
│   │   ├── groq_provider.py       # Groq adapter (fast, free tier)
│   │   └── registry.py            # Provider registry
│   ├── routing/
│   │   ├── router.py              # Smart routing engine ← start here
│   │   └── circuit_breaker.py     # Redis-backed circuit breaker
│   ├── middleware/
│   │   ├── auth.py                # API key validation
│   │   └── rate_limiter.py        # Token bucket rate limiting
│   ├── cache/
│   │   └── redis_cache.py         # Exact + semantic caching
│   ├── agents/
│   │   └── orchestrator.py        # Multi-agent pipeline executor
│   └── routers/
│       ├── chat.py                # /v1/chat/completions endpoint
│       └── admin.py               # /admin/* endpoints
├── SYSTEM_DESIGN.md               # Architecture decisions + diagrams
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
└── .env.example
```

---

## Adding a New Provider

1. Create `app/providers/myprovider_provider.py`
2. Subclass `BaseProvider`
3. Implement `complete()`, `stream()`, `health_check()`
4. Add to `app/providers/registry.py`
5. Add pricing to `PROVIDER_PRICING` in `config.py`
6. Add to `TIER_MODEL_PREFERENCES`

**Zero changes to routing, caching, rate limiting, or any middleware.**

---

## Production Checklist

- [ ] Replace dev API keys in auth.py with Postgres lookup
- [ ] Change ADMIN_SECRET to a strong random string
- [ ] Set CORS origins to your specific domains
- [ ] Enable Redis persistence (appendonly yes — already in compose)
- [ ] Add Postgres backups for request logs
- [ ] Set up alerts on circuit breaker OPEN events
- [ ] Run multiple gateway instances behind a load balancer
- [ ] Enable semantic caching once you've validated quality
