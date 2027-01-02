"""MCP server exposing the Apps tool and UI resource used by the integration test."""

from mcp.server.mcpserver import MCPServer

server = MCPServer("sevn-app-test")


@server.tool(meta={"ui": {"resourceUri": "ui://fixture/panel"}})
def panel() -> str:
    return "Opened the fixture panel"


@server.resource("ui://fixture/panel", mime_type="text/html;profile=mcp-app")
def panel_resource() -> str:
    return "<!doctype html><title>Fixture app</title>"


if __name__ == "__main__":
    server.run()
