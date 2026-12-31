"""Testy czystych funkcji pomocniczych — bez sieci i bez live serwisu."""

import ipaddress
import json
import logging

import pytest


@pytest.mark.parametrize("logger_name", ["httpx", "uvicorn.access"])
@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize("path, status, quiet", [
    ("/props?model=org%2Fmodel&autoload=false", 400, True),
    ("/props?autoload=false", 200, False),
    ("/props?autoload=true", 400, False),
    ("/models?autoload=false", 400, False),
])
def test_props_probe_log_level(wg, logger_name, level, path, status, quiet):
    logger = logging.getLogger(logger_name)
    if logger_name == "httpx":
        message = 'HTTP Request: %s %s "%s %d %s"'
        args = ("GET", f"http://backend{path}", "HTTP/1.1", status, "response")
    else:
        message = '%s - "%s %s HTTP/%s" %d'
        args = ("127.0.0.1:1234", "GET", f"/ui/llama{path}", "1.1", status)
    record = logger.makeRecord(logger_name, logging.INFO, __file__, 1, message, args, None)

    original_level = logger.level
    try:
        logger.setLevel(level)
        assert bool(logger.filter(record)) == (not quiet or level == logging.DEBUG)
    finally:
        logger.setLevel(original_level)
    assert record.levelno == (logging.DEBUG if quiet else logging.INFO)


# --- _backend_prefix --------------------------------------------------------

def test_backend_prefix_default_uses_key(wg):
    assert wg._backend_prefix("llamaL", {}) == "llamaL/"


def test_backend_prefix_custom(wg):
    assert wg._backend_prefix("llamaL", {"prefix": "L"}) == "L/"


def test_backend_prefix_custom_with_trailing_slash(wg):
    assert wg._backend_prefix("llamaL", {"prefix": "L/"}) == "L/"


def test_backend_prefix_empty_string_falls_back_to_key(wg):
    # Pusty/blank prefix traktujemy jak brak → klucz backendu (nie cicha pułapka).
    assert wg._backend_prefix("llamaL", {"prefix": ""}) == "llamaL/"
    assert wg._backend_prefix("llamaL", {"prefix": "   "}) == "llamaL/"


# --- _backend_native --------------------------------------------------------

def test_backend_native_derives_from_base_url(wg):
    assert wg._backend_native({"base_url": "http://host:11434/v1"}) == "http://host:11434"


def test_backend_native_base_url_without_v1(wg):
    assert wg._backend_native({"base_url": "http://host:11434"}) == "http://host:11434"


def test_backend_native_explicit_url_wins(wg):
    assert wg._backend_native(
        {"base_url": "http://host:11434/v1", "native_url": "http://other:11434/"}
    ) == "http://other:11434"


# --- _safe_int --------------------------------------------------------------

@pytest.mark.parametrize(
    "value, expected",
    [
        ("abc", 5),
        (None, 5),
        (3.7, 3),
        (-5, 1),
        (999, 10),
        ("7", 7),
        (True, 1),
    ],
)
def test_safe_int(wg, value, expected):
    assert wg._safe_int(value, default=5, lo=1, hi=10) == expected


# --- _as_list_of_dicts ------------------------------------------------------

def test_as_list_of_dicts_string_is_empty(wg):
    assert wg._as_list_of_dicts("abc") == []


def test_as_list_of_dicts_none_is_empty(wg):
    assert wg._as_list_of_dicts(None) == []


def test_as_list_of_dicts_filters_non_dicts(wg):
    assert wg._as_list_of_dicts([1, {"a": 2}, "x"]) == [{"a": 2}]


def test_as_list_of_dicts_passthrough(wg):
    items = [{"role": "user", "content": "hi"}]
    assert wg._as_list_of_dicts(items) == items


# --- parse_allowed_ips / _ip_allowed ---------------------------------------

def test_parse_allowed_ips_cidr_and_comment(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": {"allowed_ips": [
        "127.0.0.1",
        "10.0.0.0/8 # lokalna siec",
    ]}})
    parsed = wg.parse_allowed_ips()
    assert len(parsed) == 2


def test_parse_allowed_ips_string_is_single_entry(wg, monkeypatch):
    # Literówka (string zamiast listy) nie może wyłączyć allowlisty (fail-open).
    monkeypatch.setattr(wg, "CFG", {"server": {"allowed_ips": "127.0.0.1"}})
    parsed = wg.parse_allowed_ips()
    assert len(parsed) == 1
    assert str(parsed[0][0]) == "127.0.0.1/32"


def test_parse_allowed_ips_none_server(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": None})
    assert wg.parse_allowed_ips() == []


def test_ip_allowed_empty_list_means_all(wg, monkeypatch):
    monkeypatch.setattr(wg, "ALLOWED_IPS", [])
    assert wg._ip_allowed("8.8.8.8") is True


def test_ip_allowed_member_and_outsider(wg, monkeypatch):
    monkeypatch.setattr(wg, "ALLOWED_IPS", [
        (ipaddress.ip_network("192.168.10.0/24"), ""),
    ])
    assert wg._ip_allowed("192.168.10.5") is True
    assert wg._ip_allowed("8.8.8.8") is False


def test_ip_allowed_invalid_ip(wg, monkeypatch):
    monkeypatch.setattr(wg, "ALLOWED_IPS", [
        (ipaddress.ip_network("192.168.10.0/24"), ""),
    ])
    assert wg._ip_allowed("nie-ip") is False


def test_ip_allowed_ipv4_mapped_ipv6(wg, monkeypatch):
    monkeypatch.setattr(wg, "ALLOWED_IPS", [
        (ipaddress.ip_network("192.168.10.0/24"), ""),
    ])
    assert wg._ip_allowed("::ffff:192.168.10.5") is True
    assert wg._ip_allowed("::ffff:8.8.8.8") is False


# --- SSRF: _is_blocked_ip / _validate_public_url ---------------------------

@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.1.2.3", "172.16.5.5", "192.168.10.1",
    "169.254.169.254", "0.0.0.0", "::1", "::ffff:127.0.0.1",
])
def test_is_blocked_ip_blocks_local(wg, ip):
    assert wg._is_blocked_ip(ipaddress.ip_address(ip)) is True


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "93.184.216.34"])
def test_is_blocked_ip_allows_public(wg, ip):
    assert wg._is_blocked_ip(ipaddress.ip_address(ip)) is False


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:4000/version",
    "http://169.254.169.254/latest/meta-data",
    "http://192.168.10.1/",
    "http://[::1]/",
    "file:///etc/passwd",
    "ftp://example.com/x",
])
def test_validate_public_url_blocks(wg, url):
    with pytest.raises(wg.BlockedURLError):
        wg._validate_public_url(url)


# --- resolve_backend --------------------------------------------------------

def _cfg_two_backends():
    return {
        "server": {},
        "backends": {
            "a": {"base_url": "http://a/v1", "prefix": "A"},
            "b": {"base_url": "http://b/v1", "prefix": "B"},
        },
    }


