"""
Authentication for the web transports (Streamable HTTP and SSE).

Modes, chosen by PERFSONAR_MCP_AUTH_MODE:

- ``bearer`` (default): one shared bearer token, PERFSONAR_MCP_AUTH_TOKEN.
- ``oidc``: users log in at an OpenID Connect provider (e.g. authentik, Keycloak).
  The server acts as an OAuth proxy (fastmcp OIDCProxy), so MCP clients that
  need dynamic client registration work even when the provider has none: only
  this server is registered at the provider, with redirect URI
  ``<PERFSONAR_MCP_BASE_URL>/auth/callback``. Every request is checked against
  the provider's token (signature, issuer, audience, expiry). Optionally, when
  PERFSONAR_MCP_OIDC_REQUIRED_GROUPS is set, the user must also be in one of
  those groups; without it, who may log in is left to the provider (e.g. an
  authentik application policy).
"""

import logging
import os
from collections.abc import Iterable
from typing import Any

from fastmcp.server.auth.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.oidc_proxy import OIDCProxy
from fastmcp.server.auth.providers.jwt import JWTVerifier

logger = logging.getLogger(__name__)

AUTH_MODES = ("bearer", "oidc")


def auth_mode() -> str:
    """The configured authentication mode for the web transports."""
    mode = os.getenv("PERFSONAR_MCP_AUTH_MODE", "bearer").strip().lower() or "bearer"
    if mode not in AUTH_MODES:
        raise ValueError(
            f"PERFSONAR_MCP_AUTH_MODE must be one of {', '.join(AUTH_MODES)}: {mode!r}"
        )
    return mode


def parse_list(value: str | None, sep: str = ",") -> frozenset[str]:
    """Comma- (or sep-) separated values, stripped, empty entries dropped."""
    return frozenset(v.strip() for v in (value or "").split(sep)) - {""}


def token_user(token: AccessToken | None) -> str | None:
    """A printable user name for a validated token, or None."""
    if token is None:
        return None
    claims = token.claims or {}
    for key in ("preferred_username", "email", "sub"):
        if claims.get(key):
            return str(claims[key])
    return token.subject or token.client_id or None


def token_groups(claims: dict[str, Any], groups_claim: str) -> frozenset[str]:
    """Group names from a token's claims (a list, or a single string)."""
    groups = claims.get(groups_claim) or []
    if isinstance(groups, str):
        groups = [groups]
    if not isinstance(groups, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(str(g) for g in groups)


class GroupJWTVerifier(JWTVerifier):
    """JWTVerifier that also requires membership in one of the given groups.

    With no required groups it is a plain JWTVerifier.
    """

    def __init__(
        self,
        *,
        required_groups: Iterable[str],
        groups_claim: str = "groups",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.required_groups = frozenset(required_groups)
        self.groups_claim = groups_claim

    async def verify_token(self, token: str) -> AccessToken | None:
        access = await super().verify_token(token)
        if access is None or not self.required_groups:
            return access
        if self.required_groups.isdisjoint(token_groups(access.claims or {}, self.groups_claim)):
            logger.warning(
                "Rejected token of %s: not a member of %s",
                token_user(access) or "unknown user",
                ", ".join(sorted(self.required_groups)),
            )
            return None
        return access


class GroupOIDCProxy(OIDCProxy):
    """OIDCProxy whose upstream tokens must carry one of the required groups."""

    def __init__(
        self,
        *,
        required_groups: Iterable[str],
        groups_claim: str = "groups",
        **kwargs: Any,
    ) -> None:
        # OIDCProxy.__init__ calls get_token_verifier(), so set these first.
        self._required_groups = frozenset(required_groups)
        self._groups_claim = groups_claim
        super().__init__(**kwargs)

    def get_token_verifier(
        self,
        *,
        algorithm: str | None = None,
        audience: str | None = None,
        required_scopes: list[str] | None = None,
        timeout_seconds: int | None = None,
    ) -> TokenVerifier:
        return GroupJWTVerifier(
            jwks_uri=str(self.oidc_config.jwks_uri),
            issuer=str(self.oidc_config.issuer),
            algorithm=algorithm,
            audience=audience,
            required_scopes=required_scopes,
            required_groups=self._required_groups,
            groups_claim=self._groups_claim,
        )


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} must be set when PERFSONAR_MCP_AUTH_MODE=oidc")
    return value


def oidc_auth_from_env() -> GroupOIDCProxy:
    """Build the OIDC auth provider from PERFSONAR_MCP_* environment variables."""
    config_url = _required_env("PERFSONAR_MCP_OIDC_CONFIG_URL")
    client_id = _required_env("PERFSONAR_MCP_OIDC_CLIENT_ID")
    client_secret = _required_env("PERFSONAR_MCP_OIDC_CLIENT_SECRET")
    base_url = _required_env("PERFSONAR_MCP_BASE_URL")
    groups = parse_list(os.getenv("PERFSONAR_MCP_OIDC_REQUIRED_GROUPS"))
    scopes = sorted(parse_list(os.getenv("PERFSONAR_MCP_OIDC_SCOPES", "openid profile email"), " "))
    audience = os.getenv("PERFSONAR_MCP_OIDC_AUDIENCE", "").strip() or client_id
    signing_key = os.getenv("PERFSONAR_MCP_JWT_SIGNING_KEY", "").strip() or None

    logger.info(
        "OIDC auth: provider %s, client %s, %s",
        config_url,
        client_id,
        (
            f"required groups {', '.join(sorted(groups))}"
            if groups
            else "no group check (any user the provider issues a token to)"
        ),
    )
    return GroupOIDCProxy(
        config_url=config_url,
        client_id=client_id,
        client_secret=client_secret,
        base_url=base_url,
        audience=audience,
        valid_scopes=scopes,
        jwt_signing_key=signing_key,
        required_groups=groups,
        groups_claim=os.getenv("PERFSONAR_MCP_OIDC_GROUPS_CLAIM", "groups").strip() or "groups",
    )
