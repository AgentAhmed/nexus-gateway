-- NexusAI Gateway — Postgres Schema
-- Run automatically on first docker compose up

CREATE TABLE IF NOT EXISTS api_keys (
    id          SERIAL PRIMARY KEY,
    key_hash    VARCHAR(64) UNIQUE NOT NULL,   -- SHA256 of the actual key
    name        VARCHAR(255),
    user_id     VARCHAR(255) NOT NULL,
    tier        VARCHAR(50) DEFAULT 'free',
    daily_budget NUMERIC(10, 4),               -- NULL = use tier default
    is_active   BOOLEAN DEFAULT TRUE,
    created_at  TIMESTAMPTZ DEFAULT NOW(),
    updated_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS request_logs (
    id                  BIGSERIAL PRIMARY KEY,
    api_key_user_id     VARCHAR(255),
    tier                VARCHAR(50),
    provider_used       VARCHAR(50),
    model_used          VARCHAR(100),
    prompt_tokens       INTEGER,
    completion_tokens   INTEGER,
    total_tokens        INTEGER,
    cost_usd            NUMERIC(12, 8),
    latency_ms          INTEGER,
    cache_hit           BOOLEAN DEFAULT FALSE,
    routing_strategy    VARCHAR(50),
    error               TEXT,
    created_at          TIMESTAMPTZ DEFAULT NOW()
);

-- Index for cost reporting queries
CREATE INDEX IF NOT EXISTS idx_request_logs_user_date
    ON request_logs(api_key_user_id, created_at);

CREATE INDEX IF NOT EXISTS idx_request_logs_provider
    ON request_logs(provider_used, created_at);

-- Provider health history (optional — circuit breaker uses Redis for real-time)
CREATE TABLE IF NOT EXISTS provider_health_log (
    id          BIGSERIAL PRIMARY KEY,
    provider    VARCHAR(50),
    status      VARCHAR(20),   -- closed, open, half_open
    latency_ms  INTEGER,
    recorded_at TIMESTAMPTZ DEFAULT NOW()
);
