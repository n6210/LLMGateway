import runpy
from pathlib import Path

from fastapi.testclient import TestClient


def test_mcp_prototype_app_starts_after_import():
    from mcpproto.proto import app

    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(
            "/mcp/",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                           "clientInfo": {"name": "test", "version": "1"}},
            },
        )

    assert response.status_code == 200
    assert "LLMGateway-test" in response.text


def test_mcp_prototype_probe_runs_as_script(capsys):
    prototype = Path(__file__).resolve().parents[1] / "mcpproto" / "proto.py"
    runpy.run_path(str(prototype), run_name="__main__")

    output = capsys.readouterr().out
    assert "initialize: 200" in output
    assert "tools/list: 200" in output
    assert "tools/call: 200" in output
