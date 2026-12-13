# TODO — `/mcp`

Endpoint `/mcp` pozostaje w backlogu. Sekcja `mcp_servers` konfiguruje połączenia wychodzące bramki, np. z Exą.

Flaga `server.expose_mcp_search` (wartość logiczna, domyślnie `false`) steruje wyłącznie wystawieniem `/mcp/`. Włączenie endpointu zachowuje działanie `srv_ddg_search` i `srv_web_fetch` w czacie. Sterowanie narzędziami dołączanymi do czatu pozostaje osobną decyzją, jeśli OpenCode ma widzieć tylko swój zestaw narzędzi.

Prototyp transportu na `mcp==2.3.0` jest w `mcpproto/proto.py` (w katalogie repo). Próba z atrapą narzędzia potwierdziła klasyczne `initialize` (2025-11-25) oraz `server/discover`, `tools/list` i `tools/call` dla wersji 2026-07-28. Integracja z bramką i OpenCode pozostaje do sprawdzenia.

## Implementacja

- [ ] Utworzyć `MCPServer("LLMGateway")` z narzędziami:
  - `web_search(query, max_results=5)` przy włączonym `search.enabled`.
  - `web_fetch(url)` przy włączonym `fetch.enabled`.

  W SDK 2.x `MCPServer` pochodzi z `mcp.server.mcpserver`. `FastMCP` to nazwa z SDK 1.x. Plan korzysta ze stabilnego API `mcp==2.3.0`, przypiętego w `requirements.txt`.
- [ ] Zamontować endpoint:

  ```python
  app.mount("/mcp", server.streamable_http_app(
      stateless_http=True,  # brak trwałych sesji SSE przy shutdownie
      streamable_http_path="/",
      transport_security=...,  # walidacja Host i Origin
  ))
  ```

  Klient używa adresu `http://127.0.0.1:4000/mcp/` z końcowym ukośnikiem. `POST /mcp` bez ukośnika przekierowuje kodem `307` na `/mcp/`.
- [ ] Uruchomić `session_manager.run()` w obecnym lifespanie przed `yield`. Przy awarii uruchomienia MCP zapisać błąd w logu i zwracać `503` na `/mcp/`. Reszta bramki działa dalej.
- [ ] Dodać `/mcp` do `_GATEWAY_OWN_PATHS`, żeby referer-proxy go nie przechwytywał. Middleware z allowlistą IP obejmuje zamontowany endpoint.
- [ ] Włączyć walidację `Host` i `Origin`. Domyślnie użyć adresów lokalnych, a dla LAN lub reverse proxy dodać jawne wpisy. Allowlista IP sprawdza adres klienta.
- [ ] W README opisać, że `mcp_servers` bramki powinno wskazywać zewnętrzne serwery. Rozważyć walidację odwołania do własnego endpointu.

## OpenCode V2

Udokumentować w README wpis do `mcp.servers`:

```json
{
  "llmgateway": {
    "type": "remote",
    "url": "http://127.0.0.1:4000/mcp/",
    "codemode": false
  }
}
```

- Klient zobaczy `llmgateway_web_search` i `llmgateway_web_fetch`.
- Domyślna wartość `protocol` to `auto`. `legacy` pozostaje wariantem zgodności.
- `codemode: false` pokazuje narzędzia wprost, z nazwami w formacie `<serwer>_<narzędzie>`.

## Testy

- [ ] Sprawdzić walidację typu `expose_mcp_search` jako wartości logicznej.
- [ ] Przy obu wartościach flagi sprawdzić, czy narzędzia czatu nadal respektują `search.enabled` i `fetch.enabled`.
- [ ] Sprawdzić `initialize`, `tools/list` i `tools/call` dla `web_search` i `web_fetch` z atrapami wyszukiwania i pobierania. Przy domyślnej konfiguracji endpoint zwraca `404`.
- [ ] Sprawdzić integrację na żywo. `opencode mcp list` pokazuje serwer jako `connected`, a czat faktycznie wywołuje jego narzędzia.

## Na przyszłość — dostęp do bramki

- [ ] Dodać wspólną regułę dostępu dla zwykłego API bramki i `/mcp/`. Gdy kontrola dostępu jest włączona, wystarcza adres z allowlisty IP albo poprawny klucz API. Udokumentować konfigurację bramki i klienta.
- [ ] Sprawdzić dostęp z dozwolonego IP bez klucza oraz spoza allowlisty z poprawnym kluczem. Sprawdzić odmowę dla klienta spoza allowlisty z błędnym lub brakującym kluczem.
