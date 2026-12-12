#!.venv/bin/python

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx
import httpx2
import trafilatura
import yaml
from ddgs import DDGS
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("web_gateway")

__version__ = "1.1.0"

CONFIG_PATH = Path(os.environ.get("GATEWAY_CONFIG", "config.yaml"))
CFG = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))


def parse_allowed_ips() -> list[tuple[ipaddress._BaseNetwork, str]]:
    """Parsuje listę `server.allowed_ips` w formacie "IP # komentarz".

    Komentarz (np. nazwa komputera lub użytkownika) jest documentacyjny —
    trafia do loga startowym. Akceptujemy pojedyncze IP oraz sieci CIDR.
    Pusta lista (lub brak sekcji) = dostęp dla wszystkich.
    """
    out = []
    for entry in CFG.get("server", {}).get("allowed_ips") or []:
        ip_part, _, comment = str(entry).partition("#")
        ip_part = ip_part.strip()
        if not ip_part:
            continue
        try:
            net = ipaddress.ip_network(ip_part, strict=False)
        except ValueError:
            log.warning("allowed_ips: nieprawidłowy IP/CIDR — %r (pominięto)", entry)
            continue
        out.append((net, comment.strip()))
    return out


ALLOWED_IPS = parse_allowed_ips()

mcp_sessions: dict[str, ClientSession] = {}
mcp_tool_map: dict[str, tuple[str, str]] = {}
gateway_tools: list[dict] = []


def gguf_details(model_name: str) -> dict:
    """Metadane modelu GGUF w formacie wymaganym przez schema Ollamy /api/tags i /api/show."""
    size_match = re.search(r"(\d+(?:\.\d+)?[BM])", model_name)
    quant = model_name.rsplit(":", 1)[-1] if ":" in model_name else "unknown"
    return {
        "family": "llamacpp",
        "format": "gguf",
        "parameter_size": size_match.group(1) if size_match else "unknown",
        "quantization_level": quant,
    }


def active_backends() -> dict:
    """Backendy z `enabled != false` (domyślnie włączony)."""
    return {n: c for n, c in CFG.get("backends", {}).items() if c.get("enabled", True)}


def resolve_backend(model_name: str) -> tuple[str, str, str]:
    """Zwraca (nazwa_backendu, base_url, docelowa_nazwa_modelu). Wyłączone backendy są pomijane."""
    backends = active_backends()
    for bname, bcfg in backends.items():
        prefix = bcfg.get("prefix", "")
        if prefix and model_name.startswith(prefix):
            return bname, bcfg["base_url"].rstrip("/"), model_name[len(prefix):]
    if not backends:
        raise HTTPException(status_code=503, detail="Brak aktywnych backendów (wszystkie enabled: false)")
    first_name, first_cfg = next(iter(backends.items()))
    return first_name, first_cfg["base_url"].rstrip("/"), model_name


def build_builtin_tools() -> list[dict]:
    tools = []
    if CFG.get("search", {}).get("enabled"):
        tools.append({
            "type": "function",
            "function": {
                "name": "srv_ddg_search",
                "description": "Search the web using DuckDuckGo for current facts, documentation, and news.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query"}
                    },
                    "required": ["query"],
                },
            },
        })
    if CFG.get("fetch", {}).get("enabled"):
        tools.append({
            "type": "function",
            "function": {
                "name": "srv_web_fetch",
                "description": "Fetch a webpage URL and extract clean markdown text content.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "Full HTTP/HTTPS URL"}
                    },
                    "required": ["url"],
                },
            },
        })
    return tools


