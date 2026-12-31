#!.venv/bin/python

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import sys
import time
import uuid
from collections import OrderedDict, defaultdict
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import SpooledTemporaryFile

import httpx
import httpx2
import trafilatura
import yaml
from ddgs import DDGS
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from urllib.parse import parse_qs, quote, urlparse
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("web_gateway")


class _PropsProbeLogFilter(logging.Filter):
    """Keep rejected, non-autoloading metadata probes out of INFO logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.INFO or not isinstance(record.args, tuple) or len(record.args) != 5:
            return True

        if record.name == "httpx" and record.msg == 'HTTP Request: %s %s "%s %d %s"':
            method, target, _, status, _ = record.args
        elif record.name == "uvicorn.access" and record.msg == '%s - "%s %s HTTP/%s" %d':
            _, method, target, _, status = record.args
        else:
            return True

        if method != "GET" or status != 400:
            return True
        path, _, query = str(target).partition("?")
        if not path.endswith("/props") or parse_qs(query, keep_blank_values=True).get("autoload") != ["false"]:
            return True

        record.levelno = logging.DEBUG
        record.levelname = "DEBUG"
        # Logger level was already checked when the record was still INFO.
        return logging.getLogger(record.name).isEnabledFor(logging.DEBUG)


_props_probe_log_filter = _PropsProbeLogFilter()
for _logger_name in ("httpx", "uvicorn.access"):
    logging.getLogger(_logger_name).addFilter(_props_probe_log_filter)


__version__ = "1.3.7"

def _resolve_config_path() -> Path:
    """Ścieżka configu: jawny `GATEWAY_CONFIG`, inaczej `config.yaml` obok
    skryptu/pliku `.pyz`, a dopiero na końcu w bieżącym katalogu.

    Wcześniej względne `config.yaml` uzależniało start od cwd — z innego katalogu
    brama nie widziała configu leżącego obok skryptu (mimo opisu w README).
    """
    env = os.environ.get("GATEWAY_CONFIG")
    if env:
        return Path(env)
    candidates: list[Path] = []
    module_file = globals().get("__file__")
    if module_file:
        candidates.append(Path(module_file).resolve().parent)
    if sys.argv and sys.argv[0]:
        candidates.append(Path(sys.argv[0]).resolve().parent)
    candidates.append(Path.cwd())
    for directory in candidates:
        if (directory / "config.yaml").is_file():
            return directory / "config.yaml"
    return candidates[0] / "config.yaml"


CONFIG_PATH = _resolve_config_path()

try:
    CFG = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
except FileNotFoundError:
    log.error("Brak pliku configu: %s — skopiuj config.yaml.example do config.yaml", CONFIG_PATH)
    raise SystemExit(1)
except yaml.YAMLError as exc:
    log.error("Nieprawidłowy YAML w %s: %s", CONFIG_PATH, exc)
    raise SystemExit(1)

if not isinstance(CFG, dict):
    log.error("Config %s: główny element musi być mapą (słownikiem), jest %s",
              CONFIG_PATH, type(CFG).__name__)
    raise SystemExit(1)


def _backend_prefix(bname: str, bcfg: dict) -> str:
    """Prefix modeli backendu, zawsze z końcowym `/`.

    Domyślnie (gdy w configu brak `prefix`) to **klucz backendu** — np. klucz
    `llamacpp1` daje prefix `llamacpp1/`. `prefix` jest opcjonalny: podaj go tylko,
    gdy chcesz inny niż klucz. Końcowy `/` można pominąć — dodamy go sami, więc
    `prefix: "llamaL"` i `prefix: "llamaL/"` są równoważne.
    """
    prefix = bcfg.get("prefix")
    if prefix is None or not str(prefix).strip():
        prefix = bname
    prefix = str(prefix).strip().rstrip("/")
    return prefix + "/" if prefix else ""


_OPENROUTER_MODELS_CACHE_TTL = 300


def _backend_base_url(bcfg: dict) -> str | None:
    default = "https://openrouter.ai/api/v1" if bcfg.get("type") == "openrouter" else None
    return bcfg.get("base_url", default)


def _openrouter_headers(bcfg: dict) -> dict:
    key = bcfg.get("api_key") or os.getenv("OPENROUTER_API_KEY", "")
    if not key.strip():
        raise HTTPException(status_code=503, detail="Brak klucza API OpenRouter")
    return {"Authorization": f"Bearer {key.strip()}"}


def _backend_model_matches(bcfg: dict, model: str) -> bool:
    return bcfg.get("type") != "openrouter" or fnmatchcase(model, bcfg.get("model_filter", "*:free"))


def _require_openrouter_model(bcfg: dict, model: str) -> None:
    if not _backend_model_matches(bcfg, model):
        raise HTTPException(status_code=404, detail="Model poza filtrem OpenRouter")


def _validate_config() -> list[str]:
    """Zbiera problemy z configem (brakujące/nieprawidłowe pola) zamiast pozwalać
    im wybuchnąć surowym KeyError/tracebackem przy pierwszym żądaniu."""
    problems: list[str] = []
    if not isinstance(CFG.get("backends"), dict) or not CFG.get("backends"):
        problems.append("sekcja 'backends' jest wymagana i nie może być pusta")
    else:
        for bname, bcfg in CFG["backends"].items():
            if not isinstance(bcfg, dict):
                problems.append(f"backend '{bname}': wpis musi być słownikiem")
                continue
            base = _backend_base_url(bcfg)
            if not base or not isinstance(base, str):
                problems.append(f"backend '{bname}': wymagane 'base_url' (string)")
            elif not base.startswith(("http://", "https://")):
                problems.append(f"backend '{bname}': 'base_url' musi zaczynać się od http:// lub https://")
            btype = bcfg.get("type", "openai")
            if btype not in ("openai", "ollama", "openrouter"):
                problems.append(f"backend '{bname}': 'type' musi być 'openai', 'ollama' lub 'openrouter' (jest: {btype!r})")
            if btype == "openrouter":
                if not isinstance(bcfg.get("api_key", ""), str):
                    problems.append(f"backend '{bname}': 'api_key' musi być stringiem")
                pattern = bcfg.get("model_filter", "*:free")
                if not isinstance(pattern, str) or not pattern.strip():
                    problems.append(f"backend '{bname}': 'model_filter' musi być niepustym stringiem")
                ttl = bcfg.get("models_cache_ttl", _OPENROUTER_MODELS_CACHE_TTL)
                if type(ttl) is not int or ttl < 0:
                    problems.append(f"backend '{bname}': 'models_cache_ttl' musi być liczbą całkowitą ≥ 0")
            if bcfg.get("prefix") is not None and not isinstance(bcfg.get("prefix"), str):
                problems.append(f"backend '{bname}': 'prefix' musi być stringiem")
            if "enabled" in bcfg and not isinstance(bcfg["enabled"], bool):
                problems.append(f"backend '{bname}': 'enabled' musi być true/false")
            if bcfg.get("webui") and btype == "ollama":
                log.warning("backend '%s': 'webui: true' jest ignorowane dla type=ollama (Ollama nie ma web UI)", bname)
        seen_prefix: dict[str, str] = {}
        for bname, bcfg in CFG["backends"].items():
            if not isinstance(bcfg, dict) or bcfg.get("enabled") is False:
                # Wyłączony backend nie bierze udziału w routingu — jego prefiks
                # nie może blokować startu jako „duplikat”.
                continue
            prefix = _backend_prefix(bname, bcfg)
            if prefix in seen_prefix:
                problems.append(f"backendy '{seen_prefix[prefix]}' i '{bname}' mają ten sam prefiks '{prefix}'")
            else:
                seen_prefix[prefix] = bname
    server = CFG.get("server")
    if not isinstance(server, dict):
        # `server:` (null) dawał crash w parse_allowed_ips zamiast czytelnego błędu.
        problems.append("sekcja 'server' jest wymagana i musi być słownikiem")
        server = {}
    host = server.get("host")
    if host is not None and (not isinstance(host, str) or not host.strip()):
        problems.append("server.host musi być niepustym stringiem")
    port = server.get("port")
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int):
            problems.append("server.port musi być liczbą całkowitą")
        elif not (1 <= port <= 65535):
            problems.append("server.port musi być w zakresie 1–65535")
    rt = server.get("request_timeout")
    if rt is not None and (isinstance(rt, bool) or not isinstance(rt, (int, float)) or rt < 0):
        problems.append("server.request_timeout musi być liczbą ≥ 0 (0 = bez limitu)")
    gs = server.get("graceful_shutdown")
    if gs is not None and (isinstance(gs, bool) or not isinstance(gs, (int, float)) or gs < 0):
        problems.append("server.graceful_shutdown musi być liczbą ≥ 0")
    fai = server.get("forwarded_allow_ips")
    if fai is not None and not (
        (isinstance(fai, str) and fai.strip())
        or (isinstance(fai, list) and fai and all(isinstance(x, str) and x.strip() for x in fai))
    ):
        problems.append("server.forwarded_allow_ips musi być stringiem lub listą stringów (IP proxy)")
    tt = server.get("tool_timeout")
    if tt is not None and (isinstance(tt, bool) or not isinstance(tt, (int, float)) or tt <= 0):
        problems.append("server.tool_timeout musi być liczbą > 0 (sekundy)")
    mti = server.get("max_tool_iterations")
    if mti is not None and (isinstance(mti, bool) or not isinstance(mti, int) or mti < 1):
        problems.append("server.max_tool_iterations musi być liczbą całkowitą ≥ 1")
    ai = server.get("allowed_ips")
    if ai is not None and not isinstance(ai, (list, str)):
        problems.append("server.allowed_ips musi być listą IP/CIDR")
    elif ai:
        # Nieprawidłowy wpis był po cichu pomijany; gdy wszystkie były złe,
        # lista kończyła pusta = dostęp dla wszystkich (fail-open). Od teraz
        # każdy zły wpis to błąd startowy z nazwą wpisu.
        for entry in ([ai] if isinstance(ai, str) else ai):
            ip_part = str(entry).partition("#")[0].strip()
            if not ip_part:
                continue
            try:
                ipaddress.ip_network(ip_part, strict=False)
            except ValueError:
                problems.append(f"server.allowed_ips: nieprawidłowy IP/CIDR {entry!r}")
    for key, field in (("search", "max_results"), ("fetch", "max_chars")):
        sec = CFG.get(key)
        if sec is not None and not isinstance(sec, dict):
            problems.append(f"sekcja '{key}' musi być słownikiem")
        elif isinstance(sec, dict) and sec.get(field) is not None:
            val = sec[field]
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                problems.append(f"{key}.{field} musi być liczbą całkowitą ≥ 1")
    mcp = CFG.get("mcp_servers") or {}
    if not isinstance(mcp, dict):
        problems.append("'mcp_servers' musi być słownikiem")
    else:
        for sname, scfg in mcp.items():
            if not isinstance(scfg, dict):
                problems.append(f"mcp '{sname}': wpis musi być słownikiem")
                continue
            transport = scfg.get("transport", "stdio")
            if transport not in ("stdio", "http"):
                problems.append(f"mcp '{sname}': 'transport' musi być 'stdio' lub 'http' (jest: {transport!r})")
            elif transport == "stdio" and not scfg.get("command"):
                problems.append(f"mcp '{sname}': stdio wymaga 'command'")
            elif transport == "http" and not scfg.get("url"):
                problems.append(f"mcp '{sname}': transport=http wymaga 'url'")
    return problems


_PROBLEMS = _validate_config()
if _PROBLEMS:
    log.error("Config %s wymaga poprawek:", CONFIG_PATH)
    for p in _PROBLEMS:
        log.error("  - %s", p)
    raise SystemExit(1)


def parse_allowed_ips() -> list[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, str]]:
    """Parsuje listę `server.allowed_ips` w formacie "IP # komentarz".

    Komentarz (np. nazwa komputera lub użytkownika) jest documentacyjny —
    trafia do loga startowym. Akceptujemy pojedyncze IP oraz sieci CIDR.
    Pusta lista (lub brak sekcji) = dostęp dla wszystkich.
    """
    out = []
    entries = (CFG.get("server") or {}).get("allowed_ips")
    if not entries:
        return []
    if isinstance(entries, str):
        # Literówka `allowed_ips: "127.0.0.1"` (zamiast listy) nie może po cichu
        # wyłączyć allowlisty: iteracja po stringu dawała same błędne CIDR-y,
        # pusta lista = dostęp dla wszystkich. Traktujemy string jako jeden wpis.
        log.warning("allowed_ips: oczekiwano listy — traktuję string jako pojedynczy wpis")
        entries = [entries]
    attempted = 0
    for entry in entries:
        ip_part, _, comment = str(entry).partition("#")
        ip_part = ip_part.strip()
        if not ip_part:
            continue
        attempted += 1
        try:
            net = ipaddress.ip_network(ip_part, strict=False)
        except ValueError:
            log.warning("allowed_ips: nieprawidłowy IP/CIDR — %r (pominięto)", entry)
            continue
        out.append((net, comment.strip()))
    if attempted and not out:
        # Sama lista błędnych wpisów nie może zamienić się w „allow all”.
        raise ValueError("allowed_ips: żaden wpis nie jest poprawnym IP/CIDR — odmawiam startu (fail-closed)")
    return out


ALLOWED_IPS = parse_allowed_ips()

# Nagłówki dobrane przy proxy web UI (hop-by-hop + te, które httpx nadpisuje sam)
_REQ_STRIP_HEADERS = {"host", "connection", "keep-alive", "transfer-encoding", "content-length", "accept-encoding"}
_RESP_STRIP_HEADERS = {"transfer-encoding", "content-encoding", "content-length", "connection"}

# Aktywne strumienie proxy (SSE web UI, streamowane odpowiedzi) — zamykane przy
# shutdownie, żeby uvicorn nie musiał anulować ich po timeoucie (→ traceback).
_active_streams: set[tuple[httpx.AsyncClient, httpx.Response]] = set()


async def _close_active_streams() -> None:
    """Zamyka wszystkie otwarte strumienie proxy. Wywoływane przy shutdownie
    serwera ZANIM uvicorn czeka na zamknięcie połączeń — dzięki temu generator
    kończy się sam i połączenie znika bez anulowania tasku (brak tracebacku)."""
    for client, resp in list(_active_streams):
        try:
            await resp.aclose()
        except Exception:
            pass
        try:
            await client.aclose()
        except Exception:
            pass
    _active_streams.clear()


def _ip_allowed(client_ip: str) -> bool:
    """Czy IP przechodzi allowlistę (pusta lista = dostęp dla wszystkich)."""
    if not ALLOWED_IPS:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    # IPv4-mapped IPv6 (::ffff:192.168.10.5) — sprawdzaj też zmapowany IPv4,
    # inaczej dual-stack klient fałszywie dostaje 403 mimo dozwolonego adresu.
    candidates = [addr]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        candidates.append(addr.ipv4_mapped)
    return any(c in net for c in candidates for net, _ in ALLOWED_IPS)


def _server_root(base_url: str) -> str:
    """Korzeń serwera backendu (bez `/v1`).

    Frontend llama.cpp odwołuje się do pełnych ścieżek względem korzenia serwera
    (`/v1/models`, `/models/load`, `/props`, `./_app/...`), a `base_url` w configu
    to baza OpenAI-compat (`<korzeń>/v1`). Zdejmujemy końcowe `/v1`, by dostać korzeń.
    """
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[: -len("/v1")]
    return root or base_url


def _backend_native(bcfg: dict) -> str:
    """Natywny (nie-OpenAI) adres backendu Ollama, czyli `base_url` bez `/v1`.

    `native_url` jest OPCJONALNY: domyślnie wyprowadzamy go z `base_url`
    (`_server_root` ocina końcowe `/v1`). Podaj `native_url` tylko, gdy natywny
    Ollama jest pod zupełnie innym adresem niż endpoint OpenAI-compat.
    """
    if bcfg.get("native_url"):
        return str(bcfg["native_url"]).rstrip("/")
    return _server_root(str(bcfg["base_url"]))


def _find_webui_backend(name: str) -> str | None:
    """Klucz configu backendu dla identifiera z URL-a `/ui/<identifier>/`.

    Akceptujemy klucz configu (np. `llamacpp1`) lub jego prefiks bez końcowego `/`
    (np. `llamaL`), żeby URL był przyjaźniejszy niezależnie od tego, jak myślisz o
    backendach. Klucz configu ma pierwszeństwo. Wyłączone backendy (`enabled: false`)
    są pomijane — nie można ich proxy'ować przez web UI.
    """
    backends = {name: cfg for name, cfg in active_backends().items() if cfg.get("type") != "openrouter"}
    if name in backends and backends[name].get("webui"):
        return name
    for bname, bcfg in backends.items():
        if _backend_prefix(bname, bcfg).rstrip("/") == name and bcfg.get("webui"):
            return bname
    return None


def _webui_backend_from_referer(referer: str) -> str | None:
    """Backend dla żądania API frontendu llama.cpp o danym Refererze.

    Frontend (SvelteKit) miesza URL-e względne (`./v1/chat/completions` — te
    idą przez prefiks /ui/<backend>/) z bezwzględnymi (`/v1/models`, `/models/load`,
    `/tokenize`, `/tools` — te omijają prefiks i trafiają w korzeń bramy). Te drugie
    routujemy po Refererze strony /ui/<backend>/, żeby frontend widział docelowy serwer.
    """
    if not referer:
        return None
    path = urlparse(referer).path
    if not path.startswith("/ui/"):
        return None
    return _find_webui_backend(path[len("/ui/"):].split("/", 1)[0])


async def _proxy_to_backend(backend_name: str, subpath: str, request: Request):
    """Przekazuje żądanie do backendu (ścieżka względem jego korzenia) i zwraca odpowiedź ze streamingu."""
    bcfg = CFG["backends"][backend_name]
    base = _server_root(bcfg["base_url"])
    target = f"{base}/{subpath}" if subpath else base + "/"
    if request.url.query:
        target = f"{target}?{request.url.query}"

    fwd_headers = {k: v for k, v in request.headers.items() if k.lower() not in _REQ_STRIP_HEADERS}
    body = await request.body()

    # read=None: web UI llama.cpp trzyma długie połączenia SSE (/models/sse); przy
    # 300 s read-timeout bezczynny strumień rzucał httpx.ReadTimeout (ślad w logu).
    client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=None, write=60.0, pool=10.0))
    try:
        upstream = client.build_request(request.method, target, headers=fwd_headers, content=body if body else None)
        resp = await client.send(upstream, stream=True)
    except Exception as exc:
        await client.aclose()
        log.warning("web UI proxy: backend '%s' niedostępny (%s)", backend_name, exc)
        return JSONResponse(status_code=502, content={"error": {"code": 502, "message": f"backend '{backend_name}' unavailable"}})

    resp_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _RESP_STRIP_HEADERS}

    async def gen():
        _active_streams.add((client, resp))
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        except httpx.HTTPError as exc:
            # Klient dostał już nagłówki — nie da się zmienić statusu. Logujemy
            # i kończymy strumień zamiast rzucać traceback przez ASGI.
            log.warning("web UI proxy: strumień z '%s' przerwany: %s: %s",
                        backend_name, type(exc).__name__, exc)
        finally:
            _active_streams.discard((client, resp))
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(gen(), status_code=resp.status_code, headers=resp_headers)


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


def _openrouter_model_details() -> dict:
    return {"family": "openrouter", "format": "", "parameter_size": "", "quantization_level": ""}


def active_backends() -> dict:
    """Backendy z `enabled != false` (domyślnie włączony)."""
    return {n: c for n, c in CFG.get("backends", {}).items() if c.get("enabled", True)}


_UNREACHABLE_WARN_EVERY = 60.0  # [s] throttle ostrzeżeń o nieosiągalnych backendach
_last_unreachable_warn: dict[str, float] = {}

_NO_PREFIX_WARN_EVERY = 60.0  # [s] throttle ostrzeżeń "model bez prefiksu"
_last_no_prefix_warn: dict[str, float] = {}


def _warn_no_prefix(model_name: str, first_name: str, prefixes: str) -> None:
    """Ostrzeżenie o modelu bez prefiksu, throttlowane per nazwa modelu
    (`_NO_PREFIX_WARN_EVERY` s) — klient z literówką w pętli nie zapcha logu."""
    now = datetime.now(timezone.utc).timestamp()
    last = _last_no_prefix_warn.get(model_name, 0.0)
    if now - last >= _NO_PREFIX_WARN_EVERY:
        _last_no_prefix_warn[model_name] = now
        log.warning("model '%s' nie ma prefiksu — trafia do pierwszego backendu '%s' (dostępne prefiksy: %s)",
                    model_name, first_name, prefixes)


def _warn_unreachable(bname: str, endpoint: str, exc: Exception) -> None:
    """Ostrzeżenie o nieosiągalnym backendcie, throttlowane do raz na
    `_UNREACHABLE_WARN_EVERY` sekund na backend+endpoint (listy modeli są
    odpytywane cyklicznie — bez throttlu log lałby się failami co poll)."""
    key = f"{bname}:{endpoint}"
    now = datetime.now(timezone.utc).timestamp()
    last = _last_unreachable_warn.get(key, 0.0)
    if now - last >= _UNREACHABLE_WARN_EVERY:
        _last_unreachable_warn[key] = now
        log.warning("backend '%s' nieosiągalny (%s): %s", bname, endpoint, exc)


def resolve_backend(model_name: str) -> tuple[str, str, str]:
    """Zwraca (nazwa_backendu, base_url, docelowa_nazwa_modelu). Wyłączone backendy są pomijane."""
    if not isinstance(model_name, str) or not model_name:
        raise HTTPException(status_code=400, detail="Brak lub nieprawidłowa nazwa modelu")
    backends = active_backends()
    # Najdłuższy dopasowany prefiks wygrywa (a/ vs a/b/ → model a/b/x idzie do b);
    # przy remisie (duplikat) pierwszy z configu, jak dotychczas.
    best: tuple[str, str, str] | None = None
    for bname, bcfg in backends.items():
        prefix = _backend_prefix(bname, bcfg)
        if prefix and model_name.startswith(prefix):
            if best is None or len(prefix) > len(_backend_prefix(best[0], backends[best[0]])):
                best = (bname, _backend_base_url(bcfg).rstrip("/"), model_name[len(prefix):])
    if best is not None:
        return best
    if not backends:
        raise HTTPException(status_code=503, detail="Brak aktywnych backendów (wszystkie enabled: false)")
    first_name, first_cfg = next(iter(backends.items()))
    # Brak prefiksu → pierwszy backend. To wygodne przy jednym backendie, ale przy
    # wielu cicho myli (literówka w nazwie modelu = żądanie do przypadkowego serwera),
    # więc przy kilku backendach ostrzegamy w logu.
    if len(backends) > 1:
        prefixes = ", ".join(_backend_prefix(n, c) for n, c in backends.items())
        _warn_no_prefix(model_name, first_name, prefixes)
    return first_name, _backend_base_url(first_cfg).rstrip("/"), model_name


def build_builtin_tools() -> list[dict]:
    tools = []
    if (CFG.get("search") or {}).get("enabled"):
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
    if (CFG.get("fetch") or {}).get("enabled"):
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


def _sanitize_tool_name(raw: str, used: set[str]) -> str:
    """Nazwa narzędzia zgodna z `^[A-Za-z0-9_-]{1,64}$` (wymóg OpenAI);
    kolizje po sanityzacji rozstrzygamy sufiksem `-2`, `-3`…"""
    name = re.sub(r"[^A-Za-z0-9_-]", "_", raw) or "tool"
    if len(name) > 64:
        digest = hashlib.sha256(raw.encode()).hexdigest()[:8]
        name = f"{name[:55]}_{digest}"
    candidate, n = name, 2
    while candidate in used:
        suffix = f"-{n}"
        candidate = name[: 64 - len(suffix)] + suffix
        n += 1
    used.add(candidate)
    return candidate


def _args_preview(arguments) -> str:
    """Krótki podgląd argumentów do loga — bez wylewania potencjalnych sekretów w całości."""
    text = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False, default=str)
    return text[:200] + ("…" if len(text) > 200 else "")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global gateway_tools
    stack = AsyncExitStack()
    tools = build_builtin_tools()
    used_tool_names = {t["function"]["name"] for t in tools}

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
                    api_name = _sanitize_tool_name(f"srv_{srv_name}_{t.name}", used_tool_names)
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

# Ścieżki obsługiwane przez samą bramkę — nigdy nie proxy'owane po Refererze web UI.
_GATEWAY_OWN_PATHS = frozenset({
    "/version", "/v1/models", "/v1/chat/completions",
    "/api/tags", "/api/show", "/api/web_search", "/api/web_fetch",
})


@app.middleware("http")
async def ip_allowlist_middleware(request: Request, call_next):
    """Odrzuca żądania z IP spoza listy `server.allowed_ips` (pusta lista = dostęp dla wszystkich)."""
    client_ip = request.client.host if request.client else ""
    if not _ip_allowed(client_ip):
        log.warning("403 — IP %s nie w allowed_ips (%s)", client_ip or "brak", request.url.path)
        return JSONResponse(
            status_code=403,
            content={"error": {"code": 403, "message": f"IP {client_ip or 'unknown'} not allowed"}},
        )
    return await call_next(request)


@app.middleware("http")
async def webui_referer_middleware(request: Request, call_next):
    """Routuje bezwzględne URL-e API frontendu llama.cpp (`/v1/models`, `/models/load`,
    `/tokenize`, `/tools`…) po Refererze strony `/ui/<backend>/`, żeby frontend
    rozmawiał z konkretnym serwerem; żądania względne (`./v1/...`) idą przez prefiks.

    Allowlista IP jest tu powtórzona celowo: ten middleware skraca do `_proxy_to_backend`
    bez `call_next`, więc wewnętrzny `ip_allowlist_middleware` nigdy by nie odpalił.
    """
    client_ip = request.client.host if request.client else ""
    if not _ip_allowed(client_ip):
        log.warning("403 — IP %s nie w allowed_ips (%s)", client_ip or "brak", request.url.path)
        return JSONResponse(
            status_code=403,
            content={"error": {"code": 403, "message": f"IP {client_ip or 'unknown'} not allowed"}},
        )
    backend = _webui_backend_from_referer(request.headers.get("referer", ""))
    if backend and not request.url.path.startswith("/ui/"):
        path = request.url.path
        # Ścieżki własne bramki zawsze obsługuje bramka — bez tego otwarty web UI
        # (Referer: /ui/<backend>/) przechwytywałby np. /api/tags i /version.
        if (path.rstrip("/") or "/") not in _GATEWAY_OWN_PATHS:
            return await _proxy_to_backend(backend, path.lstrip("/"), request)
    return await call_next(request)


@app.api_route("/ui/{rest:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def webui_prefix(request: Request, rest: str):
    """Prefiksowy proxy web UI backendu: /ui/<backend>/… → <base_url>/…

    Wymaga `webui: true` w konfiguracji backendu. `/ui/<backend>` (bez ukośnika)
    przekierowuje na `/ui/<backend>/`, żeby względne ścieżki assetów frontendu
    (`./_app/…`) resolve'owały się poprawnie.
    """
    name, _, subpath = rest.partition("/")
    backend_name = _find_webui_backend(name)
    if not backend_name:
        raise HTTPException(status_code=404, detail=f"Web UI nie jest włączone dla backendu '{name}'")
    # Tylko dokładny /ui/<name> (bez subpath i bez ukośnika) przekierowujemy na
    # /ui/<name>/ — dzięki temu względne ścieżki assetów frontendu (`./_app/…`)
    # resolve'ują się od katalogu /ui/<name>/. Ścieżki z subpath idą od razu do proxy.
    # Redirect zachowuje identifier użytkownika (prefiks lub klucz configu).
    if not subpath and not request.url.path.endswith("/"):
        return RedirectResponse(url=f"/ui/{name}/", status_code=307)
    return await _proxy_to_backend(backend_name, subpath, request)


def _tool_timeout() -> float:
    """Budżet sekund na jedno narzędzie serwera (DDG/fetch/MCP); domyślnie 60."""
    raw = (CFG.get("server") or {}).get("tool_timeout", 60)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 60.0
    return val if val > 0 else 60.0


async def _search_web(query: str, limit: int) -> list[dict]:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Missing 'query' field")

    def search():
        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=limit))

    return await asyncio.wait_for(asyncio.to_thread(search), timeout=_tool_timeout())


async def _fetch_page(url: str, *, include_metadata: bool = False) -> dict | None:
    if not isinstance(url, str) or not url.strip():
        raise BlockedURLError("Missing 'url' field")
    max_chars = _safe_int((CFG.get("fetch") or {}).get("max_chars"), default=12000, lo=1, hi=10_000_000)

    def fetch():
        downloaded = _fetch_public(url)
        if not downloaded:
            return None
        markdown = trafilatura.extract(downloaded, output_format="markdown", include_links=include_metadata)
        if not markdown:
            return None
        result = {"content": markdown[:max_chars]}
        if include_metadata:
            meta = trafilatura.extract_metadata(downloaded)
            links = dict.fromkeys(re.findall(r"\]\((https?://[^)\s]+)\)", markdown))
            result.update(title=(meta.title or "") if meta else "", links=list(links)[:100])
        return result

    return await asyncio.wait_for(asyncio.to_thread(fetch), timeout=_tool_timeout())


async def run_gateway_tool(name: str, args_str) -> str:
    # Część backendów zwraca `arguments` jako gotowy obiekt, nie string JSON —
    # `json.loads(dict)` rzucał TypeError (nieobsłużony → HTTP 500).
    if isinstance(args_str, dict):
        args = args_str
    else:
        try:
            args = json.loads(args_str or "{}")
        except (json.JSONDecodeError, TypeError, ValueError):
            return "Error: invalid JSON arguments"
    if not isinstance(args, dict):
        return "Error: tool arguments must be a JSON object"

    if name == "srv_ddg_search":
        query = args.get("query", "")
        limit = _safe_int((CFG.get("search") or {}).get("max_results", 5), default=5, lo=1, hi=100)

        try:
            results = await _search_web(query, limit)
            return json.dumps(results, ensure_ascii=False) if results else "No results found."
        except TimeoutError:
            return f"Search timeout after {_tool_timeout():g}s"
        except Exception as exc:
            return f"Search error: {exc}"

    if name == "srv_web_fetch":
        url = args.get("url", "")
        try:
            page = await _fetch_page(url)
            return page["content"] if page else f"Failed to fetch content from {url}"
        except TimeoutError:
            return f"Fetch timeout after {_tool_timeout():g}s"
        except Exception as exc:
            return f"Fetch error: {exc}"

    if name in mcp_tool_map:
        srv_name, orig_name = mcp_tool_map[name]
        try:
            res = await asyncio.wait_for(
                mcp_sessions[srv_name].call_tool(orig_name, arguments=args),
                timeout=_tool_timeout())
            parts = [c.text for c in res.content if hasattr(c, "text")]
            return "\n".join(parts) if parts else "Empty MCP tool response."
        except TimeoutError:
            return f"MCP tool '{orig_name}' timeout after {_tool_timeout():g}s"
        except Exception as exc:
            return f"MCP tool '{orig_name}' error: {exc}"

    return "Unknown tool"


async def _json_body(request: Request) -> dict:
    """Ciało żądania jako dict; nieprawidłowy JSON lub inny typ → 400 zamiast
    nieobsłużonego tracebacku (np. body `[]` wywalało `.get`)."""
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Nieprawidłowe żądanie JSON: {exc}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Treść żądania musi być obiektem JSON")
    return body


def _safe_json(resp: httpx.Response) -> dict:
    """Treść odpowiedzi backendu jako dict; jeśli backend nie zwrócił JSON,
    pakujemy w czytelny błąd zamiast nieobsłużonego tracebacku."""
    try:
        data = resp.json()
    except Exception:
        return {"error": {"code": resp.status_code, "type": "backend_error",
                          "message": (resp.text or "")[:500]}}
    if not isinstance(data, dict):
        return {"error": {"code": resp.status_code, "type": "backend_error",
                          "message": f"backend zwrócił {type(data).__name__} zamiast obiektu JSON"}}
    return data


def _safe_int(value, default: int, lo: int, hi: int) -> int:
    """Bezpieczna konwersja pola żądania na int w zakresie [lo, hi].

    Klient może wysłać `"abc"`, `null`, `3.7` lub ujemną liczbę — zamiast
    ValueError/TypeError (→ traceback 500) dostajemy domyślną wartość przyciętą
    do zakresu.
    """
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(n, hi))


def _as_list_of_dicts(value) -> list[dict]:
    """Pole żądania jako lista słowników; cokolwiek innego (str/None/liczby)
    traktujemy jako puste — zamiast iterować po znakach stringa i wybuchać 500."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, dict)]


