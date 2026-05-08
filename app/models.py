"""
Pydantic models — the canonical internal format for all requests and responses.
All provider adapters translate TO and FROM these models.
"""
from pydantic import BaseModel, Field
from typing import Optional, Literal, Any
from enum import Enum
import time


class UserTier(str, Enum):
    FREE = "free"
    PREMIUM = "premium"
    ENTERPRISE = "enterprise"


class RoutingStrategy(str, Enum):
    AUTO = "auto"                       # Smart routing (default)
    COST_OPTIMIZED = "cost_optimized"   # Cheapest provider that meets SLA
    LATENCY_OPTIMIZED = "latency_optimized"  # Fastest provider
    QUALITY_FIRST = "quality_first"     # Best model regardless of cost
    FORCE_FREE = "force_free"           # Only free/cheap providers


class CircuitState(str, Enum):
    CLOSED = "closed"       # Normal operation
    OPEN = "open"           # Provider is down, skip it
    HALF_OPEN = "half_open" # Probing if provider recovered


# ── Chat Message Models ──────────────────────────────────────────────

class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[dict]
    name: Optional[str] = None
    tool_call_id: Optional[str] = None


class ToolFunction(BaseModel):
    name: str
    description: str
    parameters: dict


class Tool(BaseModel):
    type: Literal["function"] = "function"
    function: ToolFunction


class GatewayRequest(BaseModel):
    """Canonical request — what your application sends to the gateway."""
    model: str = "auto"
    messages: list[Message]
    temperature: float = Field(0.7, ge=0.0, le=2.0)
    max_tokens: Optional[int] = Field(None, ge=1, le=128000)
    stream: bool = False
    top_p: float = Field(1.0, ge=0.0, le=1.0)
    tools: Optional[list[Tool]] = None
    tool_choice: Optional[str] = None

    # Gateway-specific fields (stripped before sending to provider)
    strategy: RoutingStrategy = RoutingStrategy.AUTO
    force_provider: Optional[str] = None
    cache_ttl: Optional[int] = None         # Override default cache TTL
    no_cache: bool = False                  # Skip cache for this request


class TokenUsage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChoiceDelta(BaseModel):
    role: Optional[str] = None
    content: Optional[str] = None


class Choice(BaseModel):
    index: int
    message: Optional[Message] = None
    delta: Optional[ChoiceDelta] = None
    finish_reason: Optional[str] = None


class GatewayResponse(BaseModel):
    """Canonical response — what the gateway returns to your application."""
    id: str
    object: str = "chat.completion"
    created: int = Field(default_factory=lambda: int(time.time()))
    model: str
    choices: list[Choice]
    usage: Optional[TokenUsage] = None

    # Gateway metadata (X-headers in HTTP response)
    provider_used: Optional[str] = None
    cache_hit: bool = False
    cost_usd: float = 0.0
    latency_ms: int = 0
    routing_strategy: Optional[str] = None


# ── API Key / Auth Models ───────────────────────────────────────────

class APIKeyInfo(BaseModel):
    key: str
    tier: UserTier
    user_id: str
    name: str
    daily_budget: Optional[float] = None
    is_active: bool = True


# ── Agent Models ─────────────────────────────────────────────────────

class AgentRole(str, Enum):
    RESEARCHER = "researcher"
    ANALYST = "analyst"
    WRITER = "writer"
    CRITIC = "critic"
    JUDGE = "judge"
    CUSTOM = "custom"


class AgentConfig(BaseModel):
    role: AgentRole = AgentRole.CUSTOM
    name: Optional[str] = None
    system_prompt: Optional[str] = None    # If None, uses role default
    task: str
    model: str = "auto"
    max_tokens: int = 500
    tools: Optional[list[Tool]] = None


class AgentPipelineRequest(BaseModel):
    agents: list[AgentConfig]
    mode: Literal["sequential", "parallel", "debate"] = "sequential"
    context: Optional[str] = None          # Initial context/input


class AgentResult(BaseModel):
    agent_name: str
    output: str
    tokens_used: int
    cost_usd: float
    provider_used: str


class AgentPipelineResponse(BaseModel):
    final_output: str
    agent_results: list[AgentResult]
    total_cost_usd: float
    total_tokens: int
    mode_used: str


# ── Admin / Observability Models ─────────────────────────────────────

class ProviderHealth(BaseModel):
    provider: str
    status: CircuitState
    last_latency_ms: Optional[int] = None
    error_rate_1m: float = 0.0
    success_count_1h: int = 0


class TrafficStats(BaseModel):
    current_rps: float
    requests_1m: int
    requests_1h: int
    cache_hit_rate: float
    active_providers: list[str]
    model_distribution: dict[str, int]


class CostReport(BaseModel):
    period: str
    total_cost_usd: float
    by_provider: dict[str, float]
    by_model: dict[str, float]
    by_tier: dict[str, float]
    cache_savings_usd: float
    requests_total: int