@asynccontextmanager
async def lifespan(app: FastAPI):
    global gateway_tools
    stack = AsyncExitStack()
    tools = build_builtin_tools()

    for srv_name, srv_cfg in (CFG.get("mcp_servers") or {}).items():
        try:
            async with AsyncExitStack() as srv_stack:
                transport = srv_cfg.get("transport", "stdio")
                if transport == "stdio":
                    env = {**os.environ, **(srv_cfg.get("env") or {})}
                    params = StdioServerParameters(
                        command=srv_cfg["command"],
                        args=srv_cfg.get("args", []),
                        env=env,
                    )
                    read, write = await srv_stack.enter_async_context(stdio_client(params))
                elif transport == "http":
                    headers = srv_cfg.get("headers") or {}
                    http_client = None
                    if headers:
                        http_client = await srv_stack.enter_async_context(
                            httpx2.AsyncClient(
                                headers=headers,
                                timeout=httpx2.Timeout(30.0, read=300.0),
                            )
                        )
                    read, write = await srv_stack.enter_async_context(
                        streamable_http_client(srv_cfg["url"], http_client=http_client)
                    )
                else:
                    raise ValueError(f"Unsupported MCP transport: {transport}")

                session = await srv_stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                listed = await session.list_tools()

                await stack.enter_async_context(srv_stack.pop_all())
                mcp_sessions[srv_name] = session

                for t in listed.tools:
                    api_name = f"srv_{srv_name}_{t.name}"
                    mcp_tool_map[api_name] = (srv_name, t.name)
                    tools.append({
                        "type": "function",
                        "function": {
                            "name": api_name,
                            "description": t.description or "",
                            "parameters": t.input_schema,
                        },
                    })
                log.info("MCP '%s' connected (%d tools)", srv_name, len(listed.tools))
        except Exception as exc:
            log.warning("Failed to connect MCP '%s': %s", srv_name, exc)

    gateway_tools = tools
    disabled = [n for n, c in CFG.get("backends", {}).items() if not c.get("enabled", True)]
    if disabled:
        log.info("wyłączone backendy: %s", ", ".join(disabled))
    if ALLOWED_IPS:
        for net, comment in ALLOWED_IPS:
            log.info("dozwolone IP: %s%s", net, f" ({comment})" if comment else "")
    else:
        log.info("allowed_ips: pusta lista — dostęp dla wszystkich IP")
    log.info("LLMGateway v%s — gotowe, %d narzędzi serwera, port %d", __version__, len(gateway_tools), CFG["server"].get("port", 4000))
    try:
        yield
    finally:
        await stack.aclose()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def ip_allowlist_middleware(request: Request, call_next):
    """Odrzuca żądania z IP spoza listy `server.allowed_ips` (pusta lista = dostęp dla wszystkich)."""
    if ALLOWED_IPS:
        client_ip = request.client.host if request.client else ""
        try:
            addr = ipaddress.ip_address(client_ip)
        except ValueError:
            addr = None
        if addr is None or not any(addr in net for net, _ in ALLOWED_IPS):
            log.warning("403 — IP %s nie w allowed_ips (%s)", client_ip or "brak", request.url.path)
            return JSONResponse(
                status_code=403,
                content={"error": {"code": 403, "message": f"IP {client_ip or 'unknown'} not allowed"}},
            )
    return await call_next(request)


async def run_gateway_tool(name: str, args_str: str) -> str:
    try:
        args = json.loads(args_str or "{}")
    except json.JSONDecodeError:
        return "Error: invalid JSON arguments"

    if name == "srv_ddg_search":
        query = args.get("query", "")
        limit = CFG.get("search", {}).get("max_results", 5)

        def _ddg():
            with DDGS() as ddgs:
                return list(ddgs.text(query, max_results=limit))

        try:
            results = await asyncio.to_thread(_ddg)
            return json.dumps(results, ensure_ascii=False) if results else "No results found."
        except Exception as exc:
            return f"Search error: {exc}"

    if name == "srv_web_fetch":
        url = args.get("url", "")
        max_chars = CFG.get("fetch", {}).get("max_chars", 12000)

        def _fetch():
            downloaded = trafilatura.fetch_url(url)
            return trafilatura.extract(downloaded, output_format="markdown") if downloaded else None

        try:
            text = await asyncio.to_thread(_fetch)
            return text[:max_chars] if text else f"Failed to fetch content from {url}"
        except Exception as exc:
            return f"Fetch error: {exc}"

    if name in mcp_tool_map:
        srv_name, orig_name = mcp_tool_map[name]
        try:
            res = await mcp_sessions[srv_name].call_tool(orig_name, arguments=args)
            parts = [c.text for c in res.content if hasattr(c, "text")]
            return "\n".join(parts) if parts else "Empty MCP tool response."
        except Exception as exc:
            return f"MCP tool '{orig_name}' error: {exc}"

    return "Unknown tool"


