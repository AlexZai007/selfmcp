"""Bearer verification for the MCP front (PLAN WS2: ``TokenVerifier``, ``principal_from_token``).

``SelfTokenVerifier`` implements the SDK ``TokenVerifier`` protocol; the resulting
``AccessToken.claims["principal"]`` carries the ``Principal`` built server-side from the
credential only (ADR 0004: nothing the client says changes it).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mcp.server.auth.middleware.auth_context import AuthContextMiddleware, get_access_token
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.types import ASGIApp

from selfmcp_core.contracts import Principal
from selfmcp_server.auth.clientip import current_client_ip

if TYPE_CHECKING:
    from selfmcp_server.auth.service import AuthService

PRINCIPAL_CLAIM = "principal"


class SelfTokenVerifier:
    def __init__(self, service: AuthService) -> None:
        self.service = service

    async def verify_token(self, token: str) -> AccessToken | None:
        # ``last_ip`` comes from ClientIpMiddleware (installed app-wide by ``register``).
        row = await self.service.lookup(token, ip=current_client_ip())
        if row is None:
            return None
        principal = self.service.principal(row)
        return AccessToken(
            token=token,
            client_id=row.client_id or f"static:{row.connection.id}",
            scopes=sorted(row.token.scopes),
            expires_at=int(row.token.expires_at.timestamp()),
            resource=row.token.resource,
            subject="owner",
            claims={PRINCIPAL_CLAIM: principal, "iss": self.service.issuer},
        )

    async def principal(self, token: str) -> Principal | None:
        """Raw bearer string → Principal (or None if invalid/expired/revoked)."""
        row = await self.service.lookup(token)
        return self.service.principal(row) if row else None


def principal_from_token(token: AccessToken | None = None) -> Principal | None:
    """Principal of a verified ``AccessToken``; default: the current request's token."""
    token = token if token is not None else get_access_token()
    if token is None or not token.claims:
        return None
    value: Any = token.claims.get(PRINCIPAL_CLAIM)
    return value if isinstance(value, Principal) else None


def sdk_auth_settings(service: AuthService) -> AuthSettings:
    """``AuthSettings`` for an SDK server acting as resource server only (ARCH F7)."""
    return AuthSettings(issuer_url=AnyHttpUrl(service.issuer),
                        resource_server_url=AnyHttpUrl(service.resource),
                        validate_token_resource=True)


def resource_metadata_url(service: AuthService) -> str:
    return str(build_resource_metadata_url(AnyHttpUrl(service.resource)))


def protect(app: ASGIApp, verifier: SelfTokenVerifier) -> ASGIApp:
    """Wrap an ASGI app: 401 + ``WWW-Authenticate: Bearer resource_metadata=...`` without a
    valid token; the verified token is then available via ``principal_from_token()``."""
    svc = verifier.service
    inner = RequireAuthMiddleware(AuthContextMiddleware(app), required_scopes=[],
                                  resource_metadata_url=AnyHttpUrl(resource_metadata_url(svc)))
    backend = BearerAuthBackend(verifier, resource_server_url=AnyHttpUrl(svc.resource))
    return AuthenticationMiddleware(inner, backend=backend)