def test_resolve_backend_by_prefix(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", _cfg_two_backends())
    name, base, model = wg.resolve_backend("B/model-x")
    assert (name, base, model) == ("b", "http://b/v1", "model-x")


def test_resolve_backend_no_prefix_falls_to_first(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", _cfg_two_backends())
    name, base, model = wg.resolve_backend("model-x")
    assert name == "a" and model == "model-x"


def test_resolve_backend_skips_disabled(wg, monkeypatch):
    cfg = _cfg_two_backends()
    cfg["backends"]["a"]["enabled"] = False
    monkeypatch.setattr(wg, "CFG", cfg)
    name, _, model = wg.resolve_backend("model-x")
    assert name == "b"


# --- _validate_config -------------------------------------------------------

def test_validate_config_ok(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", _cfg_two_backends())
    assert wg._validate_config() == []


def test_validate_config_missing_server(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"backends": {"a": {"base_url": "http://a/v1"}}})
    problems = wg._validate_config()
    assert any("server" in p for p in problems)


def test_validate_config_bad_backend(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": {}, "backends": {
        "zly": {"base_url": "ftp://nope", "type": "cos", "enabled": "tak"},
        "pusty": {},
    }})
    problems = wg._validate_config()
    joined = "\n".join(problems)
    assert "http://" in joined
    assert "type" in joined
    assert "enabled" in joined
    assert "base_url" in joined


def test_validate_config_non_dict_mcp_entry(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {
        "server": {},
        "backends": {"a": {"base_url": "http://a/v1"}},
        "mcp_servers": {"zly": "to-jest-string"},
    })
    problems = wg._validate_config()
    assert any("mcp 'zly'" in p for p in problems)


@pytest.mark.parametrize("server, needle", [
    ({"port": True}, "server.port"),
    ({"port": "8080"}, "server.port"),
    ({"request_timeout": True}, "server.request_timeout"),
    ({"request_timeout": "1800"}, "server.request_timeout"),
    ({"max_tool_iterations": "5"}, "server.max_tool_iterations"),
    ({"max_tool_iterations": 0}, "server.max_tool_iterations"),
    ({"max_tool_iterations": True}, "server.max_tool_iterations"),
])
def test_validate_config_server_types(wg, monkeypatch, server, needle):
    monkeypatch.setattr(wg, "CFG", {
        "server": server,
        "backends": {"a": {"base_url": "http://a/v1"}},
    })
    problems = wg._validate_config()
    assert any(needle in p for p in problems)


def test_validate_config_server_values_ok(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {
        "server": {"port": 4000, "request_timeout": 0, "max_tool_iterations": 6},
        "backends": {"a": {"base_url": "http://a/v1"}},
    })
    assert wg._validate_config() == []


@pytest.mark.parametrize("extra, needle", [
    ({"server": {"port": 0}}, "server.port"),
    ({"server": {"port": 99999}}, "server.port"),
    ({"server": {"request_timeout": -5}}, "server.request_timeout"),
    ({"server": {"graceful_shutdown": "soon"}}, "server.graceful_shutdown"),
    ({"server": {"graceful_shutdown": -1}}, "server.graceful_shutdown"),
    ({"server": None}, "server"),
    ({"search": "tak"}, "'search'"),
    ({"fetch": []}, "'fetch'"),
    ({"mcp_servers": {"x": {"transport": "websocket"}}}, "transport"),
])
def test_validate_config_new_cases(wg, monkeypatch, extra, needle):
    cfg = {"server": {}, "backends": {"a": {"base_url": "http://a/v1"}}}
    cfg.update(extra)
    monkeypatch.setattr(wg, "CFG", cfg)
    assert any(needle in p for p in wg._validate_config())


def test_validate_config_duplicate_prefix(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": {}, "backends": {
        "a": {"base_url": "http://a/v1"},
        "b": {"base_url": "http://b/v1", "prefix": "a"},
    }})
    assert any("ten sam prefiks" in p for p in wg._validate_config())


def test_build_builtin_tools_null_sections(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {
        "server": {}, "backends": {}, "search": None, "fetch": None,
    })
    assert wg.build_builtin_tools() == []


def test_validate_config_webui_on_ollama_is_warning_not_error(wg, monkeypatch, caplog):
    monkeypatch.setattr(wg, "CFG", {
        "server": {},
        "backends": {"o": {"base_url": "http://o/v1", "type": "ollama", "webui": True}},
    })
    with caplog.at_level("WARNING", logger="web_gateway"):
        problems = wg._validate_config()
    assert not any("webui" in p for p in problems)
    assert any("webui" in r.message for r in caplog.records)


# --- throttle warningu "model bez prefiksu" --------------------------------

def test_no_prefix_warning_is_throttled_per_model(wg, monkeypatch, caplog):
    monkeypatch.setattr(wg, "_last_no_prefix_warn", {})
    with caplog.at_level("WARNING", logger="web_gateway"):
        for _ in range(3):
            wg._warn_no_prefix("typo-model", "a", "A/, B/")
        wg._warn_no_prefix("inny-model", "a", "A/, B/")
    msgs = [r.message for r in caplog.records if "nie ma prefiksu" in r.message]
    assert len(msgs) == 2  # 1 dla każdego modelu, nie 3+1


# --- open_stream_response: status 4xx nie ginie za HTTP 200 ----------------

def _with_mock_httpx(wg, monkeypatch, handler):
    import httpx as _httpx

    transport = _httpx.MockTransport(handler)
    real_client = wg.httpx.AsyncClient
    monkeypatch.setattr(
        wg.httpx, "AsyncClient", lambda *a, **k: real_client(transport=transport)
    )


def test_open_stream_4xx_returns_real_status(wg, monkeypatch):
    import asyncio

    import httpx as _httpx

    _with_mock_httpx(wg, monkeypatch, lambda req: _httpx.Response(
        400, json={"error": {"message": "bad request"}}))
    resp = asyncio.run(wg.open_stream_response("http://x/v1/chat/completions", {}))
    assert resp.status_code == 400


def test_open_stream_200_is_sse(wg, monkeypatch):
    import asyncio

    import httpx as _httpx

    _with_mock_httpx(wg, monkeypatch, lambda req: _httpx.Response(
        200, content=b"data: hi\n\n"))
    resp = asyncio.run(wg.open_stream_response("http://x/v1/chat/completions", {}))
    assert resp.status_code == 200
    assert resp.media_type == "text/event-stream"


# --- walidacja typów żądań (nie-dict JSON, złe pola) -----------------------

def test_tool_fn_name_handles_broken_entries(wg):
    assert wg._tool_fn_name({"function": {"name": "x"}}) == "x"
    assert wg._tool_fn_name({"function": None}) is None
    assert wg._tool_fn_name({"function": {"name": 1}}) is None
    assert wg._tool_fn_name("nie-dict") is None


