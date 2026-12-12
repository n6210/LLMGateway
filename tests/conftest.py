"""Wspólna konfiguracja testów: importuje web_gateway na testowym configu.

`web_gateway` wczytuje config i uruchamia walidację przy imporcie, więc zanim
go zaimportujemy, ustawiamy `GATEWAY_CONFIG` na minimalny `tests/config.test.yaml`.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["GATEWAY_CONFIG"] = str(Path(__file__).resolve().parent / "config.test.yaml")


@pytest.fixture(scope="session")
def wg():
    import web_gateway

    return web_gateway