def _tool_fn_name(tool) -> str | None:
    """Nazwa funkcji narzędzia albo None, gdy wpis jest zepsuty
    (np. `{"function": null}` — wcześniej wywalało `.get` na None)."""
    fn = tool.get("function") if isinstance(tool, dict) else None
    return fn.get("name") if isinstance(fn, dict) and isinstance(fn.get("name"), str) else None


class BlockedURLError(ValueError):
    """URL wskazuje na sieć prywatną/lokalną lub niedozwolony schemat (SSRF)."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Czy adres jest prywatny/lokalny (blokada SSRF). IPv4-mapped IPv6 mapujemy
    do IPv4, żeby `::ffff:127.0.0.1` też był rozpoznany jako loopback."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    # `not is_global` obejmuje też CGNAT 100.64/10 (zakres Tailscale), którego
    # `is_private` w Pythonie 3.12 NIE oznacza, oraz wszystkie prywatne/lokalne.
    return not ip.is_global


def _validate_public_url(url: str) -> None:
    """Odrzuca URL spoza http/https lub kierujący na sieć prywatną/lokalną.
    Rozwiązuje nazwę hosta i sprawdza KAŻDY uzyskany adres."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise BlockedURLError("dozwolone są tylko adresy http/https")
    host = parsed.hostname
    if not host:
        raise BlockedURLError("brak hosta w URL")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise BlockedURLError(f"nie można rozwiązać hosta '{host}': {exc}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _is_blocked_ip(ip):
            raise BlockedURLError(f"'{host}' ({ip}) to sieć prywatna/lokalna — zablokowane")


_FETCH_MAX_BYTES = 5_000_000


def _fetch_public(url: str) -> str | None:
    """Pobiera URL z walidacją SSRF na KAŻDYM kroku przekierowań (bez podążania
    `follow_redirects`, bo publiczny URL mógłby przekierować do 127.0.0.1)."""
    with httpx.Client(
        follow_redirects=False,
        timeout=15.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; LLMGateway)"},
    ) as client:
        current = url
        for _ in range(6):
            _validate_public_url(current)
            with client.stream("GET", current) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    current = str(resp.url.join(resp.headers["location"]))
                    continue
                if not resp.is_redirect:
                    resp.raise_for_status()
                if int(resp.headers.get("content-length") or 0) > _FETCH_MAX_BYTES:
                    raise BlockedURLError("strona przekracza limit rozmiaru (5 MB)")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > _FETCH_MAX_BYTES:
                        raise BlockedURLError("strona przekracza limit rozmiaru (5 MB)")
                return bytes(buf).decode(resp.encoding or "utf-8", "replace")
    raise BlockedURLError("zbyt wiele przekierowań")