def test_resolve_backend_rejects_non_string_model(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", _cfg_two_backends())
    import pytest as _pytest
    with _pytest.raises(wg.HTTPException) as exc:
        wg.resolve_backend(123)
    assert exc.value.status_code == 400


def test_run_gateway_tool_rejects_non_object_args(wg):
    import asyncio
    out = asyncio.run(wg.run_gateway_tool("srv_ddg_search", "[1, 2]"))
    assert "JSON object" in out


def _client():
    from fastapi.testclient import TestClient

    import web_gateway as _wg
    return TestClient(_wg.app)


@pytest.mark.parametrize("path, body", [
    ("/v1/chat/completions", []),
    ("/v1/chat/completions", {"model": 123, "messages": []}),
    ("/api/show", {"name": 123}),
    ("/api/web_search", []),
    ("/api/web_fetch", []),
])
def test_bad_json_types_return_400(wg, path, body):
    with _client() as client:
        r = client.post(path, json=body)
    assert r.status_code == 400


def test_broken_tool_entry_does_not_500(wg):
    # `{"function": null}` jest pomijane; żądanie idzie dalej
    # (w testach backend nieosiągalny → 502, ale nigdy 500).
    with _client() as client:
        r = client.post("/v1/chat/completions", json={
            "model": "m", "messages": [], "tools": [{"function": None}],
        })
    assert r.status_code != 500


@pytest.mark.parametrize("status, alias, props, catalog, values, expected_calls", [
    (200, "org/model:tag", {"chat_template": "{% if enable_thinking %}"},
     [], [False, True], ["/props", "/v1/models", "/v1/models"]),
    (200, "org/model:tag", {"chat_template_caps": {"reasoning_effort_levels": ["none", "low", "high"]}},
     [], [False, "low", "high"], ["/props", "/v1/models", "/v1/models"]),
    (200, "loaded", {"chat_template": "{% if enable_thinking %}"},
     [{"id": "loaded", "aliases": ["org/model:tag"]}], [False, True],
     ["/props", "/v1/models", "/v1/models", "/v1/models"]),
    (200, "loaded", {"chat_template": "{% if enable_thinking %}"},
     [{"id": "loaded"}, {"id": "org/model:tag"}], None, ["/props", "/v1/models", "/v1/models"] * 2),
    (200, None, {"chat_template": "{% if enable_thinking %}"},
     [], None, ["/props", "/v1/models"] * 2),
    (400, None, {"error": {"message": "model is not loaded"}},
     [], None, ["/props", "/v1/models"] * 2),
])
def test_llama_show_reads_props_without_loading_model(
    wg, monkeypatch, status, alias, props, catalog, values, expected_calls,
):
    import httpx

    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": catalog})
        return httpx.Response(status, json={"model_alias": alias, **props})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(wg, "CFG", _cfg_two_backends())
    monkeypatch.setattr(wg, "_llama_thinking_cache", wg.OrderedDict())
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))

    with _client() as client:
        for _ in range(2):
            response = client.post("/api/show", json={"model": "B/org/model:tag"})
            assert response.status_code == 200
            data = response.json()
            assert ("thinking" in data["capabilities"]) == (values is not None)
            assert data.get("thinking") == ({"values": values} if values is not None else None)

    assert [request.url.path for request in requests] == expected_calls
    for request in requests:
        assert request.url.host == "b"
        if request.url.path == "/props":
            assert dict(request.url.params) == {"model": "org/model:tag", "autoload": "false"}


@pytest.mark.parametrize("model_filter", [None, "org/*"])
def test_openrouter_discovery_and_chat(wg, monkeypatch, model_filter):
    import httpx

    cfg = {"type": "openrouter"}
    if model_filter is not None:
        cfg["model_filter"] = model_filter
    monkeypatch.setattr(wg, "CFG", {"server": {}, "backends": {"openrouter": cfg}})
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-token")
    monkeypatch.setattr(wg, "_openrouter_models_cache", {})
    monkeypatch.setattr(wg, "_openrouter_models_locks", {})
    free_model = "org/model:free"
    paid_model = "org/model"
    requests = []
    metadata = {
        "id": free_model,
        "context_length": 8192,
        "supported_parameters": ["tools"],
        "architecture": {"input_modalities": ["text", "image"]},
    }

    def handle(request):
        requests.append(request)
        assert request.url.host == "openrouter.ai"
        assert request.headers["authorization"] == "Bearer test-token"
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json={"data": [metadata, {"id": paid_model}]})
        if request.url.path == f"/api/v1/model/{free_model}":
            return httpx.Response(200, json={"data": metadata})
        assert request.url.path == "/api/v1/chat/completions"
        payload = json.loads(request.content)
        assert payload["model"] == free_model
        if payload["stream"]:
            return httpx.Response(200, content=b"data: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))

    models = [f"openrouter/{free_model}"]
    if model_filter is not None:
        models.append(f"openrouter/{paid_model}")
    with _client() as client:
        assert [entry["id"] for entry in client.get("/v1/models").json()["data"]] == models
        assert [entry["model"] for entry in client.get("/api/tags").json()["models"]] == models
        show = client.post("/api/show", json={"model": models[0]})
        assert show.json()["capabilities"] == ["completion", "tools", "vision"]
        assert show.json()["model_info"]["openrouter.context_length"] == 8192
        chat = {"model": models[0], "messages": [{"role": "user", "content": "Hi"}]}
        reply = client.post("/v1/chat/completions", json=chat, headers={"Authorization": "Bearer client-token"})
        assert reply.json()["choices"][0]["message"]["content"] == "OK"
        sse = client.post("/v1/chat/completions", json={**chat, "stream": True})
        assert sse.status_code == 200 and "data: [DONE]" in sse.text
        if model_filter is None:
            assert client.post("/v1/chat/completions", json={**chat, "model": f"openrouter/{paid_model}"}).status_code == 404
            assert client.post("/v1/chat/completions", json={**chat, "models": [paid_model]}).status_code == 404
    assert len(requests) == 4


@pytest.mark.parametrize("ttl", [0, 60])
def test_openrouter_models_cache_refresh(wg, monkeypatch, ttl):
    import asyncio
    from types import SimpleNamespace

    import httpx

    cfg = {"type": "openrouter", "api_key": "test-token", "models_cache_ttl": ttl}
    monkeypatch.setattr(wg, "_openrouter_models_cache", {})
    monkeypatch.setattr(wg, "_openrouter_models_locks", {})
    now = 0
    monkeypatch.setattr(wg, "time", SimpleNamespace(monotonic=lambda: now))
    calls = 0
    status = 200
    model = "org/first:free"

    def handle(request):
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"data": [{"id": model}]})

    async def verify():
        nonlocal now, status, model
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            assert await wg._openai_backend_models(client, cfg) == [{"id": "org/first:free"}]
            model = "org/second:free"
            now = 59
            if ttl == 0:
                assert await wg._openai_backend_models(client, cfg) == [{"id": model}]
                assert calls == 2
                return

            assert await wg._openai_backend_models(client, cfg) == [{"id": "org/first:free"}]
            assert calls == 1
            now = 60
            status = 503
            assert await wg._openai_backend_models(client, cfg) == [{"id": "org/first:free"}]
            assert await wg._openai_backend_models(client, cfg) == [{"id": "org/first:free"}]
            assert calls == 2
            now = 120
            status = 200
            assert await wg._openai_backend_models(client, cfg) == [{"id": model}]
            assert calls == 3

    asyncio.run(verify())


# --- _resolve_config_path: config niezależny od cwd -------------------------

def test_resolve_config_path_env_wins(wg, monkeypatch, tmp_path):
    target = tmp_path / "custom.yaml"
    monkeypatch.setenv("GATEWAY_CONFIG", str(target))
    assert wg._resolve_config_path() == target


