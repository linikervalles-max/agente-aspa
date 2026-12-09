"""Previsao do tempo (Open-Meteo, gratuita, sem chave) para avisar sobre chuva em servicos externos."""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date

import httpx

log = logging.getLogger("clima")

CIDADES = {"contagem": (-19.9317, -44.0536), "belo horizonte": (-19.9191, -43.9386)}
TEMPO_S = float(os.environ.get("AGENTE_TEMPO_CLIMA_S", "3"))
CACHE_S = 3600
_CACHE: dict[str, tuple[float, str]] = {}
_TRAVA = threading.Lock()
DIAS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]


def _buscar(lat: float, lon: float) -> dict:
    r = httpx.get("https://api.open-meteo.com/v1/forecast", timeout=TEMPO_S, params={
        "latitude": lat, "longitude": lon, "timezone": "America/Sao_Paulo", "forecast_days": 14,
        "daily": "precipitation_probability_max,precipitation_sum",
    })
    r.raise_for_status()
    return r.json()


def formatar(dados: dict) -> str:
    d = dados.get("daily") or {}
    partes = []
    for dia, prob, mm in zip(d.get("time", []), d.get("precipitation_probability_max", []),
                             d.get("precipitation_sum", [])):
        dt = date.fromisoformat(dia)
        prob = prob if prob is not None else 0
        mm = mm if mm is not None else 0
        chuva = "chuva forte" if mm >= 10 else "chuva" if (prob >= 60 or mm >= 2) else "pode chover" if prob >= 35 else "seco"
        partes.append(f"{DIAS[dt.weekday()]} {dt:%d/%m}: {chuva} ({prob}%, {mm:.0f} mm)")
    return "; ".join(partes)


def previsao(cidade: str, buscar=_buscar) -> str:
    """Texto curto com a previsao de 14 dias, ou "" se nao deu para consultar."""
    chave = "contagem" if "contagem" in (cidade or "").lower() else "belo horizonte"
    with _TRAVA:
        guardado = _CACHE.get(chave)
        if guardado and time.time() - guardado[0] < CACHE_S:
            return guardado[1]
    try:
        texto = formatar(buscar(*CIDADES[chave]))
    except Exception:
        log.warning("previsao do tempo indisponivel para %s", chave)
        return ""
    with _TRAVA:
        _CACHE[chave] = (time.time(), texto)
    return texto