def _upstream_error(exc: Exception, base_url: str) -> JSONResponse:
    """Błąd połączenia/z timeoutem backendu → czytelna odpowiedź (504/502)
    zamiast nieobsłużonego tracebacku ASGI."""
    if isinstance(exc, httpx.TimeoutException):
        log.warning("backend '%s' nie odpowiedział w czasie: %s", base_url, exc)
        return JSONResponse(status_code=504, content={"error": {
            "code": 504, "type": "timeout",
            "message": f"Backend '{base_url}' nie odpowiedział w czasie ({type(exc).__name__}). "
                       f"Zwiększ server.request_timeout w configu.",
        }})
    log.warning("błąd połączenia z backendem '%s': %s", base_url, exc)
    return JSONResponse(status_code=502, content={"error": {
        "code": 502, "type": "upstream_error",
        "message": f"Backend '{base_url}' niedostępny: {type(exc).__name__}: {exc}",
    }})


def _interrupted_error_body(status: int, url: str, exc: httpx.HTTPError) -> JSONResponse:
    log.warning("przerwany odczyt treści odpowiedzi HTTP %d z backendu '%s': %s", status, url, exc)
    return JSONResponse(status_code=status, content={"error": {
        "code": status,
        "type": "backend_error",
        "message": f"Backend zwrócił HTTP {status}. Odczyt treści odpowiedzi został przerwany.",
    }})