def test_resolve_config_path_prefers_script_dir(wg, monkeypatch, tmp_path):
    from pathlib import Path

    script_dir = tmp_path / "app"
    script_dir.mkdir()
    (script_dir / "config.yaml").write_text("server: {}\n")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.delenv("GATEWAY_CONFIG", raising=False)
    monkeypatch.setattr(wg, "__file__", str(script_dir / "web_gateway.py"))
    monkeypatch.setattr(wg.sys, "argv", [str(script_dir / "web_gateway.py")])
    monkeypatch.chdir(cwd)
    assert Path(wg._resolve_config_path()).resolve() == (script_dir / "config.yaml").resolve()


def test_resolve_config_path_pyz_uses_argv_dir(wg, monkeypatch, tmp_path):
    from pathlib import Path

    pyz = tmp_path / "web_gateway.pyz"
    pyz.write_bytes(b"")
    (tmp_path / "config.yaml").write_text("server: {}\n")
    monkeypatch.delenv("GATEWAY_CONFIG", raising=False)
    # W zipappie __file__ wskazuje wnętrze archiwum, a argv[0] sam plik .pyz.
    monkeypatch.setattr(wg, "__file__", str(pyz / "web_gateway.py"))
    monkeypatch.setattr(wg.sys, "argv", [str(pyz)])
    assert Path(wg._resolve_config_path()).resolve() == (tmp_path / "config.yaml").resolve()



# --- A-bis: fail-closed allowed_ips, prefiksy, typy configu, argumenty ------

def test_parse_allowed_ips_all_invalid_raises(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": {"allowed_ips": ["nie-ip", "10.0.0.0/99"]}})
    with pytest.raises(ValueError, match="fail-closed"):
        wg.parse_allowed_ips()


def test_validate_config_bad_allowed_ip_entry(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {
        "server": {"allowed_ips": ["127.0.0.1", "nie-ip"]},
        "backends": {"a": {"base_url": "http://a/v1"}},
    })
    assert any("allowed_ips" in p and "nie-ip" in p for p in wg._validate_config())


def test_validate_config_duplicate_prefix_ignores_disabled(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": {}, "backends": {
        "a": {"base_url": "http://a/v1"},
        "b": {"base_url": "http://b/v1", "prefix": "a", "enabled": False},
    }})
    assert not any("ten sam prefiks" in p for p in wg._validate_config())


def test_resolve_backend_longest_prefix_wins(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": {}, "backends": {
        "a": {"base_url": "http://a/v1"},
        "b": {"base_url": "http://b/v1", "prefix": "a/b"},
    }})
    name, base, model = wg.resolve_backend("a/b/model")
    assert (name, model) == ("b", "model")
    name, base, model = wg.resolve_backend("a/model")
    assert (name, model) == ("a", "model")


@pytest.mark.parametrize("extra, needle", [
    ({"server": {"host": 123}}, "server.host"),
    ({"server": {"host": "  "}}, "server.host"),
    ({"search": {"max_results": "pięć"}}, "search.max_results"),
    ({"search": {"max_results": 0}}, "search.max_results"),
    ({"fetch": {"max_chars": -50}}, "fetch.max_chars"),
    ({"fetch": {"max_chars": "abc"}}, "fetch.max_chars"),
    ({"fetch": {"max_chars": True}}, "fetch.max_chars"),
])
def test_validate_config_host_and_tool_numbers(wg, monkeypatch, extra, needle):
    cfg = {"server": {}, "backends": {"a": {"base_url": "http://a/v1"}}}
    cfg.update(extra)
    monkeypatch.setattr(wg, "CFG", cfg)
    assert any(needle in p for p in wg._validate_config())


def test_run_gateway_tool_accepts_dict_arguments(wg):
    import asyncio
    # Nieznane narzędzie z danymi jako dict: wcześniej TypeError → 500.
    assert asyncio.run(wg.run_gateway_tool("srv_nope", {"query": "x"})) == "Unknown tool"


class _StubResp:
    status_code = 200
    text = "[1,2]"

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def test_safe_json_non_dict_becomes_error_dict(wg):
    out = wg._safe_json(_StubResp([1, 2]))
    assert isinstance(out, dict) and out["error"]["type"] == "backend_error"


def test_chat_backend_list_response_is_502_not_500(wg, monkeypatch):
    import httpx as _httpx

    _with_mock_httpx(wg, monkeypatch, lambda req: _httpx.Response(200, json=[1, 2, 3]))
    monkeypatch.setattr(wg, "CFG", {
        "server": {}, "backends": {"mock": {"base_url": "http://mock/v1"}},
    })
    with _client() as client:
        r = client.post("/v1/chat/completions", json={"model": "mock/m", "messages": []})
    assert r.status_code == 502


def test_web_fetch_bad_max_chars_config_no_500(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {
        "server": {}, "backends": {"mock": {"base_url": "http://mock/v1"}},
        "fetch": {"enabled": True, "max_chars": "abc"},
    })
    # max_chars zepsuty w configu: _safe_int daje domyślną, cięcie nie wybucha (było 500).
    monkeypatch.setattr(wg, "_fetch_public", lambda url: "<html><body><article>" + "hello " * 50 + "</article></body></html>")
    with _client() as client:
        r = client.post("/api/web_fetch", json={"url": "https://example.com"})
    assert r.status_code == 200


def test_web_fetch_endpoint_applies_tool_timeout(wg, monkeypatch):
    import time

    monkeypatch.setitem(wg.CFG, "server", {"tool_timeout": 0.01})
    monkeypatch.setitem(wg.CFG, "fetch", {"enabled": True})

    def slow_fetch(url):
        time.sleep(0.1)
        return None

    monkeypatch.setattr(wg, "_fetch_public", slow_fetch)
    with _client() as client:
        response = client.post("/api/web_fetch", json={"url": "https://example.com"})
    assert response.status_code == 502
    assert response.json() == {"detail": "Fetch timeout after 0.01s"}


# --- Paczka C: SSRF, timeouty, modele, stream guard, ogon loopa ------------

@pytest.mark.parametrize("ip", ["100.64.0.1", "100.100.20.30"])
def test_is_blocked_ip_blocks_cgnat(wg, ip):
    assert wg._is_blocked_ip(ipaddress.ip_address(ip)) is True


def test_fetch_public_rejects_oversize(wg, monkeypatch):
    import httpx as _httpx

    real_client = wg.httpx.Client
    monkeypatch.setattr(wg, "_validate_public_url", lambda url: None)
    monkeypatch.setattr(
        wg.httpx, "Client",
        lambda *a, **k: real_client(transport=_httpx.MockTransport(
            lambda req: _httpx.Response(200, content=b"x" * 6_000_000)),
            headers=k.get("headers"), timeout=k.get("timeout")),
    )
    with pytest.raises(wg.BlockedURLError, match="rozmiaru"):
        wg._fetch_public("https://example.com/big")


def test_fetch_public_small_ok(wg, monkeypatch):
    import httpx as _httpx

    real_client = wg.httpx.Client
    monkeypatch.setattr(wg, "_validate_public_url", lambda url: None)
    monkeypatch.setattr(
        wg.httpx, "Client",
        lambda *a, **k: real_client(transport=_httpx.MockTransport(
            lambda req: _httpx.Response(200, text="mała strona")),
            headers=k.get("headers"), timeout=k.get("timeout")),
    )
    assert wg._fetch_public("https://example.com/") == "mała strona"


