#!/usr/bin/env bash
#
# Buduje web_gateway.pyz — samodzielny plik Python zipapp z bramką.
#
# Uwaga: zipapp NIE zawiera zależności (fastapi, httpx, uvicorn, mcp…, w tym
# rozszerzenia natywne .so, których zipimport nie obsługuje). Uruchamiaj go
# interpreterem, który je ma — domyślnie `.venv/bin/python`. Shebang w pliku
# wskazuje ten sam interpreter, więc `./web_gateway.pyz` też działa lokalnie.
#
# Użycie:
#   ./build_pyz.sh
#   PYTHON=/usr/bin/python3 ./build_pyz.sh    # inny interpreter
#
set -euo pipefail

cd "$(dirname "$0")"

PY="${PYTHON:-.venv/bin/python}"
OUT="${OUT:-web_gateway.pyz}"

if [ ! -x "$PY" ] && ! command -v "$PY" >/dev/null 2>&1; then
    echo "Błąd: nie znaleziono interpretera '$PY' (ustaw PYTHON=...)" >&2
    exit 1
fi

"$PY" -c "import fastapi, httpx, uvicorn, yaml" 2>/dev/null || {
    echo "Błąd: interpreter '$PY' nie ma wymaganych zależności." >&2
    echo "Zainstaluj je: $PY -m pip install -r requirements.txt" >&2
    exit 1
}

PY_ABS="$PY"
if command -v "$PY" >/dev/null 2>&1; then
    PY_ABS="$(command -v "$PY")"
fi
case "$PY_ABS" in
    /*) ;;
    *) PY_ABS="$(pwd)/$PY_ABS" ;;
esac
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

cp web_gateway.py "$STAGE/web_gateway.py"

# --main web_gateway:run_server → zipapp generuje __main__.py wołający run_server()
"$PY" -m zipapp "$STAGE" \
    --main "web_gateway:run_server" \
    --python "$PY_ABS" \
    --output "$OUT"

chmod +x "$OUT"
echo "Zbudowano: $OUT ($(du -h "$OUT" | cut -f1))"
echo "Uruchomienie: ./$OUT   (albo $PY_ABS $OUT z innego katalogu)"
echo "Config: GATEWAY_CONFIG=/ścieżka/config.yaml ./$OUT"