async def _close_upstream(resource: httpx.Response | httpx.AsyncClient, url: str) -> None:
    try:
        await resource.aclose()
    except Exception as exc:
        # Błąd sprzątania nie powinien przesłonić odpowiedzi backendu.
        log.warning(
            "błąd zamykania %s dla backendu '%s': %s",
            type(resource).__name__, url, exc, exc_info=not isinstance(exc, httpx.HTTPError),
        )


def _gen_timeout() -> httpx.Timeout:
    """Timeout dla żądań generowania (LLM).

    `server.request_timeout` (sekundy, domyślnie 1800) to limit *bezczynności*
    odczytu — duże modele mogą liczyć pierwszy token minutami, więc sztywne
    300 s kończyło się `httpx.ReadTimeout`. Wartość `0`/`null` = bez limitu
    odczytu (tylko connect/write/pool mają limity).
    """
    raw = CFG.get("server", {}).get("request_timeout", 1800)
    read = None if raw in (None, 0) else float(raw)
    return httpx.Timeout(read, connect=30.0, write=60.0, pool=60.0)


async def open_stream_response(url: str, payload: dict, *, headers: dict | None = None):
    """Otwiera streamujący request do backendu i zwraca odpowiedź z WŁAŚCIWYM
    statusem: 4xx/5xx backendu → `JSONResponse` z tym kodem (a nie 200 + JSON
    w SSE), 200 → `StreamingResponse` SSE. Klient/`resp` zamykane w `finally`.

    `StreamingResponse` ustawia status z góry; bez tego sprawdzenia błąd backendu
    na finalnym streamującym żądaniu wyglądałby dla klienta jak sukces (HTTP 200).
    """
    client = httpx.AsyncClient(headers=headers) if headers else httpx.AsyncClient()
    try:
        req = client.build_request("POST", url, json=payload, timeout=_gen_timeout())
        resp = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        return _upstream_error(exc, url)

    if resp.status_code >= 400:
        try:
            body = await resp.aread()
        except httpx.HTTPError as exc:
            return _interrupted_error_body(resp.status_code, url, exc)
        finally:
            await _close_upstream(resp, url)
            await _close_upstream(client, url)
        try:
            content = json.loads(body)
        except Exception:
            content = {"error": {"code": resp.status_code,
                                 "message": body[:500].decode("utf-8", "replace")}}
        return JSONResponse(content=content, status_code=resp.status_code)

    async def gen():
        _active_streams.add((client, resp))
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        except httpx.HTTPError as exc:
            # Klient dostał już nagłówki 200 — nie da się zmienić statusu; kończymy
            # strumień z czytelnym logiem zamiast nieobsłużonego tracebacku ASGI.
            log.warning("stream do backendu przerwany: %s: %s", type(exc).__name__, exc)
        finally:
            _active_streams.discard((client, resp))
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(gen(), media_type="text/event-stream")


