"""The OAuth side of the connector: who may read which account (ADR-040).

The MCP SDK speaks the protocol (metadata, registration, PKCE, error shapes);
this provider only decides and remembers. `/authorize` does not show anything
itself: it signs what the client asked for and sends the browser to the
site's `/connect` screen, where the person signs in if needed and says yes or
no. `routers/connector.py` turns that answer into a code.
"""

from __future__ import annotations

import os
import secrets
import uuid
from datetime import datetime
from urllib.parse import urlencode

import jwt
from fastapi_users.jwt import decode_jwt, generate_jwt
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, BaseModel, ValidationError

from ..auth.app_router import BACKEND_URL
from ..auth.audit import log_event
from ..auth.backend import JWT_SECRET
from ..db.engine import async_session_factory
from ..db.models import ConnectorGrant
from ..repositories import connector as repo

RESOURCE_URL = f"{BACKEND_URL}/api/mcp"
"""The address a person pastes into Claude, and the audience of every token."""

SCOPE = "tangent"

REQUEST_AUDIENCE = "tangent:connector-request"
REQUEST_LIFETIME_SECONDS = 30 * 60  # long enough to sign in or reset a password on the way

_CLAUDE_HOSTS = {"claude.ai", "claude.com"}
_CLAUDE_CALLBACK_PATH = "/api/mcp/auth_callback"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


def is_claude_callback(uri: AnyUrl) -> bool:
    """Claude on the web, or a program on the person's own machine (Claude Code).

    Anyone may register a client, so this is what keeps a code from ever
    leaving for another site, whatever name that client gives itself.
    """
    if uri.username or uri.password:
        return False
    if uri.scheme == "https":
        return uri.host in _CLAUDE_HOSTS and uri.port == 443 and uri.path == _CLAUDE_CALLBACK_PATH
    return uri.scheme == "http" and uri.host in _LOOPBACK_HOSTS


# ── The request, carried by the browser to the consent screen ───────────────


class ConnectRequest(BaseModel):
    """What a client asked for, signed so the browser cannot alter it."""

    client_id: str
    redirect_uri: str
    redirect_uri_explicit: bool
    code_challenge: str
    state: str | None = None


def sign_request(request: ConnectRequest) -> str:
    return generate_jwt(
        {**request.model_dump(), "aud": REQUEST_AUDIENCE}, JWT_SECRET, REQUEST_LIFETIME_SECONDS
    )


def read_request(token: str) -> ConnectRequest:
    """Raises ValueError when expired or not ours."""
    try:
        return ConnectRequest.model_validate(decode_jwt(token, JWT_SECRET, [REQUEST_AUDIENCE]))
    except (jwt.PyJWTError, ValidationError) as exc:
        raise ValueError("demande invalide ou expirée") from exc


def answer(request: ConnectRequest, **params: str) -> str:
    """Where the browser goes once the person has answered."""
    return construct_redirect_uri(request.redirect_uri, **params, state=request.state)


# ── The provider the SDK calls ──────────────────────────────────────────────


def _seconds(at: datetime | None) -> int:
    return int(at.timestamp()) if at else 0


def _pair() -> tuple[str, str]:
    return secrets.token_urlsafe(32), secrets.token_urlsafe(32)


def _token_response(access: str, refresh: str) -> OAuthToken:
    return OAuthToken(
        access_token=access,
        refresh_token=refresh,
        expires_in=int(repo.ACCESS_LIFETIME.total_seconds()),
        scope=SCOPE,
    )


def _subject(grant: ConnectorGrant) -> str:
    return str(grant.user_id)


class TangentOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        async with async_session_factory() as session:
            row = await repo.get_client(session, client_id)
        return OAuthClientInformationFull.model_validate(row.info) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = client_info.redirect_uris or []
        if not uris or not all(is_claude_callback(uri) for uri in uris):
            raise RegistrationError(
                "invalid_redirect_uri", "Only Claude may connect to this server."
            )
        async with async_session_factory() as session:
            await repo.add_client(
                session, str(client_info.client_id), client_info.model_dump(mode="json")
            )

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource and params.resource.rstrip("/") != RESOURCE_URL:
            raise AuthorizeError("invalid_target", "Unknown resource.")
        token = sign_request(
            ConnectRequest(
                client_id=str(client.client_id),
                redirect_uri=str(params.redirect_uri),
                redirect_uri_explicit=params.redirect_uri_provided_explicitly,
                code_challenge=params.code_challenge,
                state=params.state,
            )
        )
        frontend = os.getenv("FRONTEND_URL", "http://localhost:5173").rstrip("/")
        return f"{frontend}/connect?{urlencode({'request': token})}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        async with async_session_factory() as session:
            grant = await repo.by_code(session, authorization_code)
        if grant is None:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=[SCOPE],
            expires_at=_seconds(grant.code_expires_at),
            client_id=grant.client_id,
            code_challenge=grant.code_challenge,
            redirect_uri=AnyUrl(grant.redirect_uri),
            redirect_uri_provided_explicitly=grant.redirect_uri_explicit,
            resource=RESOURCE_URL,
            subject=_subject(grant),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        access, refresh = _pair()
        async with async_session_factory() as session:
            if not await repo.redeem_code(
                session, authorization_code.code, access=access, refresh=refresh
            ):
                raise TokenError("invalid_grant", "authorization code already used")
        log_event(
            "CONNECTOR_CONNECTED", user_id=authorization_code.subject, client_id=client.client_id
        )
        return _token_response(access, refresh)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        async with async_session_factory() as session:
            grant = await repo.by_refresh(session, refresh_token)
        if grant is None:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=grant.client_id,
            scopes=[SCOPE],
            expires_at=_seconds(grant.refresh_expires_at),
            resource=RESOURCE_URL,
            subject=_subject(grant),
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        access, refresh = _pair()
        async with async_session_factory() as session:
            if not await repo.rotate(session, refresh_token.token, access=access, refresh=refresh):
                raise TokenError("invalid_grant", "refresh token already used")
        return _token_response(access, refresh)

    async def load_access_token(self, token: str) -> AccessToken | None:
        async with async_session_factory() as session:
            grant = await repo.by_access(session, token)
        if grant is None:
            return None
        return AccessToken(
            token=token,
            client_id=grant.client_id,
            scopes=[SCOPE],
            expires_at=_seconds(grant.access_expires_at),
            resource=RESOURCE_URL,
            subject=_subject(grant),
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        """The same check, under the name the resource side of the SDK calls."""
        return await self.load_access_token(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        async with async_session_factory() as session:
            await repo.revoke_token(session, token.token)


def user_id_of(token: AccessToken) -> uuid.UUID:
    return uuid.UUID(str(token.subject))