def test_tool_timeout_helper_and_validation(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {"server": {"tool_timeout": 5}})
    assert wg._tool_timeout() == 5.0
    monkeypatch.setattr(wg, "CFG", {"server": {"tool_timeout": 0},
                                      "backends": {"a": {"base_url": "http://a/v1"}}})
    assert any("tool_timeout" in p for p in wg._validate_config())


def test_search_tool_timeout(wg, monkeypatch):
    import asyncio
    import time

    class SlowDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def text(self, query, max_results=5):
            time.sleep(0.4)
            return []

    monkeypatch.setattr(wg, "DDGS", SlowDDGS)
    monkeypatch.setattr(wg, "CFG", {"server": {"tool_timeout": 0.05}})
    out = asyncio.run(wg.run_gateway_tool("srv_ddg_search", '{"query": "x"}'))
    assert "timeout" in out


def test_models_skips_bad_entry_keeps_rest(wg, monkeypatch):
    import httpx as _httpx

    _with_mock_httpx(wg, monkeypatch, lambda req: _httpx.Response(200, json={
        "data": [{"id": "good1"}, {"nope": 1}, {"id": "good2", "created": "zła"}],
    }))
    monkeypatch.setattr(wg, "CFG", {
        "server": {}, "backends": {"mock": {"base_url": "http://mock/v1"}},
    })
    with _client() as client:
        ids = [m["id"] for m in client.get("/v1/models").json()["data"]]
        names = [m["name"] for m in client.get("/api/tags").json()["models"]]
    assert ids == ["mock/good1", "mock/good2"]
    assert names == ["mock/good1", "mock/good2"]


def test_stream_without_gateway_tools_generates_once(wg, monkeypatch):
    import httpx as _httpx

    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return _httpx.Response(200, content=b"data: hi\n\n")

    _with_mock_httpx(wg, monkeypatch, handler)
    monkeypatch.setattr(wg, "CFG", {
        "server": {}, "backends": {"mock": {"base_url": "http://mock/v1"}},
    })
    with _client() as client:
        monkeypatch.setattr(wg, "gateway_tools", [])
        r = client.post("/v1/chat/completions", json={
            "model": "mock/m", "messages": [], "stream": True,
        })
    assert r.status_code == 200
    assert "text/event-stream" in (r.headers.get("content-type") or "")
    assert calls["n"] == 1  # bez probe: tylko finalny stream


def _chat_event(delta, finish_reason=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}


def _chat_sse(*events):
    return "".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events) + "data: [DONE]\n\n"


@pytest.fixture
def search_chat(wg, monkeypatch):
    monkeypatch.setitem(wg.CFG, "search", {"enabled": True})


@pytest.mark.parametrize(("extra_event", "replayed_event"), [
    pytest.param(b"", b"", id="czysty-strumien"),
    pytest.param(b"data: ping\n\n", b": ping\n\n", id="tekstowy-ping"),
    pytest.param(b": ping\n\n", b": ping\n\n", id="komentarz-sse"),
    pytest.param(b"data: {uszkodzony\n\n", b"", id="uszkodzony-json"),
    pytest.param(b'data: {"field":"\xff"}\n\n', b"", id="uszkodzony-utf8"),
])
def test_stream_with_search_available_replays_single_generation(
    wg, monkeypatch, search_chat, extra_event, replayed_event,
):
    import httpx

    calls = []
    stream = _chat_sse(
        _chat_event({"role": "assistant", "reasoning_content": "myślę"}),
        _chat_event({"content": "Cześć\u2028Witaj"}, "stop"),
        {"choices": [], "usage": {"completion_tokens": 2}},
    ).encode()

    def handler(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, content=extra_event + stream)

    _with_mock_httpx(wg, monkeypatch, handler)
    with _client() as client:
        response = client.post("/v1/chat/completions", json={
            "model": "mock/m", "messages": [], "stream": True,
            "stream_options": {"include_usage": True},
        })
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content == replayed_event + stream
    assert len(calls) == 1
    assert calls[0]["stream"] is True
    assert calls[0]["tools"][0]["function"]["name"] == "srv_ddg_search"


@pytest.mark.parametrize("padding", [b"\x0c", b"\x0b"], ids=["form-feed", "vertical-tab"])
def test_filtered_sse_replay_accepts_the_same_padding_as_buffering(wg, monkeypatch, search_chat, padding):
    import httpx

    client_call = {"index": 1, "id": "local", "type": "function",
                   "function": {"name": "local_tool", "arguments": "{}"}}
    event = _chat_event({"tool_calls": [
        {"index": 0, "id": "hidden", "function": {"name": "srv_ddg_search", "arguments": "{}"}},
        client_call,
    ]}, "tool_calls")
    wire = b"id: mixed-step\ndata: " + padding + json.dumps(event).encode() + padding + b"\n\ndata: [DONE]\n\n"
    _with_mock_httpx(wg, monkeypatch, lambda req: httpx.Response(200, content=wire))

    with _client() as client:
        response = client.post("/v1/chat/completions", json={
            "model": "mock/m", "messages": [], "stream": True,
            "tools": [{"type": "function", "function": {"name": "local_tool", "parameters": {}}}],
        })

    assert response.status_code == 200
    assert response.content.startswith(b"id: mixed-step\n")
    assert response.content.endswith(b"data: [DONE]\n\n")
    data = response.content.split(b"\n")[1].removeprefix(b"data: ")
    assert json.loads(data)["choices"][0]["delta"]["tool_calls"] == [{**client_call, "index": 0}]


def test_stream_tool_calls_use_next_model_step(wg, monkeypatch, search_chat):
    import httpx

    class FragmentedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for offset in range(0, len(wire_data), 17):
                yield wire_data[offset:offset + 17]

    searches = []
    requests = []
    first_calls = [
        {"index": 0, "id": "search-1", "function": {"name": "srv_ddg_", "arguments": '{"query":"ż'}},
    ]
    wire_data = _chat_sse(
        _chat_event({"content": "wewnętrzny krok", "tool_calls": first_calls}),
        _chat_event({"tool_calls": [{"index": 0, "function": {"name": "search", "arguments": 'ółw"}'}}]}),
        _chat_event({}, "tool_calls"),
    ).replace("\n", "\r\n").encode()
    end = _chat_sse(_chat_event({"content": "Wynik"}, "stop"))

    async def search(query, limit):
        searches.append((query, limit))
        return [{"title": "Artykuł", "href": "https://example.com/", "body": "Wynik"}]

    def handler(req):
        requests.append(json.loads(req.content))
        if len(requests) == 1:
            return httpx.Response(200, stream=FragmentedStream())
        return httpx.Response(200, text=end)

    monkeypatch.setattr(wg, "_search_web", search)
    _with_mock_httpx(wg, monkeypatch, handler)
    payload = {"model": "mock/m", "messages": [{"role": "user", "content": "Poszukaj żółwi"}], "stream": True}
    with _client() as client:
        response = client.post("/v1/chat/completions", json=payload)

    assert response.status_code == 200
    assert response.text == end
    assert searches == [("żółw", 5)]
    assert [req["stream"] for req in requests] == [True, True]
    assistant, result = requests[1]["messages"][1:]
    assert [call["id"] for call in assistant["tool_calls"]] == ["search-1"]
    assert result["tool_call_id"] == "search-1"
    assert json.loads(result["content"])[0]["title"] == "Artykuł"