def _chat_index(item: dict, fallback: int) -> int:
    index = item.get("index")
    return index if isinstance(index, int) else fallback


def _chat_tool_routing(
    tool_calls_by_choice: dict[int, dict[int, dict]], gateway_names: set[str], client_names: set[str],
    *, truncated_choices: set[int],
) -> tuple[tuple[int, list[dict]] | None, dict[int, dict[int, int]]]:
    """Wybiera krok bramki albo indeksy wywołań widocznych dla klienta."""
    gateway_step = None
    has_client_calls = False
    client_indices: dict[int, dict[int, int]] = {}
    truncated_indices: dict[int, dict[int, int]] = {}
    gateway_only_choices: list[int] = []
    for choice_index, calls in sorted(tool_calls_by_choice.items()):
        if choice_index in truncated_choices:
            if calls:
                truncated_indices[choice_index] = {}
            continue
        owned = []
        visible = {}
        for index, call in sorted(calls.items()):
            name = _tool_fn_name(call)
            if name in gateway_names:
                owned.append(call)
            elif name in client_names:
                visible[index] = len(visible)
        if visible:
            has_client_calls = True
        elif owned:
            gateway_only_choices.append(choice_index)
        if owned and gateway_step is None:
            gateway_step = (choice_index, owned)
        if len(visible) != len(calls):
            client_indices[choice_index] = visible
    if has_client_calls:
        if gateway_only_choices:
            log.warning(
                "Pominięto wywołania narzędzi bramki w alternatywach %s, "
                "model zwrócił też wywołania klienta w innych alternatywach",
                gateway_only_choices,
            )
        return None, client_indices | truncated_indices
    if gateway_step is None and client_indices:
        raise ValueError("backend zwrócił wyłącznie nieznane wywołania narzędzi")
    return gateway_step, truncated_indices


class _StreamedChatMessage:
    """Składa wiadomość asystenta z delt jednej odpowiedzi modelu."""

    def __init__(self):
        self.text: dict[str, list[str]] = {}
        self.calls: dict[int, dict] = {}
        self.finish_reason: str | None = None

    def add_delta(self, delta: dict) -> None:
        for field in ("content", "reasoning", "reasoning_content"):
            part = delta.get(field)
            if isinstance(part, str):
                self.text.setdefault(field, []).append(part)

        for position, part in enumerate(_as_list_of_dicts(delta.get("tool_calls"))):
            index = _chat_index(part, position)
            call = self.calls.setdefault(index, {"type": "function", "function": {}})
            if isinstance(part.get("id"), str) and part["id"]:
                call["id"] = part["id"]
            function = part.get("function")
            if not isinstance(function, dict):
                continue
            target = call["function"]
            if isinstance(function.get("name"), str):
                target["name"] = target.get("name", "") + function["name"]
            arguments = function.get("arguments")
            if isinstance(arguments, dict):
                target["arguments"] = arguments
            elif isinstance(arguments, str) and not isinstance(target.get("arguments"), dict):
                target["arguments"] = target.get("arguments", "") + arguments

    def as_message(self, calls: list[dict]) -> dict:
        message = {"role": "assistant", "content": None, "tool_calls": calls}
        message.update({field: "".join(parts) for field, parts in self.text.items()})
        return message


