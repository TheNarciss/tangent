"""Where the connector lives on the site (ADR-040).

- `/api/mcp`                     the MCP endpoint, the address given to Claude
- `/api/connector/{authorize,token,register,revoke}`   the OAuth endpoints
- `/.well-known/oauth-*`         where a client finds out about both

Stateless, answers in plain JSON: a restart or a deploy loses no session, and
nothing streams through the middlewares and proxies in front.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.auth.routes import build_resource_metadata_url, create_auth_routes
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.routing import Route

from ..auth.app_router import BACKEND_URL
from . import tools
from .oauth import RESOURCE_URL, SCOPE, TangentOAuthProvider

logger = logging.getLogger(__name__)

MCP_PATH = "/api/mcp"
OAUTH_PREFIX = "/api/connector"
ISSUER = AnyHttpUrl(f"{BACKEND_URL}{OAUTH_PREFIX}")

_provider = TangentOAuthProvider()

server = MCPServer(
    name="tangent",
    title="Tangent",
    description="Your wealth, spending and portfolio analysis from Tangent.",
    instructions=tools.INSTRUCTIONS,
    website_url=BACKEND_URL,
    token_verifier=_provider,
    auth=AuthSettings(
        issuer_url=ISSUER,
        resource_server_url=AnyHttpUrl(RESOURCE_URL),
        required_scopes=[SCOPE],
        scopes_supported=[SCOPE],
        validate_token_resource=True,
    ),
    log_level=None,  # logging_config.py is in charge
    subscriptions=False,
)
tools.register(server)

_mcp_app = server.streamable_http_app(
    streamable_http_path=MCP_PATH,
    stateless_http=True,
    json_response=True,
    # DNS rebinding targets servers that trust whoever reaches them; this one
    # answers nobody without a bearer token.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def routes() -> list[Route]:
    """Every route of the connector, at its full path. None without HTTPS, which OAuth requires."""
    if ISSUER.scheme != "https" and ISSUER.host not in ("localhost", "127.0.0.1"):
        logger.warning("Claude connector off: BACKEND_URL is not HTTPS (%s)", BACKEND_URL)
        return []
    oauth = create_auth_routes(
        _provider,
        ISSUER,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
        ),
        revocation_options=RevocationOptions(enabled=True),
    )
    placed = [
        Route(
            # RFC 8414: the well-known part goes before the issuer's own path.
            f"{r.path}{OAUTH_PREFIX}"
            if r.path.startswith("/.well-known/")
            else f"{OAUTH_PREFIX}{r.path}",
            endpoint=r.endpoint,
            methods=list(r.methods or []),
        )
        for r in oauth
    ]
    resource_metadata = build_resource_metadata_url(AnyHttpUrl(RESOURCE_URL)).path or ""
    return [
        *placed,
        Route(MCP_PATH, endpoint=_mcp_app),
        Route(resource_metadata, endpoint=_mcp_app),
    ]


@asynccontextmanager
async def running() -> AsyncIterator[None]:
    """The MCP endpoint only answers inside this: part of the app's lifespan."""
    async with server.session_manager.run():
        yield
