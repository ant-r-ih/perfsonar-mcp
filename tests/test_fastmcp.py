"""
Tests for FastMCP wrapper
"""

import httpx
import pytest


def test_fastmcp_import():
    """Test that FastMCP server module can be imported"""
    from perfsonar_mcp import fastmcp_server
    assert fastmcp_server.mcp is not None
    assert fastmcp_server.mcp.name == "perfsonar-mcp"


def test_fastmcp_server_object():
    """Test that FastMCP server object is properly configured"""
    from perfsonar_mcp.fastmcp_server import mcp
    assert mcp is not None
    assert mcp.name == "perfsonar-mcp"
    assert mcp.instructions is not None
    assert "perfSONAR" in mcp.instructions


@pytest.mark.asyncio
async def test_fastmcp_tools_registered():
    """Test that all tools are registered"""
    from perfsonar_mcp.fastmcp_server import mcp
    
    tools = await mcp.list_tools()
    tools_by_name = {tool.name: tool for tool in tools}
    
    # Check that all expected tools are registered
    expected_tools = [
        "query_measurements",
        "get_measurement_data",
        "get_throughput",
        "get_latency",
        "get_packet_loss",
        "get_available_event_types",
        "lookup_testpoints",
        "find_pscheduler_services",
        "schedule_throughput_test",
        "schedule_latency_test",
        "schedule_rtt_test",
        "get_test_status",
        "get_test_result",
        "schedule_trace_test",
        "get_schedule",
        "cancel_test",
    ]
    
    for tool in expected_tools:
        assert tool in tools_by_name, f"Tool {tool} not found in registered tools"


@pytest.mark.asyncio
async def test_fastmcp_resources_registered():
    """Test that resources are registered (esmond backend, the default)"""
    from perfsonar_mcp.fastmcp_server import mcp

    resources = await mcp.list_resources()
    assert any(str(resource.uri) == "perfsonar://archive" for resource in resources)


ESMOND_TOOLS = {
    "query_measurements",
    "get_measurement_data",
    "get_throughput",
    "get_latency",
    "get_packet_loss",
    "get_available_event_types",
}
OPENSEARCH_TOOLS = {"list_archive_hosts", "get_archive_results"}


@pytest.fixture
def backend(monkeypatch):
    """Select the archive backend from the environment, restore esmond after."""
    from perfsonar_mcp import fastmcp_server

    def select(url):
        if url:
            monkeypatch.setenv("PERFSONAR_ARCHIVE_URL", url)
        else:
            monkeypatch.delenv("PERFSONAR_ARCHIVE_URL", raising=False)
        return fastmcp_server.select_archive_tools()

    yield select
    monkeypatch.delenv("PERFSONAR_ARCHIVE_URL", raising=False)
    fastmcp_server.select_archive_tools()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url, name, shown, hidden",
    [
        (None, "esmond", ESMOND_TOOLS, OPENSEARCH_TOOLS),
        (" ", "esmond", ESMOND_TOOLS, OPENSEARCH_TOOLS),
        ("https://archive.example/opensearch", "opensearch", OPENSEARCH_TOOLS, ESMOND_TOOLS),
    ],
)
async def test_archive_tools_follow_the_backend(backend, url, name, shown, hidden):
    from perfsonar_mcp.fastmcp_server import mcp

    assert backend(url) == name
    tools = {t.name for t in await mcp.list_tools()}
    assert shown <= tools
    assert not (hidden & tools)
    # pScheduler tools are there with either backend
    assert {"schedule_rtt_test", "get_schedule", "cancel_test"} <= tools
    resources = {str(r.uri) for r in await mcp.list_resources()}
    assert ("perfsonar://archive" in resources) == (name == "esmond")


@pytest.mark.asyncio
async def test_switching_backends_back_and_forth(backend):
    from perfsonar_mcp.fastmcp_server import mcp

    backend("https://archive.example/opensearch")
    backend(None)
    tools = {t.name for t in await mcp.list_tools()}
    assert ESMOND_TOOLS <= tools and not (OPENSEARCH_TOOLS & tools)


def test_fastmcp_main():
    """Test that main function exists"""
    from perfsonar_mcp.fastmcp_server import main
    assert main is not None
    assert callable(main)


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize("token", [None, "", "   ", "not a bearer token"])
def test_web_transport_requires_configured_token(monkeypatch, transport, token):
    from perfsonar_mcp.fastmcp_server import mcp

    if token is None:
        monkeypatch.delenv("PERFSONAR_MCP_AUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("PERFSONAR_MCP_AUTH_TOKEN", token)

    with pytest.raises(ValueError, match="PERFSONAR_MCP_AUTH_TOKEN"):
        mcp.http_app(transport=transport)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transport", "method", "path"),
    [
        ("http", "POST", "/mcp"),
        ("http", "GET", "/mcp"),
        ("http", "DELETE", "/mcp"),
        ("sse", "GET", "/sse"),
        ("sse", "POST", "/messages/"),
    ],
)
async def test_web_transport_rejects_unauthenticated_requests(monkeypatch, transport, method, path):
    from perfsonar_mcp.fastmcp_server import mcp

    token = "test-fixture"
    monkeypatch.setenv("PERFSONAR_MCP_AUTH_TOKEN", token)
    app = mcp.http_app(transport=transport)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        scheme = "Bearer"
        for headers in (
            [],
            [("Authorization", f"{scheme} wrong-token")],
            [("Authorization", f"Basic {token}")],
            [("Authorization", f"{scheme} {token}")] * 2,
        ):
            response = await client.request(method, path, headers=headers)
            assert response.status_code == 401
            assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_web_transport_accepts_valid_bearer_token(monkeypatch):
    from perfsonar_mcp.fastmcp_server import mcp

    monkeypatch.setenv("PERFSONAR_MCP_AUTH_TOKEN", "test-fixture")
    monkeypatch.setenv("PERFSONAR_HOST", "perfsonar.example.com")
    app = mcp.http_app(transport="http", json_response=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        response = await client.post(
            "/mcp",
            headers={
                "Authorization": "bEaReR test-fixture",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "perfsonar-mcp"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
