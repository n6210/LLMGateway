from contextlib import asynccontextmanager
from mcp.server.mcpserver import MCPServer
from fastapi import FastAPI
from mcp.server.transport_security import TransportSecuritySettings

mcp = MCPServer("LLMGateway-test")

@mcp.tool()
def web_search(query: str, max_results: int = 5) -> str:
    """Search the web."""
    return f"results for {query} ({max_results})"

@asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        yield

app = FastAPI(lifespan=lifespan)
app.mount("/mcp", mcp.streamable_http_app(stateless_http=True, streamable_http_path="/", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)))

if __name__ == "__main__":
    from fastapi.testclient import TestClient

    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/mcp/", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "probe", "version": "0"}},
        })
        print("initialize:", response.status_code, response.text[:300].replace("\n", " "))
        response = client.post("/mcp/", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
        })
        print("tools/list:", response.status_code, response.text[:400].replace("\n", " "))
        response = client.post("/mcp/", headers=headers, json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "web_search", "arguments": {"query": "test", "max_results": 3}},
        })
        print("tools/call:", response.status_code, response.text[:400].replace("\n", " "))
