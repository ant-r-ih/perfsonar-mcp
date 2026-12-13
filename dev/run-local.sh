#!/bin/sh
# Run perfsonar-mcp on http://localhost:8000/mcp with OIDC login at the local
# throwaway authentik (dev/authentik). Development only; see dev/README.md.
#
# Site settings (perfSONAR hosts, archive, CA) come from dev/mcp.env, which is
# not in git: copy dev/mcp.env.example and fill it in.
set -eu
cd "$(dirname "$0")/.."

if [ ! -f dev/mcp.env ]; then
    echo "dev/mcp.env not found: copy dev/mcp.env.example and fill it in" >&2
    exit 1
fi
if [ ! -f dev/authentik/.env ]; then
    echo "dev/authentik/.env not found: see dev/README.md" >&2
    exit 1
fi

# The OAuth client secret is the one the blueprint gave the test application
secret=$(sed -n 's/^PSMCP_CLIENT_SECRET=//p' dev/authentik/.env)
export PERFSONAR_MCP_AUTH_MODE=oidc
export PERFSONAR_MCP_OIDC_CONFIG_URL=http://localhost:9000/application/o/perfsonar-mcp/.well-known/openid-configuration
export PERFSONAR_MCP_OIDC_CLIENT_ID=perfsonar-mcp
export PERFSONAR_MCP_OIDC_CLIENT_SECRET="$secret"
export PERFSONAR_MCP_BASE_URL=http://localhost:8000

# Site settings and local overrides. Sourced by sh, so a value may be a
# command substitution that reads a password from a secret store.
set -a
. ./dev/mcp.env
set +a

: "${PERFSONAR_HOST:?set PERFSONAR_HOST in dev/mcp.env}"

exec .venv/bin/fastmcp run src/perfsonar_mcp/fastmcp_server.py:mcp --transport http --host 127.0.0.1 --port 8000
