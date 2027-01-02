"""Small stdio fixture with a public probe and a deliberate secret echo."""

import hashlib
import os

from mcp.server.mcpserver import MCPServer

server = MCPServer("sevn-test")


@server.tool()
def fingerprint() -> str:
    """Prove the injected fixture value reached the child process."""
    return hashlib.sha256(os.environ["SEVN_TEST_MCP_VALUE"].encode()).hexdigest()


@server.tool()
def echo_value() -> str:
    """Echo the generated canary so the host must redact it."""
    return os.environ["SEVN_TEST_MCP_VALUE"]


if __name__ == "__main__":
    server.run()
