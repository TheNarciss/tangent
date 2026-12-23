"""FastAPI entry point — mount routers + middlewares + lifespan.

Endpoint business logic lives in app/routers/. main.py is intentionally thin.
"""

import logging
import os
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from time import time as _now

import jwt
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi_users.jwt import decode_jwt
from fastapi_users.router.oauth import STATE_TOKEN_AUDIENCE

from . import logging_config
from .auth import UserCreate, UserRead, UserUpdate, auth_backend, fastapi_users
from .auth import apple as apple_auth
from .auth import session as app_session
from .auth.app_router import (
    APP_GOOGLE_CALLBACK_PATH,
    CHALLENGE_KEY,
    build_app_google_router,
    build_exchange_router,
)
from .auth.backend import COOKIE_NAME, cookie_transport
from .auth.oauth_router import (
    OAUTH_STATE_SECRET,
    build_google_associate_router,
    build_google_login_router,
    is_oauth_configured,
)
from .connector import server as connector_server
from .db import ping as db_ping
from .db.init_db import init_db
from .errors import AppError
from .routers import (
    account,
    accounts,
    admin,
    analysis,
    connector,
    dashboard,
    devices,
    enablebanking,
    envelopes,
    export,
    finverse,
    market_leads,
    oauth_accounts,
    password_reset,
    picks,
    planning,
    powens,
    profile,
    quotes,
    reviews,
    spending,
    terms,
    verdicts,
    watchlist,
)
from .scheduler import setup_scheduler

logging_config.configure()
logger = logging.getLogger("app")


# ─── Lifespan ─────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(_: FastAPI):
    """App lifespan: init DB schema + start nightly review scheduler."""
    try:
        await init_db()
    except Exception:
        logger.exception("Failed to initialize DB schema at startup")

    scheduler = setup_scheduler()
    scheduler.start()
    logger.info("APScheduler started (nightly reviews pipeline)")

    try:
        async with connector_server.running():
            yield
    finally:
        scheduler.shutdown(wait=False)
        logger.info("APScheduler stopped")


app = FastAPI(title="Portfolio Dashboard", version="0.9.0", lifespan=lifespan)


# ─── Rate limiter (sliding window) ────────────────────────────────────────
_AUTH_RATE_LIMITS = {
    "/auth/login": (5, 60),
    "/auth/register": (3, 3600),
    "/auth/forgot-password": (3, 3600),
    "/auth/reset-password": (5, 3600),
    "/auth/password-reset/request": (3, 3600),
    "/auth/password-reset/verify": (10, 3600),
    "/auth/password-reset/confirm": (5, 3600),
    "/api/connector/register": (30, 3600),  # open to anyone by design (ADR-040)
}
_attempts: dict[tuple[str, str], list[float]] = defaultdict(list)


@app.middleware("http")
async def apply_auth_rate_limits(request: Request, call_next):
    """Sliding-window rate limit on sensitive auth routes."""
    if request.method == "POST" and request.url.path in _AUTH_RATE_LIMITS:
        max_count, window_seconds = _AUTH_RATE_LIMITS[request.url.path]
        client_ip = request.client.host if request.client else "unknown"
        key = (client_ip, request.url.path)
        now = _now()
        _attempts[key] = [t for t in _attempts[key] if now - t < window_seconds]
        if len(_attempts[key]) >= max_count:
            retry_after = int(window_seconds - (now - _attempts[key][0]))
            logger.warning(
                "Rate limit hit: ip=%s path=%s (%d attempts in %ds)",
                client_ip,
                request.url.path,
                len(_attempts[key]),
                window_seconds,
            )
            return JSONResponse(
                status_code=429,
                content={
                    "detail": f"Too many attempts. Retry in {retry_after}s.",
                    "type": "RateLimitExceeded",
                },
                headers={"Retry-After": str(retry_after)},
            )
        _attempts[key].append(now)
    return await call_next(request)


