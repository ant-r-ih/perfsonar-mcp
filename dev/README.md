# Local development: OIDC login against a throwaway authentik

This runs perfsonar-mcp on `http://localhost:8000/mcp` with the OIDC login
(`PERFSONAR_MCP_AUTH_MODE=oidc`) against an authentik on `http://localhost:9000`.
It is for development only: the authentik is disposable and holds test users.

## 1. authentik

`dev/authentik/compose.yml` is authentik's compose file. The blueprint in
`dev/authentik/blueprints/` creates:

- group `ps-mcp-users`, user `alice` (member) and `bob` (not a member)
- a confidential OAuth2 provider and application `perfsonar-mcp`, limited to
  `ps-mcp-users` by a policy binding, with redirect URI
  `http://localhost:8000/auth/callback`

Create `dev/authentik/.env` (not in git). Passwords are generated and written
to the file only; nothing is printed:

```sh
cd dev/authentik
umask 077
{
  echo "COMPOSE_PROJECT_NAME=psmcp-authentik"
  echo "COMPOSE_PORT_HTTP=127.0.0.1:9000"
  echo "COMPOSE_PORT_HTTPS=127.0.0.1:9443"
  echo "PG_PASS=$(openssl rand -hex 24)"
  echo "AUTHENTIK_SECRET_KEY=$(openssl rand -hex 48)"
  echo "AUTHENTIK_BOOTSTRAP_PASSWORD=$(openssl rand -hex 12)"
  echo "AUTHENTIK_BOOTSTRAP_EMAIL=admin@localhost"
  echo "AUTHENTIK_ERROR_REPORTING__ENABLED=false"
  echo "AUTHENTIK_DISABLE_UPDATE_CHECK=true"
  echo "AUTHENTIK_DISABLE_STARTUP_ANALYTICS=true"
  # Required for a fresh install since 2026.11 (the server will not boot without it)
  echo "AUTHENTIK_WEB__BASE_URL=http://localhost:9000"
  echo "PSMCP_CLIENT_SECRET=$(openssl rand -hex 32)"
  echo "PSMCP_ALICE_PASSWORD=$(openssl rand -hex 12)"
  echo "PSMCP_BOB_PASSWORD=$(openssl rand -hex 12)"
} > .env
docker compose -f compose.yml -f compose.override.yml up -d
```

The admin user is `akadmin` with `AUTHENTIK_BOOTSTRAP_PASSWORD`; alice and bob
log in with `PSMCP_ALICE_PASSWORD` and `PSMCP_BOB_PASSWORD` from the same file.
To switch users in the browser, log out at
`http://localhost:9000/if/flow/default-invalidation-flow/` first.

## 2. perfsonar-mcp

```sh
cp dev/mcp.env.example dev/mcp.env   # then set your perfSONAR hosts, archive, ...
./dev/run-local.sh
```

`dev/mcp.env` is not in git. It is sourced by `sh`, so a password can be read
from a secret store with a command substitution instead of being written there.

## 3. MCP client

For example Claude Code:

```sh
claude mcp add --transport http perfsonar-local http://localhost:8000/mcp
```

Then authenticate from `/mcp`. Restarting the server ends the login; log in
again from `/mcp`.

What to try:

- alice can log in and use the tools; bob is refused by authentik (the
  application policy).
- Remove the policy binding in authentik and set
  `PERFSONAR_MCP_OIDC_REQUIRED_GROUPS=ps-mcp-users` in `dev/mcp.env`: bob now
  logs in at authentik but this server rejects his token.
- Every task carries `reference: {"perfsonar-mcp": {"tool", "user"}}` and the
  server logs an `audit:` line for each write tool.