async def _chat_sse_lines(chunks):
    """SSE rozdziela wiersze po LF, CRLF lub CR, także na granicy fragmentów."""
    pending = bytearray()
    trailing_cr = False
    async for chunk in chunks:
        if not chunk:
            continue
        if trailing_cr:
            chunk = chunk.removeprefix(b"\n")
        trailing_cr = chunk.endswith(b"\r")
        lines = re.split(rb"\r\n|\r|\n", chunk)
        pending.extend(lines[0])
        if len(lines) > 1:
            yield bytes(pending)
            for line in lines[1:-1]:
                yield line
            pending = bytearray(lines[-1])
    if pending:
        yield bytes(pending)


async def _chat_sse_events(chunks):
    """Zwraca całe zdarzenie SSE i sklejone wiersze data."""
    first_line = True
    lines: list[bytes] = []
    data: list[bytes] = []
    async for line in _chat_sse_lines(chunks):
        if first_line:
            line = line.removeprefix(b"\xef\xbb\xbf")
            first_line = False
        lines.append(line)
        if not line:
            yield b"\n".join(lines) + b"\n", b"\n".join(data)
            lines.clear()
            data.clear()
        else:
            field, _, value = line.partition(b":")
            if field == b"data":
                data.append(value.removeprefix(b" "))
    if lines:
        ending = b"\n\n" if data else b"\n"
        yield b"\n".join(lines) + ending, b"\n".join(data)


def _hide_gateway_sse_calls(wire: bytes, data: bytes, client_indices: dict[int, dict[int, int]]) -> bytes:
    event = json.loads(data)
    changed = False
    for position, choice in enumerate(_as_list_of_dicts(event.get("choices"))):
        indices = client_indices.get(_chat_index(choice, position))
        if indices is None:
            continue
        if not indices and choice.get("finish_reason") == "tool_calls":
            choice["finish_reason"] = "stop"
            changed = True
        delta = choice.get("delta")
        if not isinstance(delta, dict) or "tool_calls" not in delta:
            continue
        fragments = []
        for i, fragment in enumerate(_as_list_of_dicts(delta.pop("tool_calls"))):
            index = _chat_index(fragment, i)
            if index in indices:
                fragments.append({**fragment, "index": indices[index]})
        if fragments:
            delta["tool_calls"] = fragments
        changed = True
    if not changed:
        return wire
    # Zachowaj id, event, retry i komentarze SSE, wymieniając tylko pole data.
    fields = [line for line in wire.split(b"\n") if line and line.partition(b":")[0] != b"data"]
    fields.append(b"data: " + json.dumps(event, separators=(",", ":")).encode())
    return b"\n".join(fields) + b"\n\n"


async def _chat_buffer_chunks(buffer):
    while chunk := buffer.read(64 * 1024):
        yield chunk


async def _replay_chat_stream(buffer, client_indices):
    with buffer:
        buffer.seek(0)
        chunks = _chat_buffer_chunks(buffer)
        if not client_indices:
            async for chunk in chunks:
                yield chunk
            return
        async for wire, data in _chat_sse_events(chunks):
            data = data.strip()
            if data and data != b"[DONE]":
                wire = _hide_gateway_sse_calls(wire, data, client_indices)
            yield wire