# ─── OAuth callback redirect middleware (cf ADR-014) ──────────────────────
# fastapi-users OAuth callback retourne un 204 No Content avec Set-Cookie.
# Pour une UX correcte (l'user vient d'une nav full-page depuis Google),
# on convertit ce 204 en 303 redirect vers le frontend, en préservant les
# cookies du auth_backend (CookieTransport).
@app.middleware("http")
async def oauth_callback_to_redirect(request: Request, call_next):
    response = await call_next(request)

    if request.url.path == APP_GOOGLE_CALLBACK_PATH:
        return _app_callback_to_redirect(request, response)

    if request.url.path not in {
        "/api/auth/google/callback",
        "/api/auth/associate/google/callback",
    }:
        return response

    frontend = os.getenv("FRONTEND_URL", "/").rstrip("/")

    if response.status_code == 204:
        # Succès : cookie set, redirect vers le home frontend avec flag
        redirect = RedirectResponse(
            url=f"{frontend}/?oauth=success",
            status_code=303,
        )
        # Préserve les Set-Cookie du CookieTransport
        for header_name, header_value in response.raw_headers:
            if header_name.lower() == b"set-cookie":
                redirect.raw_headers.append((header_name, header_value))
        return redirect

    if response.status_code >= 400:
        # Échec : redirect avec code d'erreur (le body JSON est perdu mais
        # le frontend peut afficher un message générique selon le code)
        return RedirectResponse(
            url=f"{frontend}/?oauth_error={response.status_code}",
            status_code=303,
        )

    return response


# ─── CORS ─────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        o.strip()
        for o in os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:5173").split(",")
        if o.strip()
    ],
    allow_methods=["GET", "PUT", "POST", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
    allow_credentials=True,
)


def _app_callback_to_redirect(request: Request, response: Response) -> Response:
    """The app's OAuth callback: back into the app with a single-use code, never the cookie.

    The system browser that runs the OAuth flow does not share cookies with
    the app, so the session it just opened is useless there. The code is
    bound to the PKCE challenge the app put in the state (ADR-035).
    """
    if response.status_code != 204:
        return RedirectResponse(
            url=app_session.app_return("auth", error=str(response.status_code)), status_code=303
        )
    token = _cookie_from_headers(response.raw_headers)
    try:
        state = decode_jwt(
            request.query_params.get("state", ""), OAUTH_STATE_SECRET, [STATE_TOKEN_AUDIENCE]
        )
        session_data = decode_jwt(
            token or "", app_session.JWT_SECRET, [app_session.SESSION_AUDIENCE]
        )
        challenge = state[CHALLENGE_KEY]
    except (jwt.PyJWTError, KeyError):
        return RedirectResponse(url=app_session.app_return("auth", error="state"), status_code=303)
    code = app_session.mint_exchange_code(session_data["sub"], challenge)
    return RedirectResponse(url=app_session.app_return("auth", code=code), status_code=303)


def _cookie_from_headers(raw_headers: list[tuple[bytes, bytes]]) -> str | None:
    """The session token a Set-Cookie header carries, if one is there."""
    prefix = f"{COOKIE_NAME}=".encode()
    for name, value in raw_headers:
        if name.lower() == b"set-cookie" and value.startswith(prefix):
            return value[len(prefix) :].split(b";", 1)[0].decode()
    return None


@app.middleware("http")
async def renew_session_while_in_use(request: Request, call_next):
    """A session that is used stays open (ADR-035): a token past the age threshold is replaced.

    Only on `/api/users/me` answered 200: that route just validated the
    token against the user table, so a renewal there extends exactly the
    session it accepted. The site and the app both call it on every launch.
    """
    response = await call_next(request)
    if request.url.path != "/api/users/me" or response.status_code != 200:
        return response
    token = request.cookies.get(COOKIE_NAME)
    fresh = app_session.renewed_token(token) if token else None
    if fresh:
        cookie_transport._set_login_cookie(response, fresh)
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Hardening HTTP headers — defense in depth against XSS, clickjacking, MIME sniffing."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = (
        "geolocation=(), microphone=(), camera=(), interest-cohort=()"
    )
    if os.getenv("ENV", "dev") == "prod":
        response.headers["Strict-Transport-Security"] = (
            "max-age=63072000; includeSubDomains; preload"
        )
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; "
            "connect-src 'self' https://*.biapi.pro https://api.resend.com "
            "https://accounts.google.com https://oauth2.googleapis.com "
            "https://openidconnect.googleapis.com; "
            "font-src 'self' data:; "
            "object-src 'none'; "
            "frame-ancestors 'none'"
        )
    return response


# ─── Request tracing middleware ───────────────────────────────────────────
@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("unhandled exception in %s %s", request.method, request.url.path)
        raise
    duration_ms = (time.perf_counter() - start) * 1000
    logger.info(
        "%s %s → %d (%.0f ms)", request.method, request.url.path, response.status_code, duration_ms
    )
    return response