async def stream_upstream(url: str, payload: dict):
    async with httpx.AsyncClient() as client:
        async with client.stream("POST", url, json=payload, timeout=300.0) as resp:
            async for chunk in resp.aiter_bytes():
                yield chunk


@app.get("/version")
async def version():
    """Zwraca wersję bramki."""
    return JSONResponse(content={"version": __version__, "name": "LLMGateway"})


@app.get("/v1/models")
async def openai_models():
    """Zwraca połączoną listę modeli z llama.cpp (:9931) i Ollama (:11434) w formacie OpenAI."""
    combined = []
    async with httpx.AsyncClient(timeout=5.0) as client:
        for bname, bcfg in active_backends().items():
            prefix = bcfg.get("prefix", "")
            try:
                r = await client.get(f"{bcfg['base_url'].rstrip('/')}/models")
                for m in r.json().get("data", []):
                    combined.append({**m, "id": f"{prefix}{m['id']}", "owned_by": bname})
            except Exception as exc:
                log.debug("Backend '%s' unreachable for /v1/models: %s", bname, exc)
    return JSONResponse(content={"object": "list", "data": combined})


@app.get("/api/tags")
async def ollama_tags():
    """Zwraca połączoną listę modeli ze wszystkich backendów w natywnym formacie Ollamy (/api/tags)."""
    models_out = []
    async with httpx.AsyncClient(timeout=5.0) as client:
        for bname, bcfg in active_backends().items():
            prefix = bcfg.get("prefix", "")
            try:
                if bcfg.get("type") == "ollama":
                    native = bcfg.get("native_url", "http://127.0.0.1:11434").rstrip("/")
                    r = await client.get(f"{native}/api/tags")
                    for m in r.json().get("models", []):
                        prefixed = f"{prefix}{m['name']}"
                        models_out.append({**m, "name": prefixed, "model": prefixed})
                else:
                    r = await client.get(f"{bcfg['base_url'].rstrip('/')}/models")
                    for m in r.json().get("data", []):
                        prefixed = f"{prefix}{m['id']}"
                        created = m.get("created") or 0
                        models_out.append({
                            "name": prefixed,
                            "model": prefixed,
                            "modified_at": datetime.fromtimestamp(created, tz=timezone.utc).isoformat().replace("+00:00", "Z"),
                            "size": m.get("parameters_size") or 0,
                            "digest": "sha256:" + hashlib.sha256(m["id"].encode()).hexdigest(),
                            "details": gguf_details(prefixed),
                        })
            except Exception as exc:
                log.debug("Backend '%s' unreachable for /api/tags: %s", bname, exc)

    return JSONResponse(content={"models": models_out})


@app.post("/api/show")
async def ollama_show(request: Request):
    """Obsługuje zapytania klientów Ollama o metadane wybranego modelu."""
    body = await request.json()
    raw_model = body.get("name") or body.get("model") or ""
    bname, _, target_model = resolve_backend(raw_model)

    if bname == "ollama":
        ocfg = CFG["backends"]["ollama"]
        native = ocfg.get("native_url", "http://192.168.10.2:11434").rstrip("/")
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(f"{native}/api/show", json={**body, "name": target_model, "model": target_model})
            return JSONResponse(content=r.json(), status_code=r.status_code)

    return JSONResponse(content={
        "modelfile": f"FROM {target_model}",
        "details": gguf_details(target_model),
        "capabilities": ["completion", "tools", "thinking"],
        "thinking": {"values": [False, "low", "high", "xhigh"], "default": "high"},
    })


@app.post("/api/web_search")
async def ollama_web_search(request: Request):
    """Endpoint zgodny z ollama.com/api/web_search: POST {query, max_results} -> {results: [{title, url, content}]}."""
    body = await request.json()
    query = body.get("query") or ""
    if not query:
        raise HTTPException(status_code=400, detail="Missing 'query' field")
    if not CFG.get("search", {}).get("enabled"):
        raise HTTPException(status_code=404, detail="Search disabled in config")
    limit = max(1, min(int(body.get("max_results", 5)), 10))

    def _ddg():
        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=limit))

    try:
        raw = await asyncio.to_thread(_ddg)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Search error: {exc}")

    results = [
        {"title": r.get("title", ""), "url": r.get("href", ""), "content": r.get("body", "")}
        for r in raw
    ]
    return JSONResponse(content={"results": results})


