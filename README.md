# LLMProxy — bramka dla llama.cpp, Ollamy i OpenRoutera

**Wersja: 1.3.7** · [github.com/n6210/LLMGateway](https://github.com/n6210/LLMGateway)

Jedno API, wielu backendów. Bramka (FastAPI) agreguje **llama.cpp**, **Ollamę** i **OpenRoutera**
pod jeden adres i wystawia je jako:

- **OpenAI-compatible** (`/v1/models`, `/v1/chat/completions`) — dla klientów OpenAI SDK, opencode itp.,
- **Ollama-native** (`/api/tags`, `/api/show`) — dla discovery modeli w opencode,
- **Ollama web-search** (`/api/web_search`, `/api/web_fetch`) — zgodne ze schematem `ollama.com/api/*`.

Dodatkowo brama wykonuje **server-side tool loop**: dołącza wyszukiwanie
DuckDuckGo, pobieranie stron i narzędzia z serwerów MCP do żądania czatu
i wykonuje ich wywołania po stronie serwera. Klient nie musi konfigurować
własnych narzędzi. Model i backend muszą obsługiwać `tool_calls`.

---

## Architektura

```
                    ┌──────────────────────────────────────────┐
 opencode / SDK ──▶ │  web_gateway.py  (port 4000)             │
                    │                                          │
                    │  routing po prefiksie nazwy modelu:      │
                    │    llamaL/…  → llama.cpp  :9931          │
                    │    llamaR/…  → llama.cpp  :9932          │
                    │    ollamaR/… → Ollama     :11434         │
                    │                                          │
                    │  tool loop (do 6 kroków):                │
                    │    srv_ddg_search   (DuckDuckGo)         │
                    │    srv_web_fetch    (trafilatura)        │
                    │    srv_<mcp>_*      (mostek MCP)         │
                    └──────────────────────────────────────────┘
```

Nazwa modelu `prefiks+model nazwa` determinuje backend — prefiksy są
konfigurowalne, więc można spinąć dowolną liczbę serwerów tego samego typu
(np. `llamacpp1`, `llamacpp2`).

## Endpoints

| Endpoint | Metoda | Format | Opis |
|---|---|---|---|
| `/v1/models` | GET | OpenAI | Złączona lista modeli wszystkich backendów |
| `/api/tags` | GET | Ollama | Lista modeli w natywnym formacie Ollamy (discovery w opencode) |
| `/api/show` | POST | Ollama | Metadane modelu (modelfile/details/capabilities) |
| `/v1/chat/completions` | POST | OpenAI | Chat z automatycznym tool loopem (stream i non-stream) |
| `/api/web_search` | POST | Ollama-compatible | Wyszukiwanie sieciowe (DDG) |
| `/api/web_fetch` | POST | Ollama-compatible | Pobranie i ekstrakcja treści strony |
| `/version` | GET | JSON | Wersja bramki: `{"version": "1.3.7", "name": "LLMGateway"}` |

### `/api/tags` — wymagane metadane

Aby discovery w opencode zadziałał, wpisy llama.cpp muszą być zgodne ze
schema Ollamy: `modified_at`, `size`, `digest` oraz `details`
(`parameter_size`, `quantization_level` — parsowane z nazwy modelu GGUF).
Wpis dla Ollamy dostaje prefiks 1:1.

### `/api/web_search` i `/api/web_fetch`

Zgodne z dokumentacją `docs.ollama.com/capabilities/web-search`:

```bash
curl http://127.0.0.1:4000/api/web_search \
  -H "Content-Type: application/json" \
  -d '{"query": "opencode latest release", "max_results": 5}'
# → {"results": [{"title": "...", "url": "...", "content": "..."}]}

curl http://127.0.0.1:4000/api/web_fetch \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com"}'
# → {"title": "...", "content": "...", "links": ["..."]}
```

`max_results` jest przycinane do 10 (limity Ollamy). Oba endpointy
respektują flagi `search.enabled` / `fetch.enabled` z configu.
Zwracane `content` dla search to snippet DDG, dla fetch — wyeksstraktowany
markdown (trafilatura) przycięty do `fetch.max_chars`.

`/api/web_fetch` (i narzędzie `srv_web_fetch`) ma **ochronę przed SSRF**:
dozwolone są tylko `http`/`https`, a każde przekierowanie jest walidowane —
adresy prywatne/lokalne (`127.0.0.0/8`, `10/8`, `172.16/12`, `192.168/16`,
`169.254/16`, `::1`, IPv4-mapped IPv6 itd.) oraz `file://` są odrzucane
(HTTP 400 / `Fetch error`).

## Konfiguracja (`config.yaml`)

```yaml
server:
  host: "0.0.0.0"
  port: 4000
  max_tool_iterations: 6        # ile kroków tool loop na jedno żądanie
  tool_timeout: 60              # [s] budżet na jedno narzędzie serwera (search/fetch/MCP)
  request_timeout: 1800         # [s] limit bezczynności backendu przy generowaniu
                                # (0/null = bez limitu; duże modele liczą pierwszy token długo)
  allowed_ips:                  # allowlista: "IP # komentarz"
    - "127.0.0.1 # lokalny opencode"
    # - "192.168.1.15 # laptop"
    # - "192.168.1.0/24 # sieć LAN"
  # forwarded_allow_ips: "127.0.0.1,::1"  # tylko za lokalnym reverse-proxy (jego IP)

backends:
  llamacpp1:
    type: "openai"              # "openai" | "ollama"
    base_url: "http://127.0.0.1:9931/v1"
    prefix: "llamaL/"           # nazwy modeli: llamaL/<model>
    enabled: true               # false = wyłącz backend (pomijany w routingu i listach)
  llamacpp2:
    type: "openai"
    base_url: "http://127.0.0.1:9932/v1"
    prefix: "llamaR/"
  ollama:
    type: "ollama"
    base_url: "http://127.0.0.1:11434/v1"
    # native_url: "http://127.0.0.1:11434"  # OPCJONALNY: domyślnie base_url bez "/v1"
    prefix: "ollamaR/"

search:
  enabled: true
  provider: "duckduckgo"
  max_results: 5

fetch:
  enabled: true
  max_chars: 12000              # przycinanie wyeksstraktowanego markdown

mcp_servers:
  exa:
    transport: "http"           # "stdio" | "http"
    url: "https://mcp.exa.ai/mcp"
    # headers:
    #   x-api-key: "KEY"
```

- **backendy** — dowolna liczba; routing po prefiksie działa dla każdego
  backendu niezależnie, `/api/tags` iteruje po wszystkich (nazwy backendów
  mogą być dowolne — `llamacpp`, `llamacpp1`, …). Flaga **`enabled: false`**
  wyłącza dany backend: nie pojawia się w `/api/tags`, `/v1/models` ani w
  routingu (domyślnie `true`, więc stare configi działają bez zmian).
  Flaga **`webui: true`** (dla backendów llama.cpp) wystawia ich wbudowane
  web UI pod `/ui/<backend>/` — patrz sekcja [Web UI llama.cpp](#web-ui-llamacpp).
- **prefix** (modeli) — **opcjonalny**. Gdy go brak, domyślnie jest **kluczem
  backendu** (np. klucz `llamacpp1` → modele `llamacpp1/<model>`). Podaj go tylko,
  gdy chcesz inny niż klucz. **Końcowy `/` można pominąć** — bramka sam go dodaje,
  więc `prefix: "llamaL"` i `prefix: "llamaL/"` są równoważne (również z odstępem).
- **mcp_servers** — narzędzia serwerów MCP trafiają do żądania jako
  `srv_<nazwa-serwera>_<nazwa-narzędzia>`. Połączenia są nawiązywane przy
  starcie; awaria jednego serwera nie wywraca bramy (warning w logach).
- **allowed_ips** — allowlista dostępu w formacie `"IP # komentarz"`
  (komentarz = nazwa komputera/użytkownika, trafia do loga startowego).
  Akceptowane są pojedyncze IP i sieci CIDR. Żądanie z IP spoza listy
  dostaje `403`. **Pusta lista lub brak sekcji = dostęp dla wszystkich**
  (docker/serwer publiczny: ustaw host `0.0.0.0` i uzupełnij listę).
- Ścieżka konfiguracji: `config.yaml` obok skryptu (lub pliku `.pyz`) —
  **niezależnie od bieżącego katalogu**; nadpisywana zmienną środowiskową
  `GATEWAY_CONFIG=/sciezka/config.yaml` (ma pierwszeństwo).

## Instalacja i uruchomienie

```bash
cd ~/Public/LLMProxy
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/python ./web_gateway.py
```

Wymagania: Python 3.12; bezpośrednie zależności w `requirements.txt`
(`ddgs`, `fastapi`, `httpx`, `httpx2`, `mcp`, `trafilatura`, `PyYAML`, `uvicorn`).

Logi lecą na stdout w formacie `YYYY-MM-DD HH:MM:SS [INFO] ...`:

```
2026-12-10 22:37:12 [INFO] [step 1] Executing srv_ddg_search({"query": "..."})
2026-12-10 22:37:12 [INFO] MCP 'exa' connected (N tools)
```

Trwały zapis do pliku:

```bash
./.venv/bin/python ./web_gateway.py >> gateway.log 2>&1
```

### Testy

Testy jednostkowe czystych funkcji (bez sieci i bez uruchamiania bramki) są w
katalogu `tests/`:

```bash
./.venv/bin/pip install -r requirements-dev.txt   # doinstalowuje pytest
./.venv/bin/python -m pytest tests/ -v
```

Testy wczytują własny minimalny config `tests/config.test.yaml` (przez
`GATEWAY_CONFIG` w `tests/conftest.py`), więc nie wymagają produkcyjnego
`config.yaml`.

### Pakowanie do `web_gateway.pyz`

```bash
./build_pyz.sh            # tworzy web_gateway.pyz (Python zipapp)
./web_gateway.pyz         # uruchomienie (shebang wskazuje .venv/bin/python)
```

`web_gateway.pyz` to pojedynczy plik zipapp, ale **nie zawiera zależności**
(zipimport nie obsługuje rozszerzeń natywnych `.so`), więc uruchamiaj go
interpreterem, który je ma — domyślnie `.venv/bin/python`. Inny interpreter:
`PYTHON=/usr/bin/python3 ./build_pyz.sh`. Config podaj przez
`GATEWAY_CONFIG=/ścieżka/config.yaml ./web_gateway.pyz`.


## Integracja z opencode

W `~/.config/opencode/opencode.json` wystarczy skierować provider `ollama`
na bramę — modele są wtedy **auto-discovered** z `/api/tags`:

```jsonc
{
  "providers": {
    "ollama": {
      "name": "Spark",
      "settings": { "baseURL": "http://127.0.0.1:4000/v1" }
    }
  }
}
```

Modele pojawią się jako `ollama/llamaL/<model>`, `ollama/llamaR/<model>`,
`ollama/ollamaR/<model>`. Discovery wymaga zgodnych metadanych w `/api/tags`
(patrz wyżej) — bez nich opencode odrzuca odpowiedź SchemaError.

Uwagi:

- Obrazy: `/api/show` zgłasza `vision` dla modeli llama.cpp, których
  metadane `/v1/models` zawierają `image` w `architecture.input_modalities`.
  Jeśli metadane są niedostępne, bramka nie zakłada obsługi obrazów.
  Zmiana możliwości modelu zmienia `digest` w `/api/tags`, aby opencode
  ponownie pobrał `/api/show`.
- Myślenie (reasoning):
  - `/api/show` dla backendów llama.cpp odczytuje przełącznik i poziomy
    myślenia z `/props` z parametrem `autoload=false`. Metadane są
    przechowywane przez 5 minut. Gdy bramka nie ma danych dla danego modelu,
    pomija `thinking`. Dla Ollamy przekazuje natywne metadane 1:1.
  - Parametr `reasoning_effort` (format OpenAI) przechodzi przez bramę
    1:1 — zarówno serwery llama.cpp (nowsze buildy), jak i Ollama
    akceptują go natywnie. `off` wyłącza rozumowanie deterministycznie.
    **Dostępne poziomy zależą od szablonu chat danego modelu** — np. Qwen4
    na llama.cpp przyjmuje `low`/`high`/`xhigh` (`medium` → błąd 400,
    `extra-high` → błąd szablonu), więc listę warto zweryfikować
    (`curl .../v1/chat/completions` z daną wartością).
  - opencode włącza poziomy myślenia (`/thinking`) tylko dla modeli,
    którym ręcznie zdefiniowano `capabilities.reasoning` w
    `opencode.json` — discovery z `/api/show` tego nie robi
    (znany limitation, opencode #47359). Przykład:

    ```jsonc
    "providers": {
      "ollama": {
        "models": {
          "llamaR/ggml-org/Qwen4-35B-A3B-GGUF:Q8_0": {
            "capabilities": {
              "reasoning": {
                "supported": true,
                "effort": ["low", "high", "xhigh"],
                "toggle": true
              }
            }
          }
        }
      }
    }
    ```

    Lista `effort` decyduje, jakie poziomy pokaże `/thinking`
    (warianty `low`/`high`/`xhigh`); `toggle: true` pozwala je wyłączać.
- llama.cpp z `--sleep-idle-seconds 30`: modele pozostają na liście, ale
  pierwsze żądanie po uśpieniu jest wolniejsze (wybudzenie).
- Natywny `websearch` w opencode nie ma providera `ollama` (exa, firecrawl,
  parallel, tavily, tinyfish). Bramkowy `/api/web_search` mogą użyć
  inni klienci (SDK Ollamy, własne narzędzia) lub plugin
  `opencode-ollama-websearch`.

## OpenRouter

Wpisz klucz jako `api_key` w lokalnym `config.yaml`. Dodaj backend pod
istniejącą sekcją `backends`.

```yaml
  openrouter:
    type: "openrouter"
    enabled: true
    api_key: "TWÓJ_KLUCZ_OPENROUTER"
    model_filter: "*:free"
    models_cache_ttl: 300
```

Modele pojawią się w `/v1/models` i `/api/tags` pod identyfikatorami
`openrouter/<dostawca>/<model>:free`. Tego ID użyj w `/v1/chat/completions`.
Klucz jest przekazywany przez bramkę do OpenRoutera. Jeśli `api_key` jest
puste, bramka sprawdza zmienną środowiskową `OPENROUTER_API_KEY`.

`model_filter` to wzorzec glob dopasowywany do ID z OpenRoutera. Domyślne
`*:free` wybiera warianty kończące się na `:free`. Przykładowe
`qwen/*:free` ogranicza wynik do Qwen, a `*` dopuszcza wszystkie modele,
w tym płatne. Filtr obowiązuje też przy wywołaniu czatu.

`models_cache_ttl` określa, przez ile sekund `/v1/models` i `/api/tags`
korzystają z tej samej listy modeli OpenRoutera. Domyślna wartość to `300`.
Pierwsze żądanie po upływie tego czasu odświeża listę. Przy chwilowym błędzie
OpenRoutera bramka zwraca ostatnią udaną listę i ponawia próbę po kolejnym
interwale. Ustaw `0`, aby odpytywać OpenRouter przy każdym żądaniu o listę.

## Web UI llama.cpp

Nowe buildy `llama-server` mają wbudowane web UI (frontend SvelteKit "Llama
Chat") serwowane pod `/`. Bramka może je wystawiać przez proxy pod prefiksem,
dzięki czemu web UI konkretnego backendu otwierasz z jednego miejsca (i pod
tą samą allowlistą IP):

```yaml
backends:
  llamacpp1:
    type: "openai"
    base_url: "http://127.0.0.1:9931/v1"
    prefix: "llamaL/"
    webui: true        # → http://gateway:4000/ui/llamacpp1/  (lub /ui/llamaL/)
```

- Identifier w URL to **klucz configu** (`llamacpp1`) **lub prefiks bez `/`**
  (`llamaL`) — oba działają; klucz configu ma pierwszeństwo.
- `/ui/<backend>` (bez ukośnika) przekierowuje (307) na `/ui/<backend>/`,
  żeby względne ścieżki assetów frontendu (`./_app/…`) resolve'owały się
  od katalogu `/ui/<backend>/`.
- Frontend miesza URL-e względne (`./v1/chat/completions` → idą przez
  prefiks) z bezwzględnymi (`/v1/models`, `/models/load`, `/tokenize`,
  `/tools`). Te drugie bramka routuje po nagłówku `Referer` strony
  `/ui/<backend>/`, więc frontend rozmawia z właściwym serwerem (lista modeli
  w pickerze to modele danego backendu, bez prefiksu bramy).
- `webui` domyślnie wyłączone; Ollama nie ma tego web UI (zostaw bez flagi).
- Allowlista IP obowiązuje także dla `/ui/…` (żądania z niedozwolonego IP
  dostają 403).

## Jak działa tool loop

1. Klient (np. opencode) wysyła `tools` w żądaniu OpenAI.
2. Brama scala narzędzia klienta z własnymi (`srv_ddg_search`, `srv_web_fetch`) i
   MCP (`srv_<serwer>_*`), duplikaty pominięte.
3. Gdy wszystkie wywołania w kroku należą do bramy, brama wykonuje je,
   dokłada wiadomości `role: "tool"` z wynikami i ponawia żądanie.
   Limit pętli określa `max_tool_iterations`.
4. W trybie strumieniowania brama wysyła jedno żądanie `stream: true` na krok
   modelu. Jeśli musi rozpoznać wywołania własnych narzędzi, buforuje zdarzenia
   do końca kroku. Krok bez takich wywołań trafia do klienta jako SSE z tego
   samego żądania. Przy braku dołączonych narzędzi bramy lub z
   `tool_choice: "none"` strumień trafia do klienta na bieżąco.

W kroku mieszanym brama zwraca klientowi jego wywołania z oryginalnymi
identyfikatorami, a własne wywołania z tego kroku pomija. Po otrzymaniu wyników
klienta model może ponownie zgłosić narzędzia bramy. Reguła obowiązuje dla SSE
i zwykłych odpowiedzi JSON. Brama rozpoznaje narzędzia klienta po definicjach
w jego żądaniu. W pętli bramy krok z samymi nieznanymi wywołaniami zwraca `502`.

Przy `n > 1` reguła dotyczy wszystkich alternatyw zwróconych przez backend.
Gdy jedna alternatywa zawiera wywołanie klienta, a inna wyłącznie wywołania
bramy, brama pomija swoje wywołania i loguje indeksy takich alternatyw.
Alternatywa bez treści może wtedy wrócić jako puste `stop`. Klient, który
odczytuje tylko pierwszą alternatywę i korzysta z narzędzi, powinien używać
`n: 1`.

Przy `finish_reason: "length"` brama pomija wszystkie wywołania narzędzi z tej
alternatywy. Zwracana klientowi alternatywa zachowuje treść i powód `length`.

Przykład użycia bez klienta:

```bash
curl http://127.0.0.1:4000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model": "ollamaR/qwen4:35b-a3b",
       "messages": [{"role": "user", "content": "Poszukaj: opencode latest release"}]}'
```

W logach bramy wtedy widać `[step N] Executing ...`.

## Znane szczegóły / pułapki

- **`pkill -f`** — pattern dopasowuje też własną linię poleceń; zabijaj po
  konkretnym PID.
- **`duckduckgo_search` → `ddgs`** — pakiet został przemianowany; używamy
  `ddgs` (identyczne API `DDGS().text()`).
- `/api/tags` iteruje po wszystkich backendach **po typie**, nie po sztywnej
  nazwie `llamacpp` — zmiana nazw backendów nie łamie discovery.
- Brama nie ma autoryzacji — bind `0.0.0.0` wystawia ją w sieci; jeśli
  to istotne, zmień `host` na `127.0.0.1` albo dodaj reverse-proxy z auth.
- **Restart a otwarte web UI** — karta web UI llama.cpp trzyma długie SSE
  (`/ui/<backend>/models/sse`). Przy shutdownie brama domyka aktywne strumienie
  proxy *przed* czekaniem uvicorna (`GatewayServer.shutdown` → `_close_active_streams`),
  więc restart jest natychmiastowy i **bez tracebacku `CancelledError`**. W logu
  pojawi się jedynie `web UI proxy: strumień ... przerwany: ReadError` — to
  oczekiwane. `server.graceful_shutdown` (domyślnie 10 s) to limit awaryjny.
