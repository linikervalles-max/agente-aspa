"""Teste das APIs do Google usadas pelo agente, com a mensagem de erro EXATA do Google
(API nao ativada no projeto, restricao da chave, faturamento...). A chave nunca aparece."""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

_CACHE: dict[str, Any] = {}
VALIDADE_S = 300

DICAS = {
    "not activated": "a API não está ativada NO PROJETO DA CHAVE. Confira no Google Cloud se o projeto selecionado é o mesmo da chave (APIs e serviços > Credenciais).",
    "not authorized to use this api": "a chave tem RESTRIÇÃO DE API e esta API não está na lista. Em Credenciais > a chave > Restrições de API, inclua esta API (ou escolha 'Não restringir').",
    "billing": "o FATURAMENTO não está ligado no projeto da chave (Faturamento > vincular conta).",
    "referer": "a chave está restrita a SITES (referenciadores HTTP); o servidor não manda referenciador. Em Restrições do aplicativo, use 'Nenhuma' ou 'Endereços IP' com os IPs fixos do Railway.",
    "ip address": "a chave está restrita por IP e o IP do Railway não está na lista. Inclua 162.220.234.240, 152.55.180.240 e 152.55.180.243 ou escolha 'Nenhuma'.",
    "invalid": "a chave é inválida: confira se GOOGLE_MAPS_KEY no Railway foi copiada inteira, sem espaço.",
}


def dica(erro: str) -> str:
    e = (erro or "").lower()
    for k, v in DICAS.items():
        if k in e:
            return v
    return ""


def _chave() -> str:
    return os.environ.get("GOOGLE_MAPS_KEY", "").strip()


def _geocoding(k: str) -> tuple[str, str]:
    r = httpx.get("https://maps.googleapis.com/maps/api/geocode/json", timeout=6,
                  params={"address": "Praça Sete de Setembro, Belo Horizonte, MG", "key": k}).json()
    return r.get("status", "?"), r.get("error_message", "")


def _streetview(k: str) -> tuple[str, str]:
    r = httpx.get("https://maps.googleapis.com/maps/api/streetview/metadata", timeout=6,
                  params={"location": "Praça Sete de Setembro, Belo Horizonte", "key": k}).json()
    return r.get("status", "?"), r.get("error_message", "")


def _static(k: str) -> tuple[str, str]:
    r = httpx.get("https://maps.googleapis.com/maps/api/staticmap", timeout=6,
                  params={"center": "-19.919,-43.938", "zoom": "15", "size": "60x60", "key": k})
    if r.status_code == 200 and r.headers.get("content-type", "").startswith("image"):
        return "OK", ""
    return f"HTTP {r.status_code}", r.text[:300]


def _routes(k: str) -> tuple[str, str]:
    r = httpx.post("https://routes.googleapis.com/directions/v2:computeRoutes", timeout=6,
                   headers={"X-Goog-Api-Key": k, "X-Goog-FieldMask": "routes.duration"},
                   json={"origin": {"address": "Praça Sete, Belo Horizonte"},
                         "destination": {"address": "Praça da Liberdade, Belo Horizonte"}, "travelMode": "DRIVE"})
    if r.status_code == 200:
        return "OK", ""
    try:
        e = r.json().get("error") or {}
        return e.get("status") or f"HTTP {r.status_code}", e.get("message", "")[:300]
    except ValueError:
        return f"HTTP {r.status_code}", r.text[:300]


TESTES = {"Geocoding API (CEP no mapa)": _geocoding, "Street View Static API (vista)": _streetview,
          "Maps Static API (satélite)": _static, "Routes API (rotas e trânsito)": _routes}


def testar(forcar: bool = False) -> dict[str, Any]:
    """{"quando": ts, "apis": {nome: {"status", "erro", "dica"}}} ; {} sem chave."""
    k = _chave()
    if not k:
        return {}
    if not forcar and _CACHE and time.time() - _CACHE.get("quando", 0) < VALIDADE_S:
        return _CACHE
    apis = {}
    for nome, f in TESTES.items():
        try:
            st, erro = f(k)
        except Exception as e:  # noqa: BLE001
            st, erro = f"falha ({type(e).__name__})", ""
        erro = erro.replace(k, "***")
        apis[nome] = {"status": st, "erro": erro, "dica": "" if st == "OK" else dica(erro)}
    _CACHE.clear()
    _CACHE.update(quando=time.time(), apis=apis)
    return _CACHE
