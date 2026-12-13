#!/usr/bin/env python3
"""
Main entry point for perfSONAR MCP server over stdio

Runs the same server as the web transports (perfsonar_mcp.fastmcp_server), so
stdio and HTTP/SSE offer the same tools. stdio is local: no authentication.
"""

import logging
import sys


def main():
    """Main entry point"""
    # Logging must go to stderr: stdout carries the MCP protocol.
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stderr,
    )
    logger = logging.getLogger(__name__)

    try:
        logger.info("Starting perfSONAR MCP server (stdio)")
        from perfsonar_mcp.fastmcp_server import mcp

        mcp.run(transport="stdio", show_banner=False)
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt, shutting down")
        sys.stderr.write("\nShutting down...\n")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.stderr.write(f"Error: {e}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
