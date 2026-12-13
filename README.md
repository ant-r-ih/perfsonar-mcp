# perfsonar-mcp

MCP (Model Context Protocol) server for perfSONAR - Query measurements, discover testpoints, and schedule network tests.

## 🚀 Features

### Measurement Archive Queries
- Query historical measurements with filters
- Get throughput, latency, and packet loss data
- Access raw time-series data with summaries
- Discover available measurement types

### Lookup Service Integration  
- Find perfSONAR testpoints globally
- Search by location (city, country)
- Locate pScheduler services for testing

### Test Scheduling (pScheduler)
- Schedule throughput tests (iperf3)
- Schedule latency tests (owping)
- Schedule RTT tests (ping)
- Monitor test status and retrieve results

## 📦 Installation

```bash
pip install -e .
```

For development with additional tools:

```bash
pip install -e '.[dev]'
```

## ⚙️ Configuration

Required environment variable:

```bash
export PERFSONAR_HOST=perfsonar.example.com
```

Optional:

```bash
export LOOKUP_SERVICE_URL=https://lookup.perfsonar.net/lookup
export PSCHEDULER_URL=https://perfsonar.example.com/pscheduler
export PSCHEDULER_ALLOWED_HOSTS=ps1.example.com,ps2.example.com
```

pScheduler runs a task on the host it is submitted to, so the scheduling tools
submit to the supplied source, or to the `PSCHEDULER_URL` host (by default
`PERFSONAR_HOST`) when no source is given; the destination is only the target
and need not be an allowed host. Results are read back from the host that ran
the test. Scheduling returns the task URL and the first run URL, and every task
carries a `reference` naming this server, the tool and (with OIDC) the user. The server only talks
to allowed pScheduler hosts: the `PSCHEDULER_URL` host plus the comma-separated
hostnames in `PSCHEDULER_ALLOWED_HOSTS`. Scheduling on any other host is
refused, and status and result URLs must be `https://<allowed host>/pscheduler/...`
(or use the `PSCHEDULER_URL` origin and base path, or be paths relative to it).
Entries are bare hostnames: no scheme, port, or path. Redirects, URL
credentials, query strings, and fragments are not accepted.

### Measurement archive

perfSONAR 5 archives results in OpenSearch; perfSONAR 4 used esmond. The
archive tools follow the configuration:

```bash
# perfSONAR 5: OpenSearch tools (list_archive_hosts, get_archive_results)
export PERFSONAR_ARCHIVE_URL=https://archive.example.com/opensearch
export PERFSONAR_ARCHIVE_USER=pscheduler_reader      # read-only perfSONAR account
export PERFSONAR_ARCHIVE_PASSWORD=...                 # from the archive's auth_setup.out
export PERFSONAR_ARCHIVE_CA_BUNDLE=/path/to/ca.pem    # optional, archive only
```

Without `PERFSONAR_ARCHIVE_URL` the esmond tools on `PERFSONAR_HOST` are offered
instead (perfSONAR 4.x). Only one set is offered at a time.
`PERFSONAR_ARCHIVE_CA_BUNDLE` is for an archive behind a private CA while the
testpoints use public certificates; without it the settings below apply.

### Web transport authentication

```bash
# Default: one shared bearer token
export PERFSONAR_MCP_AUTH_MODE=bearer
export PERFSONAR_MCP_AUTH_TOKEN=$(openssl rand -hex 32)

# Or: OpenID Connect login (authentik, Keycloak, ...)
export PERFSONAR_MCP_AUTH_MODE=oidc
export PERFSONAR_MCP_OIDC_CONFIG_URL=https://idp.example.com/application/o/perfsonar-mcp/.well-known/openid-configuration
export PERFSONAR_MCP_OIDC_CLIENT_ID=perfsonar-mcp
export PERFSONAR_MCP_OIDC_CLIENT_SECRET=...
export PERFSONAR_MCP_BASE_URL=https://mcp.example.com       # this server, as clients reach it
export PERFSONAR_MCP_OIDC_REQUIRED_GROUPS=perfsonar-operators  # optional extra group check
```

