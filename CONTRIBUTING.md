# Contributing to perfSONAR MCP

Thank you for your interest in contributing to the perfSONAR MCP server!

## Development Setup

1. Clone the repository:
```bash
git clone https://github.com/ajragusa/perfsonar-mcp.git
cd perfsonar-mcp
```

2. Install dependencies:
```bash
pip install -e '.[dev]'
```

3. Run tests:
```bash
pytest tests/
```

## Project Structure

```
perfsonar-mcp/
├── src/
│   └── perfsonar_mcp/        # Python implementation
│       ├── __init__.py       # Package initialization
│       ├── __main__.py       # stdio entry point (runs fastmcp_server)
│       ├── fastmcp_server.py # MCP server: tools and resources, all transports
│       ├── client.py         # Measurement archive client
│       ├── lookup.py         # Lookup service client
│       ├── pscheduler.py     # pScheduler client
│       ├── tls.py            # TLS verification settings
│       └── types.py          # Type definitions
├── tests/                    # pytest suite
├── helm/                     # Kubernetes Helm chart
├── .devcontainer/            # VS Code DevContainer
├── Dockerfile                # Production Docker image
├── docker-compose.yml        # Local deployment
├── pyproject.toml           # Python package config
├── README.md                # Main documentation
├── DEPLOYMENT.md            # Deployment guide
├── EXAMPLES.md              # Usage examples
└── CONTRIBUTING.md          # This file
```

## Development Workflow

### Making Changes

1. Create a feature branch:
```bash
git checkout -b feature/your-feature-name
```

2. Make your changes in the `src/perfsonar_mcp/` directory

3. Format and test:
```bash
black src/perfsonar_mcp/
ruff check src/perfsonar_mcp/
mypy src/perfsonar_mcp/
pytest tests/
```

4. Commit your changes with clear messages:
```bash
git commit -m "Add feature: description"
```

### Code Style

- Use Python 3.10+ features
- Follow PEP 8 style guidelines
- Use Black for code formatting (line length: 100)
- Add docstrings for public APIs
- Use descriptive variable and function names
- Keep functions focused and single-purpose
- Use async/await for all I/O operations

### Type Safety

- All code must pass mypy strict type checking
- Use Pydantic models for data validation
- Add type hints to all function signatures
- Use Optional[] for nullable types
- Export types from `types.py`

## Testing

Currently, the project has basic tests in `tests/test_basic.py`:

1. Integration tests require a running perfSONAR instance
2. Unit tests can mock the httpx client
3. Add new test files in `tests/` directory

### Running Tests

```bash
# Run all tests
pytest tests/ -v

# Run with coverage
pytest tests/ --cov=perfsonar_mcp --cov-report=html

# Run specific test
pytest tests/test_basic.py::test_imports -v
```

### Manual Testing

To test against a real perfSONAR instance:

```bash
export PERFSONAR_HOST=your-perfsonar-host.example.com
python -m perfsonar_mcp
```

Then use an MCP client (like Claude Desktop) to interact with the server.

## Adding New Tools

Tools and resources are defined once, in `fastmcp_server.py`, and offered on
every transport (stdio, HTTP and SSE). FastMCP builds each tool's schema from
the function's signature and docstring.

To add a new tool:

1. Add a method to the appropriate client (`client.py`, `lookup.py`, or `pscheduler.py`)
2. Add an `@mcp.tool()` function to `fastmcp_server.py` that calls it
3. Add a Pydantic model to `types.py` if needed
4. Update the README with the new tool documentation
5. Add tests for the new functionality

Example:
```python
@mcp.tool()
async def my_new_tool(param1: str, param2: Optional[int] = None) -> str:
    """What this tool does.

    Args:
        param1: Description of param1
        param2: Description of param2

    Returns:
        JSON string with the result
    """
    result = await pscheduler_client.my_new_method(param1, param2)
    return json.dumps(result, indent=2)
```

## Adding New Resources

To add a new resource, add an `@mcp.resource("perfsonar://...")` function to
`fastmcp_server.py` that returns its content.

## perfSONAR API Coverage

The perfSONAR API has many endpoints. Currently supported:
- ✅ Query measurements (esmond archive)
- ✅ Get time-series data
- ✅ Throughput measurements
- ✅ Latency measurements
- ✅ Packet loss measurements
- ✅ Event type discovery
- ✅ Lookup service (testpoint discovery)
- ✅ pScheduler (test scheduling)

Not yet implemented (contributions welcome):
- ⬜ Traceroute data
- ⬜ Path MTU data
- ⬜ Historical data export
- ⬜ Custom time range queries
- ⬜ Multiple archive support

## Pull Request Process

1. Update the README.md with details of changes if applicable
2. Update EXAMPLES.md if adding new functionality
3. Ensure all tests pass
4. Run linters and formatters
5. Request review from maintainers

## Questions or Issues?

- Open an issue on GitHub for bugs or feature requests
- Tag issues appropriately (bug, enhancement, question, etc.)
- Provide clear reproduction steps for bugs
- Include perfSONAR version and environment details

## License

By contributing, you agree that your contributions will be licensed under the Apache License, Version 2.0.