async def _buffered_chat_step(client, url: str, payload: dict, gateway_names: set[str], client_names: set[str]):
    # Duże odpowiedzi przenosimy do pliku tymczasowego. Po podjęciu decyzji
    # odtwarzamy końcowe SSE albo odrzucamy zdarzenia kroku wewnętrznego.
    buffer = SpooledTemporaryFile(max_size=1024 * 1024)
    replay = False
    choices: dict[int, _StreamedChatMessage] = defaultdict(_StreamedChatMessage)
    try:
        async with client.stream("POST", url, json=payload, timeout=_gen_timeout()) as response:
            if response.status_code >= 400:
                try:
                    await response.aread()
                except httpx.HTTPError as exc:
                    return _interrupted_error_body(response.status_code, url, exc)
                finally:
                    # HTTPX oznacza odpowiedź jako zamkniętą przed zamknięciem
                    # transportu. Wyjście z client.stream() niczego już nie zamyka.
                    await _close_upstream(response, url)
                return JSONResponse(status_code=response.status_code, content=_safe_json(response))
            active_stream = (client, response)
            _active_streams.add(active_stream)
            try:
                done = False
                async for wire, data in _chat_sse_events(response.aiter_bytes()):
                    data = data.strip()
                    if not data:
                        buffer.write(wire)
                        continue
                    if data == b"[DONE]":
                        buffer.write(wire)
                        done = True
                        break
                    try:
                        event = json.loads(data.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # Komentarz SSE omija parser JSON po stronie klienta.
                        if data.lower() == b"ping":
                            buffer.write(b": ping\n\n")
                        continue
                    if not isinstance(event, dict):
                        raise ValueError("zdarzenie SSE nie zawiera obiektu JSON")
                    if event.get("error"):
                        return JSONResponse(status_code=502, content={"error": event["error"]})
                    buffer.write(wire)
                    for position, choice in enumerate(_as_list_of_dicts(event.get("choices"))):
                        index = _chat_index(choice, position)
                        message = choices[index]
                        delta = choice.get("delta")
                        if isinstance(delta, dict):
                            message.add_delta(delta)
                        reason = choice.get("finish_reason")
                        if isinstance(reason, str):
                            message.finish_reason = reason
                if not done and (not choices or any(message.finish_reason is None for message in choices.values())):
                    raise ValueError("niekompletny strumień SSE")
            finally:
                _active_streams.discard(active_stream)
        gateway_step, client_indices = _chat_tool_routing(
            {index: choice.calls for index, choice in choices.items()}, gateway_names, client_names,
            truncated_choices={index for index, choice in choices.items() if choice.finish_reason == "length"},
        )
        if gateway_step is not None:
            choice_index, calls = gateway_step
            return choices[choice_index].as_message(calls)
        result = StreamingResponse(
            _replay_chat_stream(buffer, client_indices), media_type="text/event-stream",
            background=BackgroundTask(buffer.close),
        )
        replay = True
        return result
    except (httpx.HTTPError, ValueError) as exc:
        return _upstream_error(exc, url)
    finally:
        if not replay:
            buffer.close()


@app.get("/version")
async def version():
    """Zwraca wersję bramki."""
    return JSONResponse(content={"version": __version__, "name": "LLMGateway"})


_openrouter_models_cache: dict[tuple[str, bytes], tuple[float, list[dict]]] = {}
_openrouter_models_locks: dict[tuple[str, bytes], asyncio.Lock] = {}


async def _fetch_openrouter_models(client, url: str, headers: dict) -> list[dict]:
    response = await client.get(url, headers=headers)
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("Brak listy modeli w odpowiedzi OpenRoutera")
    return _as_list_of_dicts(data)


async def _openrouter_models(client, url: str, bcfg: dict) -> list[dict]:
    headers = _openrouter_headers(bcfg)
    ttl = bcfg.get("models_cache_ttl", _OPENROUTER_MODELS_CACHE_TTL)
    if ttl == 0:
        return await _fetch_openrouter_models(client, url, headers)

    key = (url, hashlib.sha256(headers["Authorization"].encode()).digest())
    lock = _openrouter_models_locks.setdefault(key, asyncio.Lock())
    async with lock:
        cached = _openrouter_models_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < ttl:
            return cached[1]
        try:
            models = await _fetch_openrouter_models(client, url, headers)
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and 400 <= exc.response.status_code < 500 and exc.response.status_code != 429:
                _openrouter_models_cache.pop(key, None)
                raise
            if cached is None:
                raise
            _warn_unreachable("openrouter", "/models", exc)
            models = cached[1]
        _openrouter_models_cache[key] = (time.monotonic(), models)
        return models


async def _openai_backend_models(client, bcfg: dict) -> list[dict]:
    url = f"{_backend_base_url(bcfg).rstrip('/')}/models"
    if bcfg.get("type") == "openrouter":
        data = await _openrouter_models(client, url, bcfg)
    else:
        response = await client.get(url)
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
    return [
        model for model in _as_list_of_dicts(data)
        if isinstance(model.get("id"), str) and model["id"] and _backend_model_matches(bcfg, model["id"])
    ]


def _model_has_vision(model: dict) -> bool:
    architecture = model.get("architecture")
    inputs = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    return isinstance(inputs, list) and "image" in inputs


async def _llama_vision(bcfg: dict, target_model: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            models = await _openai_backend_models(client, bcfg)
    except (httpx.HTTPError, ValueError):
        return False
    exact = [model for model in models if model["id"] == target_model]
    if exact:
        return _model_has_vision(exact[0])
    aliases = [
        model for model in models
        if isinstance(model.get("aliases"), list) and target_model in model["aliases"]
    ]
    return len(aliases) == 1 and _model_has_vision(aliases[0])


@app.get("/v1/models")
async def openai_models():
    """Zwraca połączoną listę modeli z llama.cpp (:9931) i Ollama (:11434) w formacie OpenAI."""
    async def fetch_backend(client, bname, bcfg):
        prefix = _backend_prefix(bname, bcfg)
        out = []
        try:
            for m in await _openai_backend_models(client, bcfg):
                out.append({**m, "id": f"{prefix}{m['id']}", "owned_by": bname})
        except Exception as exc:
            _warn_unreachable(bname, "/v1/models", exc)
        return out

    async with httpx.AsyncClient(timeout=5.0) as client:
        parts = await asyncio.gather(*(fetch_backend(client, n, c)
                                       for n, c in active_backends().items()))
    return JSONResponse(content={"object": "list", "data": [m for part in parts for m in part]})


@app.get("/api/tags")
async def ollama_tags():
    """Zwraca połączoną listę modeli ze wszystkich backendów w natywnym formacie Ollamy (/api/tags)."""
    async def fetch_backend(client, bname, bcfg):
        prefix = _backend_prefix(bname, bcfg)
        out = []
        try:
            if bcfg.get("type") == "ollama":
                r = await client.get(f"{_backend_native(bcfg)}/api/tags")
                payload = r.json()
                models = payload.get("models") if isinstance(payload, dict) else None
                for m in models or []:
                    if not (isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"]):
                        continue
                    prefixed = f"{prefix}{m['name']}"
                    out.append({**m, "name": prefixed, "model": prefixed})
            else:
                for m in await _openai_backend_models(client, bcfg):
                    prefixed = f"{prefix}{m['id']}"
                    digest_source = m["id"]
                    if bcfg.get("type") != "openrouter":
                        # OpenCode caches /api/show by digest. Bump the synthetic
                        # digest when vision metadata changes, including after upgrade.
                        digest_source = f"ollama-discovery-v2\0{m['id']}\0{int(_model_has_vision(m))}"
                    try:
                        created = float(m.get("created") or 0)
                    except (TypeError, ValueError):
                        created = 0.0
                    try:
                        modified = datetime.fromtimestamp(created, tz=timezone.utc)
                    except (OverflowError, OSError, ValueError):
                        modified = datetime.fromtimestamp(0, tz=timezone.utc)
                    out.append({
                        "name": prefixed,
                        "model": prefixed,
                        "modified_at": modified.isoformat().replace("+00:00", "Z"),
                        "size": m.get("parameters_size") or 0,
                        "digest": "sha256:" + hashlib.sha256(digest_source.encode()).hexdigest(),
                        "details": _openrouter_model_details() if bcfg.get("type") == "openrouter" else gguf_details(prefixed),
                    })
        except Exception as exc:
            _warn_unreachable(bname, "/api/tags", exc)
        return out

    async with httpx.AsyncClient(timeout=5.0) as client:
        parts = await asyncio.gather(*(fetch_backend(client, n, c)
                                       for n, c in active_backends().items()))
    return JSONResponse(content={"models": [m for part in parts for m in part]})


_llama_thinking_cache: OrderedDict[tuple[str, str], tuple[float, dict]] = OrderedDict()


async def _llama_props_match_model(client: httpx.AsyncClient, native: str, model: str, props: dict) -> bool:
    alias = props.get("model_alias")
    if not isinstance(alias, str) or not alias:
        return False
    if alias == model:
        return True

    # Single-model llama.cpp ignores the model query parameter on /props.
    response = await client.get(f"{native}/v1/models")
    response.raise_for_status()
    payload = response.json()
    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return False
    for entry in models:
        if not isinstance(entry, dict):
            continue
        aliases = entry.get("aliases")
        identifiers = [entry.get("id"), *(aliases if isinstance(aliases, list) else [])]
        if model in identifiers and alias in identifiers:
            return True
    return False


async def _llama_thinking(native: str, model: str) -> dict:
    key = (native, model)
    cached = _llama_thinking_cache.get(key)
    if cached is not None and cached[0] > time.monotonic():
        return cached[1]

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(f"{native}/props", params={"model": model, "autoload": "false"})
            response.raise_for_status()
            props = response.json()
            if not isinstance(props, dict) or props.get("role") == "router":
                return {}
            if not await _llama_props_match_model(client, native, model, props):
                return {}
    except (httpx.HTTPError, ValueError):
        return {}

    caps = props.get("chat_template_caps")
    levels = caps.get("reasoning_effort_levels") if isinstance(caps, dict) else None
    efforts = list(dict.fromkeys(
        level for level in levels
        if isinstance(level, str) and level and level not in {"none", "off", "default"}
    )) if isinstance(levels, list) else []
    # Older builds expose the switch only in the Jinja template.
    toggle = any(
        isinstance(template, str) and re.search(r"\benable_thinking\b", template)
        for template in (props.get("chat_template"), props.get("chat_template_tool_use"))
    )
    if isinstance(caps, dict):
        toggle = caps.get("supports_enable_thinking", toggle) is True
    values = ([False] if toggle or efforts else []) + (efforts or ([True] if toggle else []))
    thinking = {"values": values} if values else {}

    _llama_thinking_cache[key] = (time.monotonic() + 300, thinking)
    _llama_thinking_cache.move_to_end(key)
    if len(_llama_thinking_cache) > 256:
        _llama_thinking_cache.popitem(last=False)
    return thinking


@app.post("/api/show")
async def ollama_show(request: Request):
    """Obsługuje zapytania klientów Ollama o metadane wybranego modelu."""
    body = await _json_body(request)
    raw_model = body.get("name") or body.get("model") or ""
    if not isinstance(raw_model, str) or not raw_model:
        raise HTTPException(status_code=400, detail="Pole 'name'/'model' musi być niepustym stringiem")
    bname, base_url, target_model = resolve_backend(raw_model)
    bcfg = CFG["backends"].get(bname, {})

    if bcfg.get("type") == "ollama":
        native = _backend_native(bcfg)
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(f"{native}/api/show", json={**body, "name": target_model, "model": target_model})
        except httpx.HTTPError as exc:
            return _upstream_error(exc, native)
        return JSONResponse(content=_safe_json(r), status_code=r.status_code)

    if bcfg.get("type") == "openrouter":
        _require_openrouter_model(bcfg, target_model)
        url = f"{base_url}/model/{quote(target_model, safe='/')}"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(url, headers=_openrouter_headers(bcfg))
                response.raise_for_status()
                metadata = _safe_json(response).get("data")
        except httpx.HTTPStatusError as exc:
            return JSONResponse(content=_safe_json(exc.response), status_code=exc.response.status_code)
        except httpx.HTTPError as exc:
            return _upstream_error(exc, url)
        if not isinstance(metadata, dict):
            return _upstream_error(ValueError("brak metadanych modelu"), url)

        supported = metadata.get("supported_parameters")
        supported = supported if isinstance(supported, list) else []
        architecture = metadata.get("architecture")
        inputs = architecture.get("input_modalities") if isinstance(architecture, dict) else None
        capabilities = ["completion"]
        if "tools" in supported:
            capabilities.append("tools")
        if isinstance(inputs, list) and "image" in inputs:
            capabilities.append("vision")
        if "reasoning" in supported or "include_reasoning" in supported:
            capabilities.append("thinking")
        return JSONResponse(content={
            "details": _openrouter_model_details(),
            "capabilities": capabilities,
            "model_info": {"openrouter.context_length": metadata.get("context_length")},
        })

    thinking = await _llama_thinking(_backend_native(bcfg), target_model)
    result = {
        "modelfile": f"FROM {target_model}",
        "details": gguf_details(target_model),
        "capabilities": ["completion", "tools"],
    }
    if await _llama_vision(bcfg, target_model):
        result["capabilities"].append("vision")
    if thinking:
        result["capabilities"].append("thinking")
        result["thinking"] = thinking
    return JSONResponse(content=result)


@app.post("/api/web_search")
async def ollama_web_search(request: Request):
    """Endpoint zgodny z ollama.com/api/web_search: POST {query, max_results} -> {results: [{title, url, content}]}."""
    body = await _json_body(request)
    query = body.get("query")
    if not isinstance(query, str) or not query.strip():
        raise HTTPException(status_code=400, detail="Missing 'query' field")
    if not (CFG.get("search") or {}).get("enabled"):
        raise HTTPException(status_code=404, detail="Search disabled in config")
    limit = _safe_int(body.get("max_results"), default=5, lo=1, hi=10)

    try:
        raw = await _search_web(query, limit)
    except TimeoutError:
        raise HTTPException(status_code=502, detail=f"Search timeout after {_tool_timeout():g}s")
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
    body = await _json_body(request)
    url = body.get("url")
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(status_code=400, detail="Missing 'url' field")
    if not (CFG.get("fetch") or {}).get("enabled"):
        raise HTTPException(status_code=404, detail="Fetch disabled in config")
    try:
        page = await _fetch_page(url, include_metadata=True)
    except BlockedURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except TimeoutError:
        raise HTTPException(status_code=502, detail=f"Fetch timeout after {_tool_timeout():g}s")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Fetch error: {exc}")

    if not page:
        raise HTTPException(status_code=422, detail=f"Failed to fetch content from {url}")

    return JSONResponse(content=page)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await _json_body(request)
    want_stream = body.get("stream") is True
    raw_model = body.get("model")
    if not isinstance(raw_model, str) or not raw_model:
        raise HTTPException(status_code=400, detail="Pole 'model' musi być niepustym stringiem")

    bname, base_url, target_model = resolve_backend(raw_model)
    chat_url = f"{base_url}/chat/completions"
    max_iter = CFG["server"].get("max_tool_iterations", 6)
    bcfg = CFG["backends"][bname]
    headers = None
    if bcfg.get("type") == "openrouter":
        _require_openrouter_model(bcfg, target_model)
        fallback_models = body.get("models", [])
        if not isinstance(fallback_models, list) or any(not isinstance(model, str) for model in fallback_models):
            raise HTTPException(status_code=400, detail="Pole 'models' musi być listą nazw modeli")
        for model in fallback_models:
            _require_openrouter_model(bcfg, model)
        headers = _openrouter_headers(bcfg)

    # Uwaga: `reasoning_effort` przechodzi 1:1 — serwery llama.cpp (nowsze buildy)
    # akceptują go natywnie (wartości zależą od szablonu chat, np. low/high/xhigh/off),
    # podobnie jak Ollama. Nie tłumaczymy na `think`.

    client_tools = [t for t in _as_list_of_dicts(body.get("tools")) if _tool_fn_name(t)]
    client_tool_names = {_tool_fn_name(t) for t in client_tools}
    injected_tools = [t for t in gateway_tools if t["function"]["name"] not in client_tool_names]
    gateway_tool_names = {t["function"]["name"] for t in injected_tools}
    messages = _as_list_of_dicts(body.get("messages"))
    payload = {**body, "model": target_model, "messages": messages,
               "tools": client_tools + injected_tools, "stream": want_stream}

    if want_stream and (not gateway_tool_names or body.get("tool_choice") == "none"):
        return await open_stream_response(chat_url, payload, headers=headers)
    if not want_stream:
        return await _chat_with_tools(chat_url, payload, gateway_tool_names, client_tool_names, max_iter, headers=headers)

    # Przed odesłaniem nagłówków SSE StreamingResponse nie nasłuchuje jeszcze
    # rozłączenia. Przerwij w tym czasie generację i zamknij upstream.
    async def cancel_on_disconnect(generation):
        while (await request.receive())["type"] != "http.disconnect":
            pass
        generation.cancel()

    generation = asyncio.create_task(
        _chat_with_tools(chat_url, payload, gateway_tool_names, client_tool_names, max_iter, headers=headers)
    )
    disconnect = asyncio.create_task(cancel_on_disconnect(generation))
    try:
        return await generation
    except asyncio.CancelledError:
        if disconnect.done() and not disconnect.cancelled() and disconnect.exception() is None:
            return Response(status_code=499)
        raise
    finally:
        disconnect.cancel()
        with suppress(asyncio.CancelledError):
            await disconnect


async def _json_chat_step(client, url: str, payload: dict, gateway_names: set[str], client_names: set[str]):
    try:
        response = await client.post(url, json=payload, timeout=_gen_timeout())
    except httpx.HTTPError as exc:
        return _upstream_error(exc, url)
    data = _safe_json(response)
    if response.status_code >= 400:
        return JSONResponse(content=data, status_code=response.status_code)
    error = data.get("error")
    if isinstance(error, dict) and error.get("type") == "backend_error":
        return JSONResponse(status_code=502, content=data)
    if not gateway_names:
        return JSONResponse(content=data)

    choices = {_chat_index(choice, i): choice for i, choice in enumerate(_as_list_of_dicts(data.get("choices")))}
    messages = {index: choice["message"] for index, choice in choices.items()
                if isinstance(choice.get("message"), dict)}
    calls = {index: dict(enumerate(_as_list_of_dicts(message.get("tool_calls"))))
             for index, message in messages.items()}
    try:
        gateway_step, client_indices = _chat_tool_routing(
            calls, gateway_names, client_names,
            truncated_choices={index for index, choice in choices.items() if choice.get("finish_reason") == "length"},
        )
    except ValueError as exc:
        return _upstream_error(exc, url)
    if gateway_step is not None:
        choice_index, owned = gateway_step
        return {**messages[choice_index], "tool_calls": owned}

    # Routing zwraca tylko indeksy z calls, zbudowanego z messages.
    # Pusta mapa, także dla finish_reason="length", oznacza usunięcie tool_calls.
    for index, visible in client_indices.items():
        message = messages[index]
        if visible:
            message["tool_calls"] = [calls[index][i] for i in visible]
        else:
            message.pop("tool_calls", None)
            if choices[index].get("finish_reason") == "tool_calls":
                choices[index]["finish_reason"] = "stop"
    return JSONResponse(content=data)


async def _chat_with_tools(
    chat_url: str, payload: dict, gateway_names: set[str], client_names: set[str], max_iter: int,
    *, headers: dict | None = None,
):
    messages = payload["messages"]
    client = httpx.AsyncClient(headers=headers) if headers else httpx.AsyncClient()
    try:
        for step in range(1, max_iter + 1):
            if payload["stream"]:
                outcome = await _buffered_chat_step(client, chat_url, payload, gateway_names, client_names)
            else:
                outcome = await _json_chat_step(client, chat_url, payload, gateway_names, client_names)
            if not isinstance(outcome, dict):
                return outcome

            # Do backendu trafiają tylko wywołania, dla których mamy wyniki.
            messages.append(outcome)
            for tc in outcome["tool_calls"]:
                fn = tc["function"]
                if not tc.get("id"):
                    tc["id"] = str(uuid.uuid4())
                arguments = fn.get("arguments", "{}")
                log.info("[step %d] Executing %s(%s)", step, fn["name"], _args_preview(arguments))
                result = await run_gateway_tool(fn["name"], arguments)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": fn["name"],
                    "content": result,
                })

        return JSONResponse(status_code=502, content={"error": {
            "code": 502, "type": "tool_loop_exceeded",
            "message": f"Model przekroczył limit {max_iter} kroków narzędzi bez finalnej odpowiedzi.",
        }})
    finally:
        await _close_upstream(client, chat_url)


import uvicorn


class GatewayServer(uvicorn.Server):
    async def shutdown(self, sockets=None):
        # Najpierw domykamy aktywne strumienie proxy (SSE web UI itp.), żeby
        # ich taski zakończyły się same PRZED czekaniem uvicorna. Bez tego
        # uvicorn po timeoucie anuluje task i loguje traceback CancelledError.
        await _close_active_streams()
        await super().shutdown(sockets=sockets)


def _uvicorn_kwargs(srv: dict) -> dict:
    """Parametry uvicorna. `proxy_headers`/`forwarded_allow_ips` ustawiamy JAWNIE:
    domyślnie uvicorn ufa nagłówkom X-Forwarded-* tylko od 127.0.0.1/::1 (i czyta
    env FORWARDED_ALLOW_IPS) — semantyka allowlisty IP nie może zależeć od ukrytych
    domyślnych. Za lokalnym reverse-proxy ustaw forwarded_allow_ips na jego IP."""
    return {
        "host": srv.get("host", "0.0.0.0"),
        "port": srv.get("port", 4000),
        "timeout_graceful_shutdown": srv.get("graceful_shutdown", 10),
        "proxy_headers": True,
        "forwarded_allow_ips": srv.get("forwarded_allow_ips", "127.0.0.1,::1"),
    }


def run_server() -> None:
    """Uruchamia serwer uvicorn. Wydzielone, by dało się uruchomić także z
    `web_gateway.pyz` (zipapp woła `web_gateway:run_server`)."""
    # timeout_graceful_shutdown: bez tego uvicorn czeka w nieskończoność na otwarte
    # połączenia (web UI llama.cpp trzyma SSE /models/sse) → restart "wisi".
    config = uvicorn.Config(app, **_uvicorn_kwargs(CFG["server"]))
    GatewayServer(config).run()


if __name__ == "__main__":
    run_server()
