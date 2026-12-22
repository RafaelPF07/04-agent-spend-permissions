"""App factory, error mapping, health check and dashboard mount. PLUMBING (implemented)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from agentspend import __version__
from agentspend.config import Settings, get_settings
from agentspend.core import idempotency as idem
from agentspend.db import init_db, make_engine, make_session_factory, utcnow
from agentspend.payments.provider import (
    FakeProvider,
    PaymentProvider,
    ProviderError,
    ProviderOutcomeUnknownError,
    StripeProvider,
)
from agentspend.services.payments import InvalidStateError, NotFoundError, PaymentService
from agentspend.services.stores import AuditSink, ChainedAuditSink

from . import routes_agent, routes_owner, routes_webhooks

log = logging.getLogger("agentspend")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def build_provider(settings: Settings) -> PaymentProvider:
    if settings.payment_provider == "stripe":
        if not settings.stripe_secret_key:
            raise RuntimeError("AGENTSPEND_PAYMENT_PROVIDER=stripe but STRIPE_SECRET_KEY is empty")
        return StripeProvider(settings.stripe_secret_key)
    db = settings.database_url.removeprefix("sqlite:///")
    in_file = db != settings.database_url and ":memory:" not in db
    return FakeProvider(f"{db}.fake-provider" if in_file else ":memory:")


def create_app(
    settings: Settings | None = None,
    *,
    provider: PaymentProvider | None = None,
    audit_factory: Callable[[Session], AuditSink] | None = None,
    now: Callable[[], datetime] | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    sessions = make_session_factory(engine)
    provider = provider or build_provider(settings)
    audit_factory = audit_factory or ChainedAuditSink

    app = FastAPI(title="agentspend", version=__version__)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessions = sessions
    app.state.provider = provider
    app.state.audit_factory = audit_factory
    app.state.payments = PaymentService(
        sessions=sessions,
        provider=provider,
        audit_factory=audit_factory,
        now=now or utcnow,
        require_funded_wallet=settings.require_funded_wallet,
    )

    app.include_router(routes_owner.router)
    app.include_router(routes_agent.router)
    app.include_router(routes_webhooks.router)

    @app.get("/healthz", tags=["meta"])
    def healthz() -> dict[str, str]:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "version": __version__, "provider": provider.name}

    @app.get("/", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "dashboard.html", media_type="text/html")

    _install_error_handlers(app)
    return app


def _err(status: int, error: str, detail: str | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": error, "detail": detail})


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default also echoes the input, which crashes if that is not valid Unicode.
        errors = [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": errors})

    @app.exception_handler(idem.InvalidKeyError)
    async def _bad_key(_: Request, exc: idem.InvalidKeyError) -> JSONResponse:
        return _err(400, "invalid_idempotency_key", str(exc))

    @app.exception_handler(idem.IdempotencyConflictError)
    async def _conflict(_: Request, exc: idem.IdempotencyConflictError) -> JSONResponse:
        return _err(422, "idempotency_key_reused", str(exc))

    @app.exception_handler(idem.RequestInProgressError)
    async def _in_progress(_: Request, exc: idem.RequestInProgressError) -> JSONResponse:
        return _err(409, "request_in_progress", str(exc))

    @app.exception_handler(NotFoundError)
    async def _nf(_: Request, exc: NotFoundError) -> JSONResponse:
        return _err(404, "not_found", str(exc))

    @app.exception_handler(InvalidStateError)
    async def _state(_: Request, exc: InvalidStateError) -> JSONResponse:
        return _err(409, "invalid_state", str(exc))

    @app.exception_handler(ProviderOutcomeUnknownError)
    async def _prov_unknown(_: Request, exc: ProviderOutcomeUnknownError) -> JSONResponse:
        log.warning("provider outcome unknown: %s", exc)
        return _err(
            503,
            "provider_outcome_unknown",
            "the server keeps trying to finish this payment; read its status, or repeat a "
            "purchase with the same Idempotency-Key, in about 3 minutes",
        )

    @app.exception_handler(OperationalError)
    async def _db_busy(_: Request, exc: OperationalError) -> JSONResponse:
        log.warning("database unavailable: %s", exc.orig)
        return _err(503, "database_busy", "retry later with the same Idempotency-Key")

    @app.exception_handler(ProviderError)
    async def _prov(_: Request, exc: ProviderError) -> JSONResponse:
        log.warning("provider error: %s", exc)
        return _err(502, "provider_error", str(exc))
