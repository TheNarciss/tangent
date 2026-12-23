"""The person's side of the Claude connector: say yes or no, see it, cut it (ADR-040).

The protocol side (registration, tokens, the MCP endpoint itself) is mounted
by `app/connector/server.py`.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth import User, current_active_user
from ..auth.audit import log_event
from ..connector import oauth
from ..db import get_session
from ..db.models import ConnectorClient
from ..i18n import Locale, current_locale, t
from ..repositories import connector as repo

router = APIRouter(prefix="/connector", tags=["connector"])


class RequestIn(BaseModel):
    request: str


class DecisionIn(RequestIn):
    approve: bool


class ConnectRequestOut(BaseModel):
    client_name: str  # what the client calls itself: a claim, not a proof
    returns_to: str  # the host the answer goes to: that one is checked


class DecisionOut(BaseModel):
    redirect_url: str


class ConnectionOut(BaseModel):
    id: uuid.UUID
    client_name: str
    created_at: datetime
    last_used_at: datetime | None


class ConnectorInfoOut(BaseModel):
    url: str
    connections: list[ConnectionOut]


def _name(info: dict[str, Any]) -> str:
    return str(info.get("client_name") or "Claude")[:60]


async def _read(
    token: str, session: AsyncSession, locale: Locale
) -> tuple[oauth.ConnectRequest, ConnectorClient]:
    try:
        request = oauth.read_request(token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=t(locale, "errors.connector_expired")) from exc
    client = await repo.get_client(session, request.client_id)
    if client is None:
        raise HTTPException(status_code=400, detail=t(locale, "errors.connector_expired"))
    return request, client


@router.post("/request", response_model=ConnectRequestOut)
async def read_connect_request(
    body: RequestIn,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_session),
    locale: Locale = Depends(current_locale),
) -> ConnectRequestOut:
    """What the consent screen shows. 400 once the request has expired."""
    request, client = await _read(body.request, session, locale)
    return ConnectRequestOut(
        client_name=_name(client.info), returns_to=urlparse(request.redirect_uri).netloc
    )


@router.post("/decision", response_model=DecisionOut)
async def decide(
    body: DecisionIn,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_session),
    locale: Locale = Depends(current_locale),
) -> DecisionOut:
    """The answer, and the address that carries it back to Claude."""
    request, client = await _read(body.request, session, locale)
    if not body.approve:
        return DecisionOut(redirect_url=oauth.answer(request, error="access_denied"))
    code = secrets.token_urlsafe(32)
    await repo.approve(
        session,
        user.id,
        client.client_id,
        code=code,
        code_challenge=request.code_challenge,
        redirect_uri=request.redirect_uri,
        redirect_uri_explicit=request.redirect_uri_explicit,
    )
    log_event("CONNECTOR_APPROVED", user_id=str(user.id), client_id=client.client_id)
    return DecisionOut(redirect_url=oauth.answer(request, code=code))


@router.get("", response_model=ConnectorInfoOut)
async def read_connector(
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_session),
) -> ConnectorInfoOut:
    """The address to paste into Claude, and the connections open today."""
    rows = await repo.list_for_user(session, user.id)
    return ConnectorInfoOut(
        url=oauth.RESOURCE_URL,
        connections=[
            ConnectionOut(
                id=grant.id,
                client_name=_name(client.info),
                created_at=grant.created_at,
                last_used_at=grant.last_used_at,
            )
            for grant, client in rows
        ],
    )


@router.delete("/connections/{grant_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(
    grant_id: uuid.UUID,
    user: User = Depends(current_active_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Cut one connection: its tokens stop working at once."""
    await repo.disconnect(session, user.id, grant_id)
    log_event("CONNECTOR_DISCONNECTED", user_id=str(user.id))