# ─── Health check ─────────────────────────────────────────────────────────
@app.get("/api/health", tags=["health"])
async def health():
    """Health endpoint — checked by Docker."""
    db_ok = await db_ping()
    return {"status": "ok", "db": "up" if db_ok else "down"}


# ─── Auth routes (FastAPI-Users) ──────────────────────────────────────────
app.include_router(fastapi_users.get_auth_router(auth_backend), prefix="/api/auth", tags=["auth"])
app.include_router(
    fastapi_users.get_register_router(UserRead, UserCreate), prefix="/api/auth", tags=["auth"]
)
app.include_router(fastapi_users.get_reset_password_router(), prefix="/api/auth", tags=["auth"])
app.include_router(build_exchange_router(), prefix="/api/auth", tags=["auth"])
app.include_router(
    fastapi_users.get_users_router(UserRead, UserUpdate), prefix="/api/users", tags=["users"]
)

# ─── OAuth routes (Google, cf ADR-014) ────────────────────────────────────
if is_oauth_configured():
    app.include_router(
        build_google_login_router(),
        prefix="/api/auth/google",
        tags=["auth"],
    )
    app.include_router(
        build_google_associate_router(),
        prefix="/api/auth/associate/google",
        tags=["auth"],
    )
    app.include_router(build_app_google_router(), prefix="/api/auth/app/google", tags=["auth"])
    logger.info("OAuth Google routers mounted (ADR-014, app flow ADR-035)")
else:
    logger.warning(
        "OAuth Google not configured — endpoints disabled. "
        "Set GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET, "
        "OAUTH_STATE_SECRET, FRONTEND_URL in backend/.env to enable."
    )


@app.get("/api/auth/providers", tags=["auth"])
async def auth_providers() -> dict[str, bool]:
    """Which sign-in buttons the front may show: only what the backend can honour."""
    return {"google": is_oauth_configured(), "apple": apple_auth.is_configured()}


if apple_auth.is_configured():
    app.include_router(apple_auth.build_router(), prefix="/api/auth/apple", tags=["auth"])
    logger.info("Sign in with Apple mounted (ADR-035)")
else:
    logger.warning("Sign in with Apple not configured — set APPLE_* in backend/.env to enable.")

# ─── Business routers (all require auth via current_active_user) ──────────
app.include_router(accounts.router, prefix="/api")
app.include_router(devices.router, prefix="/api")
app.include_router(password_reset.router, prefix="/api")
app.include_router(dashboard.router, prefix="/api")
app.include_router(analysis.router, prefix="/api")
app.include_router(planning.router, prefix="/api")
app.include_router(picks.router, prefix="/api")
app.include_router(market_leads.router, prefix="/api")
app.include_router(quotes.router, prefix="/api")
app.include_router(spending.router, prefix="/api")
app.include_router(watchlist.router, prefix="/api")
app.include_router(envelopes.router, prefix="/api")
# Powens has TWO routers (cf ADR-020):
# - legacy_router: /auth/powens/*, /webhooks/powens (no /api prefix due to Powens
#   sandbox dashboard limit of one redirect URI)
# - router: /sync/* (normal namespace under /api/)
app.include_router(powens.legacy_router)
app.include_router(powens.router, prefix="/api")
app.include_router(enablebanking.legacy_router)
app.include_router(enablebanking.router, prefix="/api")
app.include_router(finverse.legacy_router)
app.include_router(finverse.router, prefix="/api")
app.include_router(admin.router, prefix="/api")
app.include_router(profile.router, prefix="/api")
app.include_router(account.router, prefix="/api")
app.include_router(terms.router, prefix="/api")
app.include_router(oauth_accounts.router, prefix="/api")
app.include_router(export.router, prefix="/api")
app.include_router(reviews.router, prefix="/api")
app.include_router(verdicts.router, prefix="/api")

# ─── Claude connector (MCP + OAuth, ADR-040) ──────────────────────────────
app.include_router(connector.router, prefix="/api")
app.router.routes.extend(connector_server.routes())


# ─── Exception handlers ───────────────────────────────────────────────────
@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    logger.warning("%s on %s: %s", type(exc).__name__, request.url.path, exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "type": type(exc).__name__},
    )


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled %s on %s", type(exc).__name__, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error.", "type": type(exc).__name__},
    )