With OIDC this server is the OAuth endpoint for MCP clients (dynamic client
registration and client ID metadata documents work even when the provider has
neither), and the provider needs a single confidential client with redirect URI
`<PERFSONAR_MCP_BASE_URL>/auth/callback` and the authorization code and refresh
token grants. Without `PERFSONAR_MCP_OIDC_REQUIRED_GROUPS`, who may log in is left
to the provider (for example an application policy). stdio needs no
authentication. [dev/README.md](dev/README.md) runs the login against a
throwaway local authentik.

HTTPS certificate verification is enabled by default for the archive, lookup service, and
pScheduler clients. To trust a custom CA, set `PERFSONAR_CA_BUNDLE` to the path of a PEM CA
bundle; it replaces the default CA bundle. Alternatively, HTTPX's `SSL_CERT_FILE` and
`SSL_CERT_DIR` environment variables can configure its default trust store.

For exceptional situations only, set `PERFSONAR_TLS_VERIFY=false` to disable certificate
and hostname verification for all three clients. This makes HTTPS vulnerable to interception
and ignores `PERFSONAR_CA_BUNDLE`. The default is `true`; accepted values are `true`/`false`,
`1`/`0`, `yes`/`no`, and `on`/`off` (case-insensitive). Invalid values cause an error.

## 🏃 Usage

### Local (stdio transport)

Standard MCP stdio transport for local AI clients:

```bash
python -m perfsonar_mcp
# or
perfsonar-mcp
```

### Web Access (SSE/HTTP transport)

FastMCP supports SSE (Server-Sent Events) and Streamable HTTP. Both require
`PERFSONAR_MCP_AUTH_TOKEN` at startup. Send the token in the `Authorization`
header using the `Bearer` scheme on every request. The stdio server does not
require a token.

```bash
export PERFSONAR_HOST=perfsonar.example.com
export PERFSONAR_MCP_AUTH_TOKEN="$(openssl rand -hex 32)"

# Streamable HTTP at http://127.0.0.1:8000/mcp
fastmcp run src/perfsonar_mcp/fastmcp_server.py --transport http --host 127.0.0.1 --port 8000
```

For SSE, use `--transport sse` and connect to `http://127.0.0.1:8000/sse`.
Keep the token secret and use HTTPS for remote clients. See [Deployment](DEPLOYMENT.md)
for secret configuration and reverse proxy guidance.

### Docker

```bash
export PERFSONAR_MCP_AUTH_TOKEN="$(openssl rand -hex 32)"
docker-compose up -d
```

Compose publishes Streamable HTTP on `127.0.0.1:8000` only.

### Kubernetes

