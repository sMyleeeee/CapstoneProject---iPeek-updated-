import sys
import os
import re
import logging
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from database import init_db
from config import ASK_MAX_PAPERS, ASK_MIN_RERANK_SCORE, CORS_ORIGINS
from services.token_limiter import shared_token_limiter
from routers import (
    admin_routes, ai_routes, auth_routes, notification_routes,
    research_routes, search_routes,
)

logger = logging.getLogger(__name__)
limiter = Limiter(key_func=get_remote_address)


def _configure_logging() -> None:
    """Ensure application loggers reach the uvicorn console at INFO."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    elif root.level > logging.INFO or root.level == logging.NOTSET:
        root.setLevel(logging.INFO)


def _retry_after_seconds(detail: str) -> int:
    """Turn a slowapi limit detail ("3 per 1 minute") into seconds for the
    Retry-After header so the client can back off for the real window."""
    for unit, seconds in (("second", 1), ("minute", 60), ("hour", 3600), ("day", 86400)):
        if unit in detail:
            match = re.search(r"(\d+)\s*" + unit, detail)
            return max(1, (int(match.group(1)) if match else 1) * seconds)
    return 60


def _rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Same body as slowapi's default handler, plus Retry-After (which the
    browser can read because CORSMiddleware exposes it)."""
    response = JSONResponse(
        {"error": f"Rate limit exceeded: {exc.detail}"}, status_code=429
    )
    response.headers["Retry-After"] = str(_retry_after_seconds(str(exc.detail)))
    return response


app = FastAPI(title="iPeek: Centralized Digital Repository API")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
# Ask keeps the shared error shape for invalid bodies; other routes unchanged.
app.add_exception_handler(
    RequestValidationError, search_routes.ask_validation_error_handler,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://127.0.0.1:5500",
        "http://localhost:5500",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Without this the browser cannot read Retry-After on a 429, so the
    # frontend could not back off for the server-provided time.
    expose_headers=["Retry-After"],
)

@app.on_event("startup")
async def on_startup():
    _configure_logging()
    logger.info(
        "Ask relevance gate active: ASK_MIN_RERANK_SCORE=%.4f ASK_MAX_PAPERS=%d",
        ASK_MIN_RERANK_SCORE, ASK_MAX_PAPERS,
    )
    shared_token_limiter.log_eval_admission(logger)
    await init_db()


app.include_router(auth_routes.router)
app.include_router(research_routes.router)
app.include_router(admin_routes.router)
app.include_router(ai_routes.router)
app.include_router(notification_routes.router)
app.include_router(search_routes.router)


@app.get("/")
async def root():
    return {"message": "iPeek API is running"}


@app.get("/health")
async def health():
    """Unauthenticated liveness probe; returns no application data."""
    return {"status": "ok"}