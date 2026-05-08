# NexusAI Gateway — System Design Document

## Problem Statement

Every company building AI products faces the same hidden infrastructure problem:

> "We started with OpenAI. Now we need Anthropic for some tasks, Groq for speed-sensitive workloads, and a free tier for users who won't pay. Our API keys are scattered across 6 services, we have no idea what anything costs, and when OpenAI had an outage last Tuesday we went fully down for 3 hours."

This is **not** an AI problem. It's an infrastructure problem. The solution is an LLM Gateway — a single intelligent proxy layer that sits between your application and every LLM provider in the world.

**NexusAI Gateway** is a production-grade implementation of that layer.

---

## What This Solves (Business Requirements)

| Problem | Solution |
|---|---|
| OpenAI outage = total downtime | Automatic failover across providers |
| No idea what AI costs per user | Per-request cost tracking in Postgres |
| Free users abusing paid APIs | Tier-based routing: free users → free models |
| Latency spikes under load | Traffic-adaptive model switching |
| 6 different provider SDKs in codebase | Single unified `/v1/chat/completions` API |
| Provider API keys exposed in apps | Keys only exist in gateway, apps use gateway keys |
| Paying for redundant identical requests | Semantic + exact response caching |

---

## Architecture Overview

```
                    ┌──────────────────────────────────────────────┐
                    │              NexusAI Gateway                  │
                    │                                              │
Client App ────────►│  Auth → Rate Limiter → Cache Check          │
                    │              │                               │
                    │     Smart Routing Engine                     │
                    │    ┌─────────────────────────┐              │
                    │    │  Traffic Monitor         │              │
                    │    │  Cost Optimizer          │              │
                    │    │  Circuit Breaker         │              │
                    │    │  Tier Selector           │              │
                    │    └───────────┬─────────────┘              │
                    │                │                              │
                    │    Provider Registry                         │
                    └────────────────┼─────────────────────────────┘
                                     │
               ┌─────────┬──────────┬┴─────────┬──────────┐
               ▼         ▼          ▼           ▼          ▼
            Groq      OpenAI    Anthropic    Gemini    Together AI
          (Free/Fast) (Premium)  (Premium)  (Balanced)  (Cheap OSS)
```

**Infrastructure Layer:**
```
┌─────────────────────────────────────────────────────┐
│  Redis                     Postgres                  │
│  ├── Response Cache        ├── request_logs          │
│  ├── Rate limit counters   ├── api_keys              │
│  ├── Circuit breaker state ├── cost_budgets          │
│  ├── Traffic metrics       └── provider_health       │
│  └── Session store                                   │
└─────────────────────────────────────────────────────┘
```

---

## Core Design Decisions

### 1. The Adapter Pattern for Provider Unification

Every LLM provider has a slightly different API. Rather than handling this in business logic, each provider gets an **Adapter** class that translates to/from a canonical internal format (OpenAI-compatible, the de facto industry standard).

```
Your App → [Canonical Request] → Gateway → [Provider Format] → OpenAI/Claude/Groq
                                         ← [Canonical Response] ←
```

Adding a new provider = one new file, zero changes to gateway logic.

**Provider quirks handled:**
- Anthropic: `system` prompt is a separate field, not part of `messages`
- Groq: OpenAI-compatible but with different model names and rate limits
- Gemini: Uses `contents` array with `parts`, completely different structure
- Together AI: OpenAI-compatible, different model string format

### 2. Traffic-Adaptive Model Switching

This is the core "smart" behavior — the gateway observes real-time traffic load and adjusts model routing accordingly:

```
Traffic Load    │  Free Tier Users   │  Premium Users
────────────────┼────────────────────┼──────────────────────────
Low  (<2 RPS)   │  Groq Llama-3.1    │  GPT-4o / Claude-3.5
Medium (2-8)    │  Groq Llama-3.1    │  GPT-4o-mini / Claude Haiku
High  (>8 RPS)  │  Groq Llama-3.1    │  Groq Llama-3.1 (fallback)
Critical (>15)  │  Queue / Reject    │  Groq with queue
```

**Why:** At high traffic, even premium users get routed to Groq (fastest inference, often faster than OpenAI) to maintain SLA. This is what real platforms do — Perplexity, for instance, dynamically routes based on load.

Traffic is measured via a **Redis sliding window** — count requests in the last 60 seconds, divide by 60 = RPS.

### 3. Circuit Breaker Pattern

Prevents cascading failures when a provider degrades or goes down.

```
States:
  CLOSED ──(N failures in M seconds)──► OPEN ──(timeout)──► HALF-OPEN
    ▲                                                              │
    └───────────────(success)─────────────────────────────────────┘

CLOSED:     Normal operation, requests go through
OPEN:       Provider is skipped, instant failover to next
HALF-OPEN:  Send 1 probe request, if success → CLOSED, if fail → OPEN
```

State is stored in Redis so all gateway instances share the same circuit state.

### 4. Multi-Level Caching

```
Request comes in
       │
       ▼
[Exact Cache Check] ─ HIT ──► Return immediately (0ms, $0 cost)
       │ MISS
       ▼
[Semantic Cache Check] ─ HIT ──► Return similar cached response (0ms, ~$0)
       │ MISS
       ▼
[Provider API Call] ──► Store in both caches ──► Return
```

**Exact cache:** SHA256(model + messages + temperature) → Redis → response JSON. TTL: 1 hour.

**Semantic cache:** Embed query → find nearest cached query (cosine sim > 0.95) → return cached response. More aggressive cost savings, slight quality trade-off.

### 5. Token Bucket Rate Limiting

