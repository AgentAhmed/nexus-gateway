"""
NexusAI Gateway — Main Application Entry Point

Startup sequence:
  1. Connect Redis
  2. Initialize provider registry (only providers with API keys)
  3. Mount routers
  4. Start accepting requests
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import redis.asyncio as aioredis

from app.config import get_settings
from app.providers.registry import initialize_registry
from app.routers.chat import router as chat_router
from app.routers.admin import router as admin_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("nexus-gateway")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown lifecycle."""
    settings = get_settings()

    # Connect Redis
    logger.info(f"Connecting to Redis: {settings.redis_url}")
    app.state.redis = aioredis.from_url(
        settings.redis_url,
        encoding="utf-8",
        decode_responses=True,
    )
    await app.state.redis.ping()
    logger.info("✅ Redis connected")

    # Initialize provider registry
    initialize_registry()

    yield

    # Shutdown
    await app.state.redis.aclose()
    logger.info("Gateway shut down cleanly")


app = FastAPI(
    title="NexusAI Gateway",
    description=(
        "Production-grade LLM Gateway. OpenAI-compatible API with smart routing, "
        "multi-provider failover, caching, rate limiting, and agent orchestration."
    ),
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# CORS — allow any origin in dev, restrict in production
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Global error handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled error: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"error": "internal_server_error", "message": "Something went wrong on our end."}
    )


# Mount routers
app.include_router(chat_router, tags=["Chat"])
app.include_router(admin_router, tags=["Admin"])


@app.get("/", tags=["Health"])
async def root():
    return {
        "service": "NexusAI Gateway",
        "version": "1.0.0",
        "status": "operational",
        "docs": "/docs",
    }


@app.get("/health", tags=["Health"])
async def health(request: Request):
    try:
        await request.app.state.redis.ping()
        redis_ok = True
    except Exception:
        redis_ok = False

    from app.providers.registry import get_available_providers
    return {
        "status": "healthy" if redis_ok else "degraded",
        "redis": "connected" if redis_ok else "disconnected",
        "providers_configured": get_available_providers(),
    }