@pytest.mark.parametrize("stream", [False, True])
def test_mixed_chat_calls_return_client_tools_then_allow_gateway_step(wg, monkeypatch, search_chat, stream):
    import httpx

    def call(call_id, name, arguments):
        return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}

    client_calls = [
        call("client-1", "local_tool", '{"item":1}'),
        call("client-2", "local_tool", '{"item":2}'),
    ]
    unknown = call("unknown-1", "undeclared_tool", "{}")
    mixed_calls = [call("gateway-old", "srv_ddg_search", '{"query":"odrzucone"}'), *client_calls, unknown]
    gateway_only = call("gateway-alternative", "srv_ddg_search", '{"query":"alternatywa"}')
    renewed_calls = [
        call("gateway-new-1", "srv_ddg_search", '{"query":"nowe"}'),
        call("gateway-new-2", "srv_ddg_search", '{"query":"dodatkowe"}'),
    ]
    usage = {"completion_tokens": 10}
    requests = []
    search_queries = []

    async def search(query, limit):
        search_queries.append(query)
        return [{"title": query}]

    def handler(req):
        requests.append(json.loads(req.content))
        if len(requests) == 1:
            if stream:
                # Pierwsza delta zawiera wszystkie identyfikatory, kolejne
                # odwołują się już tylko do indeksów i dopisują argumenty.
                fragments = [{**tool, "index": i, "function": {
                    **tool["function"], "arguments": tool["function"]["arguments"][:-1],
                }} for i, tool in enumerate(mixed_calls)]
                first = _chat_event({"role": "assistant", "tool_calls": fragments})
                first["choices"].append({"index": 1, "delta": {"tool_calls": [
                    {**gateway_only, "index": 0},
                ]}, "finish_reason": "tool_calls"})
                tail = {"tool_calls": [
                    {"index": i, "function": {"arguments": "}"}} for i in range(len(mixed_calls))
                ]}
                wire = "id: mixed-step\n" + _chat_sse(
                    first, _chat_event(tail, "tool_calls"), {"choices": [], "usage": usage}
                )
                return httpx.Response(200, text=wire)
            return httpx.Response(200, json={"usage": usage, "choices": [
                {"index": i, "message": {"role": "assistant", "tool_calls": tools},
                 "finish_reason": "tool_calls"}
                for i, tools in enumerate([mixed_calls, [gateway_only]])
            ]})
        if len(requests) == 2:
            assert [m["tool_call_id"] for m in requests[1]["messages"] if m["role"] == "tool"] == [
                tool["id"] for tool in client_calls
            ]
            if stream:
                delta = {"tool_calls": [{**tool, "index": i} for i, tool in enumerate(renewed_calls)]}
                return httpx.Response(200, text=_chat_sse(_chat_event(delta, "tool_calls")))
            return httpx.Response(200, json={"choices": [{"message": {
                "role": "assistant", "tool_calls": renewed_calls,
            }, "finish_reason": "tool_calls"}]})
        if stream:
            return httpx.Response(200, text=_chat_sse(_chat_event({"content": "Gotowe"}, "stop")))
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": "Gotowe",
        }, "finish_reason": "stop"}]})

    monkeypatch.setattr(wg, "_search_web", search)
    _with_mock_httpx(wg, monkeypatch, handler)
    payload = {
        "model": "mock/m", "messages": [{"role": "user", "content": "Znajdź i otwórz"}], "stream": stream,
        "tools": [{"type": "function", "function": {"name": "local_tool", "parameters": {}}}],
    }
    with _client() as client:
        first = client.post("/v1/chat/completions", json=payload)
        assert first.status_code == 200
        assert search_queries == []
        assert len(requests) == 1
        assert "gateway-old" not in first.text and "gateway-alternative" not in first.text
        assert "unknown-1" not in first.text
        if stream:
            assert first.text.startswith("id: mixed-step\n")
            assert first.text.endswith("data: [DONE]\n\n")
            first_delta, followup, counts = [
                json.loads(line[6:]) for line in first.text.splitlines()
                if line.startswith("data: {")
            ]
            kept = first_delta["choices"][0]["delta"]["tool_calls"]
            remainder = followup["choices"][0]["delta"]["tool_calls"]
            assert [tool["index"] for tool in kept] == [0, 1]
            assert [tool["index"] for tool in remainder] == [0, 1]
            reconstructed = []
            for part, tail in zip(kept, remainder, strict=True):
                tool = {key: value for key, value in part.items() if key != "index"}
                tool["function"]["arguments"] += tail["function"]["arguments"]
                reconstructed.append(tool)
            assert reconstructed == client_calls
            assert followup["choices"][0]["finish_reason"] == "tool_calls"
            assert first_delta["choices"][1] == {"index": 1, "delta": {}, "finish_reason": "stop"}
            assert counts["usage"] == usage
        else:
            mixed, redacted = first.json()["choices"]
            assert mixed["message"]["tool_calls"] == client_calls
            assert mixed["finish_reason"] == "tool_calls"
            assert redacted == {"index": 1, "message": {"role": "assistant"}, "finish_reason": "stop"}
            assert first.json()["usage"] == usage

        payload["messages"] += [
            {"role": "assistant", "tool_calls": client_calls},
            *[{"role": "tool", "tool_call_id": tool["id"], "content": "wynik klienta"} for tool in client_calls],
        ]
        second = client.post("/v1/chat/completions", json=payload)

    assert second.status_code == 200
    assert "Gotowe" in second.text
    assert search_queries == ["nowe", "dodatkowe"]
    assert [req["stream"] for req in requests] == [stream, stream, stream]
    assert [m["tool_call_id"] for m in requests[2]["messages"] if m["role"] == "tool"] == [
        "client-1", "client-2", "gateway-new-1", "gateway-new-2",
    ]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("first_tool", "should_warn"), [
    ("srv_ddg_search", True),
    ("undeclared_tool", False),
])
def test_chat_multiple_choices_logs_only_skipped_gateway_alternatives(
    wg, monkeypatch, caplog, search_chat, stream, first_tool, should_warn,
):
    import httpx

    client_call = {"id": "local", "type": "function", "function": {"name": "local_tool", "arguments": "{}"}}
    calls = [
        {"id": "hidden", "type": "function", "function": {"name": first_tool, "arguments": "{}"}},
        client_call,
    ]

    async def unexpected_tool(*args):
        pytest.fail("Krok z wywołaniem klienta nie powinien uruchamiać narzędzi bramki")

    def handler(req):
        assert json.loads(req.content)["n"] == 2
        if stream:
            choices = [
                {"index": i, "delta": {"role": "assistant", "tool_calls": [{**call, "index": 0}]},
                 "finish_reason": "tool_calls"}
                for i, call in enumerate(calls)
            ]
            return httpx.Response(200, text=_chat_sse({"choices": choices}))
        choices = [
            {"index": i, "message": {"role": "assistant", "content": None, "tool_calls": [call]},
             "finish_reason": "tool_calls"}
            for i, call in enumerate(calls)
        ]
        return httpx.Response(200, json={"choices": choices})

    monkeypatch.setattr(wg, "run_gateway_tool", unexpected_tool)
    _with_mock_httpx(wg, monkeypatch, handler)
    with _client() as client:
        response = client.post("/v1/chat/completions", json={
            "model": "mock/m", "messages": [], "stream": stream, "n": 2,
            "tools": [{"type": "function", "function": {"name": "local_tool", "parameters": {}}}],
        })

    assert response.status_code == 200
    if stream:
        assert response.text.endswith("data: [DONE]\n\n")
        first_event = next(line for line in response.text.splitlines() if line.startswith("data: {"))
        first, second = json.loads(first_event[6:])["choices"]
        assert first["delta"] == {"role": "assistant"}
        visible_calls = [{**client_call, "index": 0}]
        assert second["delta"]["tool_calls"] == visible_calls
    else:
        first, second = response.json()["choices"]
        assert first["message"] == {"role": "assistant", "content": None}
        assert second["message"]["tool_calls"] == [client_call]
    assert (first["index"], first["finish_reason"]) == (0, "stop")
    assert (second["index"], second["finish_reason"]) == (1, "tool_calls")

    warnings = [
        record.getMessage() for record in caplog.records
        if record.name == wg.log.name and record.getMessage().startswith("Pominięto wywołania narzędzi bramki")
    ]
    assert len(warnings) == int(should_warn)
    if should_warn:
        assert "alternatywach [0]" in warnings[0]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("with_gateway_tool", [False, True])
