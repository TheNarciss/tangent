"""Connector — the Claude clients that registered, and the accounts that let them in (ADR-040).

Codes and tokens arrive in the clear and are looked up by digest. Using a
code or a refresh token is one conditional UPDATE, so two simultaneous
attempts with the same value cannot both win.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.models import User
from ..db.models import ConnectorClient, ConnectorGrant

CODE_LIFETIME = timedelta(minutes=2)
ACCESS_LIFETIME = timedelta(hours=1)
REFRESH_LIFETIME = timedelta(days=60)
"""Pushed back at every renewal: a connection dies after sixty days unused."""

UNAPPROVED_CLIENT_LIFETIME = timedelta(days=1)
_LAST_USED_STEP = timedelta(minutes=5)


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


# ── Clients ─────────────────────────────────────────────────────────────────


async def add_client(session: AsyncSession, client_id: str, info: dict[str, Any]) -> None:
    """Remember a client; drop those nobody approved in a day. Commits."""
    now = datetime.now(UTC)
    await session.execute(
        delete(ConnectorClient).where(
            ConnectorClient.approved_at.is_(None),
            ConnectorClient.created_at < now - UNAPPROVED_CLIENT_LIFETIME,
        )
    )
    session.add(ConnectorClient(client_id=client_id, info=info, created_at=now))
    await session.commit()


async def get_client(session: AsyncSession, client_id: str) -> ConnectorClient | None:
    return await session.get(ConnectorClient, client_id)


# ── Grants ──────────────────────────────────────────────────────────────────


async def approve(
    session: AsyncSession,
    user_id: uuid.UUID,
    client_id: str,
    *,
    code: str,
    code_challenge: str,
    redirect_uri: str,
    redirect_uri_explicit: bool,
) -> None:
    """The person said yes: a grant that only holds a single-use code. Commits."""
    now = datetime.now(UTC)
    await session.execute(
        delete(ConnectorGrant).where(
            ConnectorGrant.access_hash.is_(None), ConnectorGrant.code_expires_at < now
        )
    )
    await session.execute(
        update(ConnectorClient)
        .where(ConnectorClient.client_id == client_id)
        .values(approved_at=now)
    )
    session.add(
        ConnectorGrant(
            user_id=user_id,
            client_id=client_id,
            code_hash=digest(code),
            code_expires_at=now + CODE_LIFETIME,
            code_challenge=code_challenge,
            redirect_uri=redirect_uri,
            redirect_uri_explicit=redirect_uri_explicit,
            created_at=now,
        )
    )
    await session.commit()


async def by_code(session: AsyncSession, code: str) -> ConnectorGrant | None:
    stmt = select(ConnectorGrant).where(ConnectorGrant.code_hash == digest(code))
    return (await session.execute(stmt)).scalar_one_or_none()


async def by_refresh(session: AsyncSession, token: str) -> ConnectorGrant | None:
    return await _live(session, ConnectorGrant.refresh_hash == digest(token))


async def by_access(session: AsyncSession, token: str) -> ConnectorGrant | None:
    """The grant behind an access token, noting that it served."""
    grant = await _live(session, ConnectorGrant.access_hash == digest(token))
    now = datetime.now(UTC)
    if grant and (grant.last_used_at is None or now - grant.last_used_at > _LAST_USED_STEP):
        await session.execute(
            update(ConnectorGrant).where(ConnectorGrant.id == grant.id).values(last_used_at=now)
        )
        await session.commit()
    return grant


async def _live(session: AsyncSession, condition: Any) -> ConnectorGrant | None:
    """A grant whose account is still active: a suspended one stops at once."""
    stmt = (
        select(ConnectorGrant)
        .join(User, User.id == ConnectorGrant.user_id)  # type: ignore[arg-type]
        .where(condition, User.is_active.is_(True))  # type: ignore[attr-defined]
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def redeem_code(session: AsyncSession, code: str, *, access: str, refresh: str) -> bool:
    """Trade the code for a first pair of tokens. False if it was already used. Commits.

    The same client connecting again replaces its previous connection.
    """
    row = (
        await session.execute(
            update(ConnectorGrant)
            .where(ConnectorGrant.code_hash == digest(code))
            .values(code_hash=None, code_expires_at=None, **_tokens(access, refresh))
            .returning(ConnectorGrant.id, ConnectorGrant.user_id, ConnectorGrant.client_id)
        )
    ).one_or_none()
    if row is not None:
        await session.execute(
            delete(ConnectorGrant).where(
                ConnectorGrant.user_id == row.user_id,
                ConnectorGrant.client_id == row.client_id,
                ConnectorGrant.id != row.id,
            )
        )
    await session.commit()
    return row is not None


async def rotate(session: AsyncSession, old_refresh: str, *, access: str, refresh: str) -> bool:
    """Replace both tokens. False if the refresh token was already used. Commits."""
    row = (
        await session.execute(
            update(ConnectorGrant)
            .where(ConnectorGrant.refresh_hash == digest(old_refresh))
            .values(**_tokens(access, refresh))
            .returning(ConnectorGrant.id)
        )
    ).one_or_none()
    await session.commit()
    return row is not None


def _tokens(access: str, refresh: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "access_hash": digest(access),
        "access_expires_at": now + ACCESS_LIFETIME,
        "refresh_hash": digest(refresh),
        "refresh_expires_at": now + REFRESH_LIFETIME,
    }


async def revoke_token(session: AsyncSession, token: str) -> None:
    """The client signs out: either token ends the whole connection. Commits."""
    hashed = digest(token)
    await session.execute(
        delete(ConnectorGrant).where(
            (ConnectorGrant.access_hash == hashed) | (ConnectorGrant.refresh_hash == hashed)
        )
    )
    await session.commit()


# ── What « Mon compte » shows ───────────────────────────────────────────────


async def list_for_user(
    session: AsyncSession, user_id: uuid.UUID
) -> list[tuple[ConnectorGrant, ConnectorClient]]:
    """The connections that can still be used, newest first."""
    stmt = (
        select(ConnectorGrant, ConnectorClient)
        .join(ConnectorClient, ConnectorClient.client_id == ConnectorGrant.client_id)
        .where(
            ConnectorGrant.user_id == user_id,
            ConnectorGrant.refresh_expires_at > datetime.now(UTC),
        )
        .order_by(ConnectorGrant.created_at.desc())
    )
    return [(grant, client) for grant, client in (await session.execute(stmt)).all()]


async def disconnect(session: AsyncSession, user_id: uuid.UUID, grant_id: uuid.UUID) -> None:
    """Cut one connection. Silent if already gone. Commits."""
    await session.execute(
        delete(ConnectorGrant).where(
            ConnectorGrant.id == grant_id, ConnectorGrant.user_id == user_id
        )
    )
    await session.commit()
