"""
Tests for OIDC authentication (perfsonar_mcp.auth)
"""

import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from perfsonar_mcp.auth import (
    GroupJWTVerifier,
    auth_mode,
    oidc_auth_from_env,
    parse_list,
    token_groups,
)

ISSUER = "https://idp.example.org/application/o/perfsonar-mcp/"
AUDIENCE = "perfsonar-mcp"


@pytest.fixture(scope="module")
def keys():
    return RSAKeyPair.generate()


def verifier(keys, groups=("ps-mcp-users",), claim="groups"):
    return GroupJWTVerifier(
        public_key=keys.public_key,
        issuer=ISSUER,
        audience=AUDIENCE,
        required_groups=groups,
        groups_claim=claim,
    )


def token(keys, **claims):
    return keys.create_token(
        subject="u1",
        issuer=ISSUER,
        audience=AUDIENCE,
        additional_claims={"preferred_username": "alice", **claims},
    )


@pytest.mark.asyncio
async def test_member_is_accepted(keys):
    access = await verifier(keys).verify_token(token(keys, groups=["other", "ps-mcp-users"]))
    assert access is not None
    assert access.claims["preferred_username"] == "alice"


@pytest.mark.asyncio
async def test_any_of_several_groups_is_enough(keys):
    v = verifier(keys, groups=("a", "b"))
    assert await v.verify_token(token(keys, groups=["b"])) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("groups", [[], ["other"], None, 42, {"ps-mcp-users": True}])
async def test_non_member_is_rejected(keys, groups):
    claims = {} if groups is None else {"groups": groups}
    assert await verifier(keys).verify_token(token(keys, **claims)) is None


@pytest.mark.asyncio
async def test_group_as_single_string(keys):
    assert await verifier(keys).verify_token(token(keys, groups="ps-mcp-users")) is not None


@pytest.mark.asyncio
async def test_custom_groups_claim(keys):
    v = verifier(keys, claim="roles")
    assert await v.verify_token(token(keys, roles=["ps-mcp-users"])) is not None
    assert await v.verify_token(token(keys, groups=["ps-mcp-users"])) is None


@pytest.mark.asyncio
async def test_signature_issuer_audience_still_checked(keys):
    other = RSAKeyPair.generate()
    v = verifier(keys)
    member = {"groups": ["ps-mcp-users"]}
    assert await v.verify_token(token(other, **member)) is None
    bad_iss = keys.create_token(
        issuer="https://evil.example/", audience=AUDIENCE, additional_claims=member
    )
    assert await v.verify_token(bad_iss) is None
    bad_aud = keys.create_token(issuer=ISSUER, audience="someone-else", additional_claims=member)
    assert await v.verify_token(bad_aud) is None
    expired = keys.create_token(
        issuer=ISSUER, audience=AUDIENCE, expires_in_seconds=-60, additional_claims=member
    )
    assert await v.verify_token(expired) is None


@pytest.mark.asyncio
async def test_no_required_groups_means_no_group_check(keys):
    v = verifier(keys, groups=())
    assert await v.verify_token(token(keys)) is not None
    assert await v.verify_token(token(keys, groups=["other"])) is not None
    # signature is still checked
    assert await v.verify_token(token(RSAKeyPair.generate())) is None


def test_token_groups_and_parse_list():
    assert token_groups({"groups": ["a", "b"]}, "groups") == {"a", "b"}
    assert token_groups({}, "groups") == frozenset()
    assert parse_list(" a, ,b ,") == {"a", "b"}
    assert parse_list("openid  profile", " ") == {"openid", "profile"}


def test_auth_mode(monkeypatch):
    monkeypatch.delenv("PERFSONAR_MCP_AUTH_MODE", raising=False)
    assert auth_mode() == "bearer"
    monkeypatch.setenv("PERFSONAR_MCP_AUTH_MODE", " OIDC ")
    assert auth_mode() == "oidc"
    monkeypatch.setenv("PERFSONAR_MCP_AUTH_MODE", "token")
    with pytest.raises(ValueError, match="PERFSONAR_MCP_AUTH_MODE"):
        auth_mode()


@pytest.mark.parametrize(
    "missing",
    [
        "PERFSONAR_MCP_OIDC_CONFIG_URL",
        "PERFSONAR_MCP_OIDC_CLIENT_ID",
        "PERFSONAR_MCP_OIDC_CLIENT_SECRET",
        "PERFSONAR_MCP_BASE_URL",
    ],
)
def test_oidc_env_required(monkeypatch, missing):
    env = {
        "PERFSONAR_MCP_OIDC_CONFIG_URL": "https://idp.example.org/.well-known/openid-configuration",
        "PERFSONAR_MCP_OIDC_CLIENT_ID": "perfsonar-mcp",
        "PERFSONAR_MCP_OIDC_CLIENT_SECRET": "s3cret",
        "PERFSONAR_MCP_BASE_URL": "https://mcp.example.org",
        "PERFSONAR_MCP_OIDC_REQUIRED_GROUPS": "ps-mcp-users",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv(missing, " ")
    with pytest.raises(ValueError, match=missing):
        oidc_auth_from_env()