@app.post("/api/web_fetch")
async def ollama_web_fetch(request: Request):
    """Endpoint zgodny z ollama.com/api/web_fetch: POST {url} -> {title, content, links}."""
    body = await request.json()
    url = body.get("url") or ""
    if not url:
        raise HTTPException(status_code=400, detail="Missing 'url' field")
    if not CFG.get("fetch", {}).get("enabled"):
        raise HTTPException(status_code=404, detail="Fetch disabled in config")
    max_chars = CFG.get("fetch", {}).get("max_chars", 12000)

    def _fetch():
        downloaded = trafilatura.fetch_url(url)
        if not downloaded:
            return None
        meta = trafilatura.extract_metadata(downloaded)
        markdown = trafilatura.extract(downloaded, output_format="markdown", include_links=True)
        return (meta.title if meta else None), markdown

    try:
        out = await asyncio.to_thread(_fetch)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Fetch error: {exc}")

    if not out or not out[1]:
        raise HTTPException(status_code=422, detail=f"Failed to fetch content from {url}")

    title, markdown = out
    links = list(dict.fromkeys(re.findall(r"\]\((https?://[^)\s]+)\)", markdown)))
    return JSONResponse(content={
        "title": title or "",
        "content": markdown[:max_chars],
        "links": links[:100],
    })


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    want_stream = body.get("stream", False)
    raw_model = body.get("model", "")
    if not raw_model:
        raise HTTPException(status_code=400, detail="Missing 'model' field")

    _, base_url, target_model = resolve_backend(raw_model)
    chat_url = f"{base_url}/chat/completions"
    max_iter = CFG["server"].get("max_tool_iterations", 6)

    # Uwaga: `reasoning_effort` przechodzi 1:1 — serwery llama.cpp (nowsze buildy)
    # akceptują go natywnie (wartości zależą od szablonu chat, np. low/high/xhigh/off),
    # podobnie jak Ollama. Nie tłumaczymy na `think`.

    client_tools = body.get("tools") or []
    existing_names = {t.get("function", {}).get("name") for t in client_tools}
    merged_tools = client_tools + [t for t in gateway_tools if t["function"]["name"] not in existing_names]

    messages = list(body.get("messages", []))
    gateway_tool_names = {t["function"]["name"] for t in gateway_tools}

    async with httpx.AsyncClient() as client:
        data = {}
        for step in range(max_iter):
            probe = {
                **body,
                "model": target_model,
                "messages": messages,
                "tools": merged_tools,
                "stream": False,
            }
            resp = await client.post(chat_url, json=probe, timeout=300.0)
            if resp.status_code >= 400:
                return JSONResponse(content=resp.json(), status_code=resp.status_code)

            data = resp.json()
            msg = data.get("choices", [{}])[0].get("message", {})
            tool_calls = msg.get("tool_calls") or []
            srv_calls = [tc for tc in tool_calls if tc.get("function", {}).get("name") in gateway_tool_names]

            if not srv_calls:
                if want_stream:
                    final_payload = {
                        **body,
                        "model": target_model,
                        "messages": messages,
                        "tools": merged_tools,
                        "stream": True,
                    }
                    return StreamingResponse(
                        stream_upstream(chat_url, final_payload),
                        media_type="text/event-stream",
                    )
                return JSONResponse(content=data)

            messages.append(msg)
            for tc in srv_calls:
                fn = tc["function"]
                log.info("[step %d] Executing %s(%s)", step + 1, fn["name"], fn.get("arguments", "{}"))
                result = await run_gateway_tool(fn["name"], fn.get("arguments", "{}"))
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", str(uuid.uuid4())),
                    "name": fn["name"],
                    "content": result,
                })

        return JSONResponse(content=data)


if __name__ == "__main__":
    import uvicorn
    srv = CFG["server"]
    uvicorn.run(app, host=srv.get("host", "0.0.0.0"), port=srv.get("port", 4000))
    