Create the `perfsonar-mcp-auth` Secret in the release namespace as shown in the
[Helm deployment guide](DEPLOYMENT.md#kubernetes-with-helm), then install the chart in that namespace:

```bash
helm install perfsonar-mcp ./helm/perfsonar-mcp \
  --namespace perfsonar \
  --set config.perfsonarHost=perfsonar.example.com
```

## 🤖 Claude Desktop Integration

Add to your `claude_desktop_config.json`:

**macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`  
**Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "perfsonar": {
      "command": "python",
      "args": ["-m", "perfsonar_mcp"],
      "env": {
        "PERFSONAR_HOST": "your-perfsonar-host.example.com"
      }
    }
  }
}
```

For web-based access, use an MCP client that can send a custom bearer
`Authorization` header. See [Examples](EXAMPLES.md#web-server-setup-ssehttp).

## 🔧 Available Tools

### Measurement Archive, perfSONAR 5 / OpenSearch (2, with `PERFSONAR_ARCHIVE_URL`)
- `list_archive_hosts` - Host names as recorded, with result counts
- `get_archive_results` - Recent throughput / rtt / latencybg / trace results with a summary

### Measurement Archive, perfSONAR 4 / esmond (6, without `PERFSONAR_ARCHIVE_URL`)
- `query_measurements` - Search measurements
- `get_throughput` - Throughput data
- `get_latency` - Latency data
- `get_packet_loss` - Packet loss data
- `get_measurement_data` - Raw time-series
- `get_available_event_types` - List types

### Lookup Service (2)
- `lookup_testpoints` - Find testpoints
- `find_pscheduler_services` - Find pScheduler

### pScheduler (8)
- `schedule_throughput_test` - Run throughput test (`ipVersion` 4/6, `parallel` 1-16 streams; default slip 30 min)
- `schedule_latency_test` - Run latency test (`ipVersion`)
- `schedule_rtt_test` - Run RTT (ping) test from a source (`ipVersion`)
- `schedule_trace_test` - Run traceroute from a source (`ipVersion`)
- `get_schedule` - Upcoming runs on a host (avoid overlapping regular tests)
- `cancel_test` - Cancel a task
- `get_test_status` - Check status; `errors` says why a run failed or never started
- `get_test_result` - Short summary (Mbps as received, ms, hops); `full` for the whole measurement

Status and result take a run URL or a task URL (its latest run). With a remote
participant the first run can take several seconds to appear; the scheduling
tools wait up to 30 s for it and otherwise return only the task URL.

A busy node (public nodes run throughput tests every few minutes) can make a
run a "Non-Starter" ("too many scheduling conflicts"): schedule it again with a
longer slip or a shorter duration. On a long path one TCP stream is often
limited by the receiver's window (window / RTT); use `parallel` to see what
the path carries.

## 💡 Example Queries

Ask Claude:

> "Find perfSONAR testpoints in Europe"

> "Schedule a 30-second throughput test to host.example.com"

> "Get hourly throughput averages between host1 and host2 for the last week"

## 🏗️ Architecture

### Standard MCP (stdio)
```
AI Agent (Claude)
    ↓ MCP Protocol (stdio)
perfSONAR MCP Server (Python)
    ├── Measurement Archive Client
    ├── Lookup Service Client  
    └── pScheduler Client
        ↓
    perfSONAR Services
```

### Web-Accessible MCP (SSE/HTTP)
```
Web Clients / AI Agents
    ↓ HTTP/SSE
FastMCP Web Server (uvicorn)
    ↓ MCP Protocol
perfSONAR MCP Server (Python)
    ├── Measurement Archive Client
    ├── Lookup Service Client  
    └── pScheduler Client
        ↓
    perfSONAR Services
```

Both transports run the same FastMCP server (`perfsonar_mcp.fastmcp_server`), so
they expose the same tools and capabilities. The web transport enables:
- Remote access from any HTTP client
- Multiple concurrent connections
- Integration with web-based AI applications
- RESTful API-like access patterns

## 🛠️ Development

### Logging

The server includes comprehensive logging for development and debugging. By default, logs are written to stderr at INFO level.

To enable DEBUG logging for more detailed output:

```python
import logging
logging.basicConfig(level=logging.DEBUG)
```

Or set the log level via environment variable:

```bash
export PYTHONLOGLEVEL=DEBUG
python -m perfsonar_mcp
```

Log output includes:
- Server initialization and configuration
- API requests and responses
- Tool invocations with arguments
- Error details with stack traces

### DevContainer

Open in VS Code → Reopen in Container

### Local Development

```bash
# Install with dev dependencies
pip install -e '.[dev]'

# Format code
black src/perfsonar_mcp/

# Lint code
ruff check src/perfsonar_mcp/

# Type check
mypy src/perfsonar_mcp/

# Run tests
pytest tests/

# Scan Python code for security issues
bandit -r src/
```

### CI and container releases

GitHub Actions runs the unit tests and a Bandit security scan before building
the container on branch pushes and pull requests. Pushing a tag beginning with
`v` (for example, `v1.0.0`) runs both checks and publishes the image as
`ghcr.io/perfsonar/perfsonar-mcp:v1.0.0` if they pass. The workflow uses
`GITHUB_TOKEN` with package write permission; package visibility and access
are managed in GitHub Packages. Bandit findings fail the check. The workflow
does not update a `latest` tag.

## 📚 Documentation

- [Deployment Guide](DEPLOYMENT.md)
- [Examples](EXAMPLES.md)
- [Contributing](CONTRIBUTING.md)

## 🌐 Resources

- [perfSONAR Docs](https://docs.perfsonar.net/)
- [MCP Protocol](https://modelcontextprotocol.io/)

## 📄 License

Licensed under the [Apache License, Version 2.0](LICENSE).