def test_unknown_chat_tool_is_not_routed_to_client(wg, monkeypatch, search_chat, stream, with_gateway_tool):
    import httpx

    calls = [{"id": "unknown", "type": "function", "function": {"name": "undeclared_tool", "arguments": "{}"}}]
    if with_gateway_tool:
        calls.append({"id": "search", "type": "function",
                      "function": {"name": "srv_ddg_search", "arguments": '{"query":"Python"}'}})
    requests = []
    searches = []

    async def search(query, limit):
        searches.append(query)
        return []

    def handler(req):
        requests.append(json.loads(req.content))
        if len(requests) == 1:
            if stream:
                delta = {"tool_calls": [{**call, "index": i} for i, call in enumerate(calls)]}
                return httpx.Response(200, text=_chat_sse(_chat_event(delta, "tool_calls")))
            return httpx.Response(200, json={"choices": [{
                "message": {"role": "assistant", "tool_calls": calls}, "finish_reason": "tool_calls",
            }]})
        if stream:
            return httpx.Response(200, text=_chat_sse(_chat_event({"content": "Gotowe"}, "stop")))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "Gotowe"}}]})

    monkeypatch.setattr(wg, "_search_web", search)
    _with_mock_httpx(wg, monkeypatch, handler)
    with _client() as client:
        response = client.post("/v1/chat/completions", json={"model": "mock/m", "messages": [], "stream": stream})

    assert "undeclared_tool" not in response.text
    if with_gateway_tool:
        assert response.status_code == 200 and "Gotowe" in response.text
        assert searches == ["Python"]
        assistant, result = requests[1]["messages"]
        assert [tc["id"] for tc in assistant["tool_calls"]] == ["search"]
        assert result["tool_call_id"] == "search"
    else:
        assert response.status_code == 502
        assert not searches
        assert len(requests) == 1


@pytest.mark.parametrize("status", [400, 503])
def test_buffered_chat_stream_preserves_upstream_http_status(wg, monkeypatch, search_chat, status):
    import httpx

    error = {"error": {"message": "Backend error"}}
    _with_mock_httpx(wg, monkeypatch, lambda req: httpx.Response(status, json=error))
    with _client() as client:
        response = client.post("/v1/chat/completions", json={"model": "mock/m", "stream": True})
    assert response.status_code == status
    assert response.json() == error


@pytest.mark.parametrize("buffered", [False, True], ids=["direct", "buffered"])
@pytest.mark.parametrize(("status", "read_error"), [(429, "ReadError"), (503, "ReadTimeout")])
@pytest.mark.parametrize("close_error_kind", ["close-ok", "httpx-close-error", "runtime-close-error"])
def test_chat_stream_preserves_http_status_when_error_body_is_interrupted(
    wg, monkeypatch, buffered, status, read_error, close_error_kind,
):
    import httpx

    close_error = {"httpx-close-error": httpx.CloseError, "runtime-close-error": RuntimeError}.get(close_error_kind)

    class InterruptedErrorBody(httpx.AsyncByteStream):
        close_calls = 0

        async def __aiter__(self):
            yield b'{"error":'
            raise getattr(httpx, read_error)("Treść odpowiedzi została przerwana")

        async def aclose(self):
            self.close_calls += 1
            if close_error is not None:
                raise close_error("Nie udało się zamknąć odpowiedzi")

    class ErrorTransport(httpx.MockTransport):
        close_calls = 0

        async def aclose(self):
            self.close_calls += 1
            if close_error is not None:
                raise close_error("Nie udało się zamknąć transportu")

    body = InterruptedErrorBody()
    transport = ErrorTransport(lambda req: httpx.Response(status, stream=body))
    make_client = httpx.AsyncClient
    monkeypatch.setitem(wg.CFG, "search", {"enabled": buffered})
    monkeypatch.setattr(wg.httpx, "AsyncClient", lambda: make_client(transport=transport))

    with _client() as client:
        response = client.post("/v1/chat/completions", json={"model": "mock/m", "stream": True})

    assert response.status_code == status
    assert response.json() == {"error": {
        "code": status,
        "type": "backend_error",
        "message": f"Backend zwrócił HTTP {status}. Odczyt treści odpowiedzi został przerwany.",
    }}
    assert body.close_calls == 1
    assert transport.close_calls == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("tool_name", "arguments"), [
    pytest.param("srv_ddg_", '{"query":', id="partial-gateway-name"),
    pytest.param("srv_ddg_search", '{"query":', id="partial-gateway-arguments"),
    pytest.param("local_tool", '{"query":', id="partial-client-arguments"),
    pytest.param("local_tool", '{"key":"python"}', id="complete-client-call"),
])
def test_chat_preserves_length_finish_and_drops_tool_calls(
    wg, monkeypatch, search_chat, stream, tool_name, arguments,
):
    import httpx

    tool_call = {"id": "length-call", "type": "function",
                 "function": {"name": tool_name, "arguments": arguments}}
    message = {"role": "assistant", "content": "Część odpowiedzi"}
    request_count = 0

    def handler(req):
        nonlocal request_count
        request_count += 1
        if stream:
            wire = _chat_sse(
                _chat_event({**message, "tool_calls": [{**tool_call, "index": 0}]}),
                _chat_event({}, "length"),
            )
            return httpx.Response(200, text=wire)
        return httpx.Response(200, json={"choices": [{
            "index": 0, "message": {**message, "tool_calls": [tool_call]}, "finish_reason": "length",
        }]})

    async def unexpected_tool(*args):
        pytest.fail("Wywołanie z alternatywy zakończonej przez length nie może zostać wykonane")

    _with_mock_httpx(wg, monkeypatch, handler)
    monkeypatch.setattr(wg, "run_gateway_tool", unexpected_tool)
    with _client() as client:
        response = client.post("/v1/chat/completions", json={
            "model": "mock/m", "messages": [], "stream": stream,
            "tools": [{"type": "function", "function": {"name": "local_tool", "parameters": {}}}],
        })

    assert response.status_code == 200
    assert request_count == 1
    if stream:
        assert response.text.endswith("data: [DONE]\n\n")
        first, last = [json.loads(line[6:])["choices"][0] for line in response.text.splitlines()
                       if line.startswith("data: {")]
        assert first["delta"] == message
        assert last["finish_reason"] == "length"
    else:
        assert response.json()["choices"] == [{"index": 0, "message": message, "finish_reason": "length"}]


