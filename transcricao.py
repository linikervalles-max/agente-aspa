"""Transcricao de audio do WhatsApp (API compativel com OpenAI: Groq ou OpenAI).

Desligado sem TRANSCRICAO_CHAVE. Variaveis no Railway:
  TRANSCRICAO_CHAVE     chave da Groq (gsk_...) ou da OpenAI (sk-...)
  TRANSCRICAO_PROVEDOR  groq (padrao) | openai
"""

from __future__ import annotations

import logging
import os

import httpx

log = logging.getLogger("transcricao")
PROVEDORES = {
    "groq": ("https://api.groq.com/openai/v1/audio/transcriptions", "whisper-large-v3-turbo"),
    "openai": ("https://api.openai.com/v1/audio/transcriptions", "gpt-4o-mini-transcribe"),
}
TEMPO_S = float(os.environ.get("TRANSCRICAO_TEMPO_S", "12"))
MAX_BYTES = 20 * 1024 * 1024


def ligada() -> bool:
    return bool(os.environ.get("TRANSCRICAO_CHAVE"))


def transcrever(url: str, baixar=None, enviar=None) -> str:
    """Texto do audio, ou "" se nao deu."""
    chave = os.environ.get("TRANSCRICAO_CHAVE", "")
    if not chave or not url:
        return ""
    provedor = os.environ.get("TRANSCRICAO_PROVEDOR", "groq").lower()
    endpoint, modelo = PROVEDORES.get(provedor, PROVEDORES["groq"])
    modelo = os.environ.get("TRANSCRICAO_MODELO", modelo)
    try:
        if baixar:
            dados = baixar(url)
        else:
            r = httpx.get(url, timeout=TEMPO_S, follow_redirects=True)
            r.raise_for_status()
            dados = r.content
        if not dados or len(dados) > MAX_BYTES:
            return ""
        if enviar:
            return (enviar(dados, modelo) or "").strip()
        r = httpx.post(endpoint, timeout=TEMPO_S, headers={"Authorization": f"Bearer {chave}"},
                       files={"file": ("audio.ogg", dados, "audio/ogg")},
                       data={"model": modelo, "language": "pt", "response_format": "json"})
        r.raise_for_status()
        return (r.json().get("text") or "").strip()
    except Exception:
        log.warning("falha ao transcrever audio (%s)", provedor)
        return ""