More appropriate than request-count for LLMs because one request can be 10 tokens or 100k tokens.

```
Free Tier:    10 RPM  / 10,000 TPM  / $0.10 daily budget
Premium Tier: 100 RPM / 500,000 TPM / $10.00 daily budget
Enterprise:   Unlimited RPM / Custom TPM / Custom budget
```

Redis stores: `ratelimit:{api_key}:{minute_window}` → token count with TTL.

### 6. Cost Tracking and Budget Enforcement

Every request is logged with:
- Provider used, model used
- Prompt tokens, completion tokens
- Calculated cost (using provider pricing table)
- Latency
- Cache hit/miss
- User tier, API key

When daily budget is exceeded:
- Free users → 429 with "Upgrade to continue"
- Premium users → alert + throttle (never hard block)

### 7. Agent Swarm Architecture

The gateway exposes an `/agents/run` endpoint that orchestrates multi-agent workflows:

```
AgentOrchestrator
       │
       ├── Agent A (Researcher)  ──► Tool: web_search
       │         │
       │         ▼ (output)
       ├── Agent B (Analyst)     ──► Tool: code_executor
       │         │
       │         ▼ (output)
       └── Agent C (Writer)      ──► Tool: none (pure generation)
                 │
                 ▼
           Final Response
```

Each agent is backed by an LLM call through the gateway (so all caching, routing, and cost tracking applies to agent calls too).

**Swarm patterns supported:**
- **Sequential:** Output of each agent feeds the next
- **Parallel:** Agents run concurrently, results aggregated
- **Conditional:** Routing based on previous agent's output
- **Debate:** Multiple agents generate responses, a judge agent picks the best

---

## API Reference

### Unified Chat Endpoint
```
POST /v1/chat/completions
Headers:
  X-API-Key: your_gateway_key
  X-Strategy: cost_optimized | latency_optimized | quality_first (optional)
  X-Force-Provider: groq | openai | anthropic (optional override)

Body: (OpenAI-compatible)
{
  "model": "auto",          // or specific: "gpt-4o", "claude-3-5-sonnet", "llama-3.1-70b"
  "messages": [...],
  "stream": true,
  "max_tokens": 1000,
  "temperature": 0.7
}
```

When `model: "auto"`, the Smart Routing Engine selects the optimal provider based on your tier, current traffic, and active strategy.

### Agent Endpoint
```
POST /v1/agents/run
{
  "pipeline": [
    {"role": "researcher", "task": "Find recent papers on RAG evaluation"},
    {"role": "summarizer", "task": "Summarize key findings from researcher output"},
    {"role": "writer", "task": "Write a 300-word blog post from summarizer output"}
  ],
  "mode": "sequential",     // sequential | parallel | debate
  "max_tokens_per_agent": 500
}
```

### Admin Endpoints
```
GET  /admin/health              - Provider health status + circuit breaker states
GET  /admin/traffic             - Current RPS, model distribution, cache hit rate
GET  /admin/costs?period=today  - Cost breakdown by provider, model, user tier
POST /admin/keys                - Create new API key with tier and budget
```

---

## Scalability Design

### Horizontal Scaling
The gateway is stateless — all state lives in Redis and Postgres. Run as many instances as needed behind a load balancer.

```
Load Balancer (nginx / AWS ALB)
       │
       ├── Gateway Instance 1
       ├── Gateway Instance 2
       └── Gateway Instance 3
              │
         Redis Cluster (shared state)
         Postgres (shared logs)
```

### What Happens Under Different Traffic Conditions

**Steady state (< 2 RPS):**
- Premium users get GPT-4o or Claude 3.5 Sonnet
- Cache warms up naturally
- Full observability, cost tracking active

**Traffic surge (2-8 RPS):**
- Smart router automatically downgrades to faster/cheaper models
- Cache becomes critical — hit rate should be 30-40%+ for common queries
- Rate limiter starts throttling free users

**Traffic spike (> 8 RPS):**
- Route all users to Groq (fastest: ~300ms vs OpenAI's ~800ms)
- Queue non-streaming requests
- Circuit breakers pre-warm — if any provider degrades, already have fallback

**Provider outage:**
- Circuit breaker opens instantly (after 5 failures)
- All traffic reroutes to next healthy provider
- Ops alert triggered
- Estimated recovery: < 200ms added latency during failover

---

## Technology Choices and Why

| Component | Choice | Why |
|---|---|---|
| Web framework | FastAPI | Native async, Pydantic validation, auto OpenAPI docs |
| Cache | Redis | Sub-millisecond, native TTL, sliding window support |
| Database | Postgres + asyncpg | ACID for cost/billing data, async driver |
| Provider SDK | httpx (async) | Direct HTTP, no vendor SDK lock-in |
| Streaming | Server-Sent Events | Standard, works everywhere, no WebSocket overhead |
| Containerization | Docker + compose | Reproducible environments |

---

## What Separates This From Naive Implementations

Most developers just call `openai.chat.completions.create()` directly. Here's what they're missing:

1. **No resilience** — one provider outage = total failure
2. **No cost visibility** — "why is my OpenAI bill $800 this month?"
3. **No optimization** — paying for GPT-4o on every request including simple ones
4. **No caching** — paying to answer the same question 1000 times
5. **No rate control** — one power user can exhaust your monthly quota
6. **No provider abstraction** — switching providers requires rewriting application code
7. **No traffic adaptation** — same routing strategy at 1 RPS and 100 RPS

NexusAI Gateway solves all 7. This is what LiteLLM, Portkey, and Kong AI Gateway charge for.