def test_incomplete_stream_does_not_run_tools(wg, monkeypatch, search_chat):
    import httpx

    async def unexpected_tool(*args):
        pytest.fail("Urwany strumień nie może wywołać narzędzia")

    partial = _chat_event({"tool_calls": [
        {"index": 0, "id": "search-1", "function": {"name": "srv_ddg_search", "arguments": '{"query":"test"}'}},
    ]})
    _with_mock_httpx(wg, monkeypatch, lambda req: httpx.Response(200, text=f"data: {json.dumps(partial)}\n\n"))
    monkeypatch.setattr(wg, "run_gateway_tool", unexpected_tool)
    with _client() as client:
        response = client.post("/v1/chat/completions", json={"model": "mock/m", "stream": True})
    assert response.status_code == 502


def test_disconnect_closes_buffered_upstream(wg, monkeypatch, search_chat):
    import asyncio

    import httpx

    async def simulate_request():
        upstream_open = asyncio.Event()
        upstream_closed = asyncio.Event()

        class WaitingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                upstream_open.set()
                await asyncio.sleep(60)
                yield b"data: [DONE]\n\n"

            async def aclose(self):
                upstream_closed.set()

        _with_mock_httpx(wg, monkeypatch, lambda req: httpx.Response(200, stream=WaitingStream()))
        monkeypatch.setattr(wg, "gateway_tools", wg.build_builtin_tools())
        incoming = iter([{
            "type": "http.request",
            "body": b'{"model":"mock/m","stream":true}',
            "more_body": False,
        }])

        async def receive():
            message = next(incoming, None)
            if message:
                return message
            await upstream_open.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            pass

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "scheme": "http", "method": "POST", "path": "/v1/chat/completions",
            "headers": [(b"content-type", b"application/json")], "query_string": b"",
            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 4000),
        }
        await asyncio.wait_for(wg.app(scope, receive, send), timeout=1)
        assert upstream_closed.is_set()

    asyncio.run(simulate_request())


@pytest.mark.parametrize("stream", [False, True])
def test_tool_loop_tail_is_502(wg, monkeypatch, stream):
    import httpx as _httpx

    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if stream:
            delta = {"tool_calls": [
                {"index": 0, "id": str(calls["n"]), "function": {"name": "srv_fake", "arguments": "{}"}},
            ]}
            return _httpx.Response(200, text=_chat_sse(_chat_event(delta, "tool_calls")))
        return _httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "1", "type": "function",
                            "function": {"name": "srv_fake", "arguments": "{}"}}]}}]})

    class Sess:
        async def call_tool(self, name, arguments=None):
            class C:
                text = "ok"

            class R:
                content = [C()]
            return R()

    _with_mock_httpx(wg, monkeypatch, handler)
    monkeypatch.setattr(wg, "CFG", {
        "server": {"max_tool_iterations": 2},
        "backends": {"mock": {"base_url": "http://mock/v1"}},
    })
    with _client() as client:
        monkeypatch.setattr(wg, "gateway_tools", [
            {"type": "function", "function": {"name": "srv_fake", "parameters": {}}},
        ])
        monkeypatch.setattr(wg, "mcp_tool_map", {"srv_fake": ("s", "t")})
        monkeypatch.setattr(wg, "mcp_sessions", {"s": Sess()})
        r = client.post("/v1/chat/completions", json={
            "model": "mock/m", "messages": [], "stream": stream,
        })
    assert r.status_code == 502
    assert r.json()["error"]["type"] == "tool_loop_exceeded"
    assert calls["n"] == 2


# --- Paczka D: proxy headers, nazwy narzędzi, logi, trailing slash ----------

def test_uvicorn_kwargs_defaults_and_custom(wg):
    kw = wg._uvicorn_kwargs({})
    assert kw["proxy_headers"] is True
    assert kw["forwarded_allow_ips"] == "127.0.0.1,::1"
    kw2 = wg._uvicorn_kwargs({"forwarded_allow_ips": "10.0.0.1", "port": 5000})
    assert kw2["forwarded_allow_ips"] == "10.0.0.1" and kw2["port"] == 5000


@pytest.mark.parametrize("val", ["", 123, [], ["ok", 5]])
def test_validate_forwarded_allow_ips_bad(wg, monkeypatch, val):
    monkeypatch.setattr(wg, "CFG", {
        "server": {"forwarded_allow_ips": val},
        "backends": {"a": {"base_url": "http://a/v1"}},
    })
    assert any("forwarded_allow_ips" in p for p in wg._validate_config())


def test_sanitize_tool_name(wg):
    used: set[str] = set()
    assert wg._sanitize_tool_name("srv_mój serwer.narzędzie!", used) == "srv_m_j_serwer_narz_dzie_"
    a = wg._sanitize_tool_name("a b", used)
    b = wg._sanitize_tool_name("a/b", used)
    assert a == "a_b" and b == "a_b-2"
    long = wg._sanitize_tool_name("x" * 100, used)
    assert len(long) == 64


def test_args_preview_truncates(wg):
    out = wg._args_preview('{"k": "' + "x" * 500 + '"}')
    assert len(out) <= 201


def test_own_path_trailing_slash_not_proxied(wg, monkeypatch):
    monkeypatch.setattr(wg, "CFG", {
        "server": {},
        "backends": {"mock": {"base_url": "http://127.0.0.1:9999/v1", "webui": True}},
    })
    with _client() as client:
        r = client.get("/api/tags/", headers={"referer": "http://testserver/ui/mock/"},
                       follow_redirects=False)
    assert r.status_code == 307  # redirect gatewaya, nie 502 z proxy


def test_stream_string_false_is_not_stream(wg, monkeypatch):
    import httpx as _httpx

    _with_mock_httpx(wg, monkeypatch, lambda req: _httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", "content": "hi"}}],
    }))
    monkeypatch.setattr(wg, "CFG", {
        "server": {}, "backends": {"mock": {"base_url": "http://mock/v1"}},
    })
    with _client() as client:
        monkeypatch.setattr(wg, "gateway_tools", [])
        r = client.post("/v1/chat/completions", json={
            "model": "mock/m", "messages": [], "stream": "false",
        })
    assert r.status_code == 200
    assert "application/json" in (r.headers.get("content-type") or "")


def test_fetch_redirect_without_location_returns_body(wg, monkeypatch):
    import httpx as _httpx

    real_client = wg.httpx.Client
    monkeypatch.setattr(wg, "_validate_public_url", lambda url: None)
    monkeypatch.setattr(
        wg.httpx, "Client",
        lambda *a, **k: real_client(transport=_httpx.MockTransport(
            lambda req: _httpx.Response(302, text="tu ciało")),
            headers=k.get("headers"), timeout=k.get("timeout")),
    )
    assert wg._fetch_public("https://example.com/x") == "tu ciało"
