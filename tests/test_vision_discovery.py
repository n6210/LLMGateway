"""Vision metadata for llama.cpp models exposed through Ollama discovery."""

import hashlib

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def catalog_client(wg, monkeypatch):
    catalog = []
    state = {"error": False}
    cfg = {
        "server": {},
        "backends": {"llama": {"type": "openai", "base_url": "http://llama/v1"}},
    }
    monkeypatch.setattr(wg, "CFG", cfg)

    async def no_thinking(*args):
        return {}

    monkeypatch.setattr(wg, "_llama_thinking", no_thinking)
    original_client = httpx.AsyncClient

    def handle(request):
        assert request.url.host == "llama"
        assert request.url.path == "/v1/models"
        if state["error"]:
            raise httpx.ConnectError("unavailable", request=request)
        return httpx.Response(200, json={"data": catalog})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    return TestClient(wg.app), catalog, state


@pytest.mark.parametrize("entry, expected", [
    ({"id": "model", "architecture": {"input_modalities": ["text", "image"]}}, True),
    ({"id": "model", "architecture": {"input_modalities": ["text"]}}, False),
    ({"id": "model"}, False),
    ({"id": "other", "architecture": {"input_modalities": ["image"]}}, False),
    ({"id": "model", "architecture": {"input_modalities": "image"}}, False),
    ({"id": "actual", "aliases": ["model"], "architecture": {"input_modalities": ["image"]}}, True),
])
def test_show_reports_vision_only_for_matching_model(catalog_client, entry, expected):
    client, catalog, _ = catalog_client
    catalog.append(entry)
    response = client.post("/api/show", json={"model": "llama/model"})
    assert response.status_code == 200
    assert ("vision" in response.json()["capabilities"]) is expected


def test_show_works_when_model_catalog_unavailable(catalog_client):
    client, _, state = catalog_client
    state["error"] = True
    response = client.post("/api/show", json={"model": "llama/model"})
    assert response.status_code == 200
    assert "vision" not in response.json()["capabilities"]


def test_show_does_not_guess_when_alias_is_ambiguous(catalog_client):
    client, catalog, _ = catalog_client
    catalog.extend([
        {"id": "one", "aliases": ["model"], "architecture": {"input_modalities": ["image"]}},
        {"id": "two", "aliases": ["model"], "architecture": {"input_modalities": ["text"]}},
    ])
    response = client.post("/api/show", json={"model": "llama/model"})
    assert "vision" not in response.json()["capabilities"]


def test_show_prefers_exact_id_over_alias(catalog_client):
    client, catalog, _ = catalog_client
    catalog.extend([
        {"id": "other", "aliases": ["model"], "architecture": {"input_modalities": ["image"]}},
        {"id": "model", "architecture": {"input_modalities": ["text"]}},
    ])
    response = client.post("/api/show", json={"model": "llama/model"})
    assert "vision" not in response.json()["capabilities"]


def test_tags_digest_changes_when_vision_changes(catalog_client):
    client, catalog, _ = catalog_client
    model = {"id": "model", "architecture": {"input_modalities": ["text"]}}
    catalog.append(model)

    def digest():
        return client.get("/api/tags").json()["models"][0]["digest"]

    before = digest()
    assert before == digest()
    assert before != "sha256:" + hashlib.sha256(b"model").hexdigest()
    model["architecture"]["input_modalities"].append("image")
    assert digest() != before
