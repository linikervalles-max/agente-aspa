"""Vista do local para servicos tecnicos (fachada, vidros, ACM, pisos em predio): Street View e satelite.

O agente nao manda nada disso ao cliente. Quando o pedido e tecnico e ja tem endereco, o quadro da
atendente ganha um link assinado para /vista, que mostra a foto da rua (Google Street View Static),
o satelite (Google Maps Static) e uma estimativa automatica de porte (andares, altura aproximada,
tipo de fachada, se ha vidro ou revestimento metalico), feita na primeira abertura e guardada em
memoria. A chave do Google nunca sai do servidor: as imagens passam por /vista/img.
Precisa ativar no Google Cloud: Street View Static API e Maps Static API (mesma GOOGLE_MAPS_KEY).
AGENTE_VISTA=0 desliga.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from typing import Any

import httpx

log = logging.getLogger("vista")
TEMPO_S = 8.0
MODELO = os.environ.get("VISTA_MODELO", os.environ.get("FICHAS_MODELO", "claude-haiku-5-5"))
_ESTIMATIVAS: dict[str, dict] = {}
_TRAVA = threading.Lock()

TECNICOS = re.compile(r"fachada|vidr|janela|acm|altura|pr[eé]dio|pastilha|revestimento|telhado|calha|"
                      r"letreiro|pele de vidro|alpinis|rapel|marquise|muro|externa", re.IGNORECASE)


def _chave() -> str:
    return os.environ.get("GOOGLE_MAPS_KEY", "")


def ligado() -> bool:
    return os.environ.get("AGENTE_VISTA", "1") == "1" and bool(_chave())


def _segredo() -> bytes:
    return (os.environ.get("AGENTE_TOKEN") or os.environ.get("PAINEL_SENHA") or "vista").encode()


def assinar(endereco: str) -> str:
    """Codigo da URL: endereco em base64 + assinatura (ninguem monta link para outro endereco)."""
    e = base64.urlsafe_b64encode(endereco.encode()).decode().rstrip("=")
    s = hmac.new(_segredo(), e.encode(), hashlib.sha256).hexdigest()[:20]
    return f"{e}.{s}"


def abrir(codigo: str) -> str | None:
    try:
        e, s = codigo.rsplit(".", 1)
    except ValueError:
        return None
    certo = hmac.new(_segredo(), e.encode(), hashlib.sha256).hexdigest()[:20]
    if not hmac.compare_digest(s, certo):
        return None
    try:
        return base64.urlsafe_b64decode(e + "=" * (-len(e) % 4)).decode()
    except Exception:
        return None


def e_tecnico(pedido: dict[str, Any]) -> bool:
    texto = " ".join(str(pedido.get(k) or "") for k in ("servico", "tipo_servico", "observacoes", "detalhes"))
    return bool(TECNICOS.search(texto))


def link_para_equipe(pedido: dict[str, Any], base_url: str) -> str:
    """Linha do quadro da atendente, ou "" (sem pedido tecnico, sem endereco ou desligado)."""
    if not ligado() or not base_url or not e_tecnico(pedido or {}):
        return ""
    end = ", ".join(str(pedido.get(k)) for k in ("endereco", "bairro", "cidade") if pedido.get(k))
    if len(str(pedido.get("endereco") or "")) < 6:
        return ""
    return f"Vista do local (rua e satélite, com estimativa de porte): {base_url.rstrip('/')}/vista/{assinar(end)}"


def imagem(tipo: str, endereco: str) -> tuple[bytes, str] | None:
    """Baixa a imagem do Google (rua ou satelite). None se nao ha imagem."""
    if not _chave():
        return None
    if tipo == "rua":
        meta = httpx.get("https://maps.googleapis.com/maps/api/streetview/metadata",
                         params={"location": endereco, "key": _chave()}, timeout=TEMPO_S).json()
        if meta.get("status") != "OK":
            return None
        url, params = "https://maps.googleapis.com/maps/api/streetview", {
            "location": endereco, "size": "640x480", "fov": "80", "pitch": "15", "source": "outdoor", "key": _chave()}
    else:
        url, params = "https://maps.googleapis.com/maps/api/staticmap", {
            "center": endereco, "zoom": "19", "size": "640x480", "maptype": "satellite", "markers": endereco,
            "key": _chave()}
    r = httpx.get(url, params=params, timeout=TEMPO_S)
    if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image"):
        log.warning("vista: Google respondeu %s para %s", r.status_code, tipo)
        return None
    return r.content, r.headers["content-type"]


ESQUEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "tipo_de_imovel": {"type": "string"},
        "andares_aproximados": {"type": "string"},
        "altura_aproximada_m": {"type": "string"},
        "fachada": {"type": "string"},
        "tem_vidro_grande": {"type": "boolean"},
        "tem_revestimento_metalico_acm": {"type": "boolean"},
        "acesso_e_observacoes": {"type": "string"},
        "confianca": {"type": "string", "enum": ["baixa", "media", "alta"]},
    },
    "required": ["tipo_de_imovel", "andares_aproximados", "altura_aproximada_m", "fachada", "tem_vidro_grande",
                 "tem_revestimento_metalico_acm", "acesso_e_observacoes", "confianca"],
}


def estimar(endereco: str, imagens: list[tuple[bytes, str]], cliente: Any = None) -> dict | None:
    """Estimativa de porte pela foto da rua e satelite (modelo barato). Guardada por endereco."""
    with _TRAVA:
        if endereco in _ESTIMATIVAS:
            return _ESTIMATIVAS[endereco]
    if not imagens:
        return None
    if cliente is None:
        import anthropic
        cliente = anthropic.Anthropic()
    conteudo: list[dict] = [{"type": "image", "source": {"type": "base64", "media_type": t,
                                                          "data": base64.b64encode(b).decode()}} for b, t in imagens]
    conteudo.append({"type": "text", "text": (
        "Imagens do Google (foto da rua e/ou satélite) de um local onde uma empresa de limpeza vai orçar serviço "
        "técnico (fachada, vidros, revestimento). Estime para a equipe: tipo de imóvel, andares, altura aproximada "
        "em metros (faixa), tipo de fachada, se há vidro grande ou revestimento metálico (ACM), e observações de "
        "acesso (recuo, marquise, calçada estreita, árvores). Seja honesto na confiança; a foto pode ser antiga ou "
        "mostrar o prédio vizinho. Português, curto.")})
    try:
        r = cliente.messages.create(model=MODELO, max_tokens=600, messages=[{"role": "user", "content": conteudo}],
                                    output_config={"format": {"type": "json_schema", "schema": ESQUEMA}})
        est = json.loads(next(b.text for b in r.content if getattr(b, "type", "") == "text"))
    except Exception:
        log.exception("vista: estimativa falhou")
        return None
    with _TRAVA:
        _ESTIMATIVAS[endereco] = est
    return est
