"""The Claude connector (ADR-040), end to end: discovery, consent, tokens, tools."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.auth.models import User
from app.connector import oauth
from app.connector import server as connector_server
from app.db.engine import async_session_factory
from app.db.models import BankAccount, BankTransaction, ConnectorClient, ConnectorGrant
from app.repositories import connector as repo

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = secrets.token_urlsafe(48)
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().strip("=")


@pytest_asyncio.fixture(loop_scope="session", scope="module", autouse=True)
async def _mcp_running():
    """ASGITransport skips the lifespan, so the endpoint is started here.

    In a task of its own: anyio wants a task group entered and left by the
    same task, which pytest-asyncio does not promise for a fixture.
    """
    ready, stop = asyncio.Event(), asyncio.Event()

    async def run():
        async with connector_server.running():
            ready.set()
            await stop.wait()

    task = asyncio.create_task(run())
    await ready.wait()
    yield
    stop.set()
    await task


async def _sign_in(client) -> uuid.UUID:
    email = f"mcp-{uuid.uuid4().hex[:8]}@test.com"
    client.cookies.clear()
    resp = await client.post(
        "/api/auth/register", json={"email": email, "password": "TestPwd123!", "display_name": "a"}
    )
    assert resp.status_code == 201, resp.text
    resp = await client.post("/api/auth/login", data={"username": email, "password": "TestPwd123!"})
    assert resp.status_code == 204
    async with async_session_factory() as session:
        return (await session.execute(select(User.id).where(User.email == email))).scalar_one()


async def _register(client, redirect_uri: str = CALLBACK):
    return await client.post(
        "/api/connector/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )


async def _ask(client, client_id: str, **overrides: str) -> str:
    """What Claude does when the person clicks « Connect »: the signed request it leads to."""
    resp = await client.get(
        "/api/connector/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "st4te",
            "scope": "tangent",
            "resource": oauth.RESOURCE_URL,
            **overrides,
        },
    )
    assert resp.status_code == 302, resp.text
    return resp.headers["location"]


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


async def _code(client, client_id: str) -> str:
    request = _query(await _ask(client, client_id))["request"]
    resp = await client.post(
        "/api/connector/decision", json={"request": request, "approve": True}
    )
    assert resp.status_code == 200, resp.text
    back = resp.json()["redirect_url"]
    assert back.startswith(CALLBACK + "?") and _query(back)["state"] == "st4te"
    return _query(back)["code"]


async def _redeem(client, client_id: str, code: str, verifier: str = VERIFIER):
    return await client.post(
        "/api/connector/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": CALLBACK,
        },
    )


async def _refresh(client, client_id: str, token: str):
    return await client.post(
        "/api/connector/token",
        data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": token},
    )


async def _connected(client) -> tuple[uuid.UUID, str, dict]:
    user_id = await _sign_in(client)
    client_id = (await _register(client)).json()["client_id"]
    tokens = (await _redeem(client, client_id, await _code(client, client_id))).json()
    return user_id, client_id, tokens


async def _rpc(client, access: str | None, method: str, params: dict | None = None):
    headers = {"Accept": "application/json, text/event-stream"}
    if access:
        headers["Authorization"] = f"Bearer {access}"
    return await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=headers,
    )


async def _call(client, access: str, tool: str, **arguments):
    resp = await _rpc(client, access, "tools/call", {"name": tool, "arguments": arguments})
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


# ── Discovery ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_claude_finds_its_way_from_the_address_alone(client):
    refused = await _rpc(client, None, "tools/list")
    assert refused.status_code == 401
    where = refused.headers["www-authenticate"].split('resource_metadata="')[1].split('"')[0]

    resource = (await client.get(urlparse(where).path)).json()
    assert resource["resource"] == oauth.RESOURCE_URL

    issuer = urlparse(resource["authorization_servers"][0])
    resp = await client.get(f"/.well-known/oauth-authorization-server{issuer.path}")
    server = resp.json()
    assert server["issuer"] == resource["authorization_servers"][0]
    assert server["code_challenge_methods_supported"] == ["S256"]
    for endpoint in ("authorization", "token", "registration", "revocation"):
        path = urlparse(server[f"{endpoint}_endpoint"]).path
        assert (await client.post(path)).status_code not in (404, 405), path


# ── Who may ask ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/api/mcp/auth_callback",
        "https://claude.ai.evil.example/api/mcp/auth_callback",
        "https://claude.ai@evil.example/api/mcp/auth_callback",
        "https://claude.ai/redirect?to=evil",
        "http://claude.ai/api/mcp/auth_callback",
        "tangent://auth",
    ],
)
async def test_a_client_that_answers_elsewhere_is_refused(client, uri):
    resp = await _register(client, uri)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"


@pytest.mark.asyncio
async def test_claude_code_answers_on_the_persons_own_machine(client):
    assert (await _register(client, "http://localhost:53682/callback")).status_code == 201


@pytest.mark.asyncio
async def test_a_client_nobody_approved_is_dropped_after_a_day(client):
    stale = (await _register(client)).json()["client_id"]
    async with async_session_factory() as session:
        await session.execute(
            update(ConnectorClient)
            .where(ConnectorClient.client_id == stale)
            .values(created_at=datetime.now(UTC) - timedelta(days=2))
        )
        await session.commit()
    await _register(client)
    async with async_session_factory() as session:
        assert await repo.get_client(session, stale) is None


# ── Consent ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_nothing_is_granted_without_a_session_nor_on_a_no(client):
    await _sign_in(client)
    client_id = (await _register(client)).json()["client_id"]
    url = await _ask(client, client_id)
    assert url.startswith("http://localhost:5173/connect?")
    request = _query(url)["request"]

    shown = await client.post("/api/connector/request", json={"request": request})
    assert shown.json() == {"client_name": "Claude", "returns_to": "claude.ai"}

    resp = await client.post(
        "/api/connector/decision", json={"request": request, "approve": False}
    )
    back = _query(resp.json()["redirect_url"])
    assert back == {"error": "access_denied", "state": "st4te"}

    tampered = await client.post(
        "/api/connector/decision", json={"request": request[:-4] + "AAAA", "approve": True}
    )
    assert tampered.status_code == 400

    client.cookies.clear()
    for path, body in (
        ("request", {"request": request}),
        ("decision", {"request": request, "approve": True}),
    ):
        assert (await client.post(f"/api/connector/{path}", json=body)).status_code == 401


@pytest.mark.asyncio
async def test_a_request_for_another_server_is_turned_away(client):
    client_id = (await _register(client)).json()["client_id"]
    url = await _ask(client, client_id, resource="https://elsewhere.example/mcp")
    assert url.startswith(CALLBACK) and _query(url)["error"] == "invalid_target"


# ── Tokens ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_code_serves_once_and_only_its_owner(client):
    await _sign_in(client)
    client_id = (await _register(client)).json()["client_id"]
    code = await _code(client, client_id)

    assert (await _redeem(client, client_id, code, "x" * 50)).status_code == 400
    other = (await _register(client)).json()["client_id"]
    assert (await _redeem(client, other, code)).status_code == 400

    first = await _redeem(client, client_id, code)
    assert first.status_code == 200, first.text
    assert (await _redeem(client, client_id, code)).json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_an_expired_code_is_refused(client):
    await _sign_in(client)
    client_id = (await _register(client)).json()["client_id"]
    code = await _code(client, client_id)
    async with async_session_factory() as session:
        await session.execute(
            update(ConnectorGrant)
            .where(ConnectorGrant.code_hash == repo.digest(code))
            .values(code_expires_at=datetime.now(UTC) - timedelta(seconds=5))
        )
        await session.commit()
    assert (await _redeem(client, client_id, code)).json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_a_renewal_retires_both_old_tokens(client):
    _, client_id, old = await _connected(client)
    new = (await _refresh(client, client_id, old["refresh_token"])).json()

    assert (await _rpc(client, new["access_token"], "tools/list")).status_code == 200
    assert (await _rpc(client, old["access_token"], "tools/list")).status_code == 401
    again = await _refresh(client, client_id, old["refresh_token"])
    assert again.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_tokens_are_not_readable_in_the_database(client):
    user_id, _, tokens = await _connected(client)
    async with async_session_factory() as session:
        grant = (
            await session.execute(select(ConnectorGrant).where(ConnectorGrant.user_id == user_id))
        ).scalar_one()
    stored = {str(v) for v in vars(grant).values()}
    assert not stored & {tokens["access_token"], tokens["refresh_token"]}


@pytest.mark.asyncio
async def test_expired_suspended_or_revoked_access_stops(client):
    user_id, client_id, tokens = await _connected(client)
    access = tokens["access_token"]

    async def grant_expires(delta: timedelta):
        async with async_session_factory() as session:
            await session.execute(
                update(ConnectorGrant)
                .where(ConnectorGrant.user_id == user_id)
                .values(access_expires_at=datetime.now(UTC) + delta)
            )
            await session.commit()

    async def active(value: bool):
        async with async_session_factory() as session:
            await session.execute(update(User).where(User.id == user_id).values(is_active=value))
            await session.commit()

    await grant_expires(-timedelta(minutes=1))
    assert (await _rpc(client, access, "tools/list")).status_code == 401
    await grant_expires(timedelta(minutes=30))
    assert (await _rpc(client, access, "tools/list")).status_code == 200

    await active(False)
    assert (await _rpc(client, access, "tools/list")).status_code == 401
    assert (await _refresh(client, client_id, tokens["refresh_token"])).status_code == 400
    await active(True)

    resp = await client.post(
        "/api/connector/revoke", data={"client_id": client_id, "token": tokens["refresh_token"]}
    )
    assert resp.status_code == 200
    assert (await _rpc(client, access, "tools/list")).status_code == 401


@pytest.mark.asyncio
async def test_my_account_shows_the_connection_and_cuts_it(client):
    await _connected(client)  # someone else's
    _, _, tokens = await _connected(client)
    seen = (await client.get("/api/connector")).json()
    assert seen["url"] == oauth.RESOURCE_URL
    assert [c["client_name"] for c in seen["connections"]] == ["Claude"]
    connection = seen["connections"][0]["id"]

    await _sign_in(client)  # a stranger cannot cut it
    assert (await client.delete(f"/api/connector/connections/{connection}")).status_code == 204
    assert (await _rpc(client, tokens["access_token"], "tools/list")).status_code == 200


@pytest.mark.asyncio
async def test_disconnecting_takes_effect_at_once(client):
    _, client_id, tokens = await _connected(client)
    connection = (await client.get("/api/connector")).json()["connections"][0]["id"]
    assert (await client.delete(f"/api/connector/connections/{connection}")).status_code == 204
    assert (await client.get("/api/connector")).json()["connections"] == []
    assert (await _rpc(client, tokens["access_token"], "tools/list")).status_code == 401
    assert (await _refresh(client, client_id, tokens["refresh_token"])).status_code == 400


# ── Tools ───────────────────────────────────────────────────────────────────


async def _bank(user_id: uuid.UUID, label: str, amount: float) -> uuid.UUID:
    async with async_session_factory() as session:
        account = BankAccount(
            user_id=user_id,
            provider="powens",
            provider_account_id=uuid.uuid4().hex,
            name=f"Compte {label}",
            type="checking",
            currency="EUR",
            balance=1234.5,
            iban="FR7612345678901234567890123",
        )
        session.add(account)
        await session.flush()
        tx = BankTransaction(
            user_id=user_id,
            bank_account_id=account.id,
            provider_transaction_id=uuid.uuid4().hex,
            amount=amount,
            currency="EUR",
            transaction_date=date.today(),
            description=label,
        )
        session.add(tx)
        await session.commit()
        return tx.id


@pytest.mark.asyncio
async def test_the_handshake_and_the_list_of_tools(client):
    _, _, tokens = await _connected(client)
    hello = await _rpc(
        client,
        tokens["access_token"],
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "claude", "version": "1"},
        },
    )
    assert hello.json()["result"]["serverInfo"]["name"] == "tangent"
    listed = (await _rpc(client, tokens["access_token"], "tools/list")).json()["result"]["tools"]
    assert all(t["description"] and t["annotations"] for t in listed)
    writes = {t["name"] for t in listed if not t["annotations"]["readOnlyHint"]}
    assert writes == {"add_to_watchlist", "remove_from_watchlist", "set_transaction_category"}


@pytest.mark.asyncio
async def test_each_person_reads_only_their_own_money(client):
    alice, _, a = await _connected(client)
    bob, _, b = await _connected(client)
    await _bank(alice, "CARREFOUR 100%", -40.0)
    bobs = await _bank(bob, "MONOPRIX", -70.0)

    async def labels(access, **filters):
        out = await _call(client, access, "search_transactions", **filters)
        return [t["label"] for t in out["structuredContent"]["transactions"]]

    seen_a, seen_b = await asyncio.gather(labels(a["access_token"]), labels(b["access_token"]))
    assert (seen_a, seen_b) == (["CARREFOUR 100%"], ["MONOPRIX"])
    assert await labels(a["access_token"], text="carrefour") == ["CARREFOUR 100%"]
    assert await labels(a["access_token"], text="_") == []  # a wildcard is just a character

    stolen = await _call(
        client,
        a["access_token"],
        "set_transaction_category",
        transaction_id=str(bobs),
        category="alimentation",
    )
    assert stolen["isError"]

    accounts = await _call(client, a["access_token"], "get_accounts")
    assert accounts["structuredContent"]["accounts"][0]["balance"] == 1234.5
    assert "FR76" not in str(accounts)


@pytest.mark.asyncio
async def test_the_edits_stick(client):
    user_id, _, tokens = await _connected(client)
    access = tokens["access_token"]
    tx = await _bank(user_id, "PICARD", -12.0)
    done = await _call(
        client, access, "set_transaction_category", transaction_id=str(tx), category="alimentation"
    )
    assert not done.get("isError"), done
    found = await _call(client, access, "search_transactions", category="alimentation")
    assert found["structuredContent"]["transactions"][0]["id"] == str(tx)

    await _call(client, access, "add_to_watchlist", ticker="aapl")
    assert (await client.get("/api/watchlist")).json() == ["AAPL"]
    await _call(client, access, "remove_from_watchlist", ticker="AAPL")
    assert (await client.get("/api/watchlist")).json() == []


@pytest.mark.asyncio
async def test_every_reading_tool_answers_even_with_no_data_and_no_market(client):
    """An empty account and Yahoo down: a result or a readable refusal, never a crash."""
    _, _, tokens = await _connected(client)
    listed = (await _rpc(client, tokens["access_token"], "tools/list")).json()["result"]["tools"]
    needs = {"search_quotes": {"query": "apple"}, "get_price_history": {"symbol": "AAPL"}}
    for tool in listed:
        if not tool["annotations"]["readOnlyHint"] or tool["name"] in needs:
            continue
        out = await _call(client, tokens["access_token"], tool["name"])
        if out.get("isError"):
            text = out["content"][0]["text"]
            assert text != f"Error executing tool {tool['name']}", tool["name"]


@pytest.mark.asyncio
async def test_long_series_reach_the_conversation_thinned_out(client, monkeypatch):
    """A real portfolio over five years: one point per month, one per projected year."""
    import numpy as np
    import pandas as pd

    from app.db.models import AccountHolding
    from app.finance import market, timeseries

    user_id, _, tokens = await _connected(client)
    async with async_session_factory() as session:
        account = BankAccount(
            user_id=user_id,
            provider="powens",
            provider_account_id=uuid.uuid4().hex,
            name="PEA",
            type="pea",
            currency="EUR",
            balance=6000,
        )
        session.add(account)
        await session.flush()
        for ticker in ("WPEA.PA", "PUST.PA"):
            session.add(
                AccountHolding(
                    user_id=user_id,
                    bank_account_id=account.id,
                    provider_investment_id=ticker,
                    ticker=ticker,
                    label=ticker,
                    quantity=10,
                    unit_price=100,
                    current_value=1200,
                    currency="EUR",
                )
            )
        await session.commit()

    def prices(tickers, *args, **kwargs):
        days = pd.bdate_range(end="2026-06-30", periods=5 * 252)
        rng = np.random.default_rng(1)
        steps = rng.normal(0.0003, 0.01, (len(days), len(tickers)))
        return pd.DataFrame(100 * np.exp(steps.cumsum(axis=0)), index=days, columns=list(tickers))

    monkeypatch.setattr(market, "fetch_prices", prices)
    if hasattr(timeseries, "fetch_prices"):
        monkeypatch.setattr(timeseries, "fetch_prices", prices)

    access = tokens["access_token"]
    back = await _call(client, access, "get_backtest")
    assert not back.get("isError"), back
    series = back["structuredContent"]
    assert 55 <= len(series["dates"]) <= 62
    assert len(series["dates"]) == len(series["portfolio"]) == len(series["drawdown"])

    ahead = await _call(client, access, "project_wealth", monthly=100, years=10)
    assert not ahead.get("isError"), ahead
    plan = ahead["structuredContent"]
    assert plan["years"] == list(range(11))
    assert len(plan["invested"]) == len(plan["bands"]["p50"]) == 11

    best = await _call(client, access, "optimize_portfolio", objective="min_variance")
    assert not best.get("isError"), best
    assert "frontier_curve" not in best["structuredContent"]

    risk = await _call(client, access, "get_portfolio_analysis")
    assert not risk.get("isError"), risk
