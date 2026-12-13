from contextlib import asynccontextmanager
from mcp.server.mcpserver import MCPServer
from fastapi import FastAPI
from fastapi.testclient import TestClient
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

H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
with TestClient(app, raise_server_exceptions=False) as c:
    r = c.post("/mcp/", headers=H, json={"jsonrpc":"2.0","id":1,"method":"initialize",
        "params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"probe","version":"0"}}})
    print("initialize:", r.status_code, r.text[:300].replace("\n"," "))
    r2 = c.post("/mcp/", headers=H, json={"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}})
    print("tools/list:", r2.status_code, r2.text[:400].replace("\n"," "))
    r3 = c.post("/mcp/", headers=H, json={"jsonrpc":"2.0","id":3,"method":"tools/call",
        "params":{"name":"web_search","arguments":{"query":"test","max_results":3}}})
    print("tools/call:", r3.status_code, r3.text[:400].replace("\n"," "))
