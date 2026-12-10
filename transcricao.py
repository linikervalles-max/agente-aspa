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


ULTIMO: dict = {}  # resultado da ultima tentativa, mostrado no /diagnostico (sem conteudo do audio)


def ligada() -> bool:
    return bool(os.environ.get("TRANSCRICAO_CHAVE"))


def situacao() -> dict:
    """Para o /saude: ligada? chave aceita pelo provedor? (consulta a lista de modelos, sem custo)."""
    chave = os.environ.get("TRANSCRICAO_CHAVE", "")
    provedor = os.environ.get("TRANSCRICAO_PROVEDOR", "groq").lower()
    if not chave:
        return {"transcricao": "desligada (sem TRANSCRICAO_CHAVE)"}
    endpoint = PROVEDORES.get(provedor, PROVEDORES["groq"])[0].rsplit("/audio/", 1)[0] + "/models"
    try:
        r = httpx.get(endpoint, timeout=8, headers={"Authorization": f"Bearer {chave.strip()}"})
        estado = "chave OK" if r.status_code == 200 else f"chave RECUSADA (HTTP {r.status_code})"
    except Exception as e:  # noqa: BLE001
        estado = f"sem conexao com o provedor ({type(e).__name__})"
    return {"transcricao": f"ligada ({provedor}), {estado}"}


_ASSINATURAS = [(b"OggS", "ogg", "audio/ogg"), (b"ID3", "mp3", "audio/mpeg"), (b"\xff\xfb", "mp3", "audio/mpeg"),
                (b"RIFF", "wav", "audio/wav"), (b"\x1aE\xdf\xa3", "webm", "audio/webm")]


def _nome_do_arquivo(dados: bytes, content_type: str) -> tuple[str, bytes, str]:
    """Nome e tipo certos para o provedor decodificar (o WhatsApp manda ogg/opus, mas pode vir mp4/aac/mp3)."""
    for inicio, ext, tipo in _ASSINATURAS:
        if dados.startswith(inicio):
            break
    else:
        if dados[4:8] == b"ftyp":
            ext, tipo = "m4a", "audio/mp4"
        elif "mpeg" in content_type:
            ext, tipo = "mp3", "audio/mpeg"
        elif "mp4" in content_type or "aac" in content_type or "m4a" in content_type:
            ext, tipo = "m4a", "audio/mp4"
        else:
            ext, tipo = "ogg", "audio/ogg"
    ULTIMO["formato_detectado"] = ext
    return (f"audio.{ext}", dados, tipo)


def transcrever(url: str, baixar=None, enviar=None) -> str:
    """Texto do audio, ou "" se nao deu."""
    chave = os.environ.get("TRANSCRICAO_CHAVE", "").strip()
    ULTIMO.clear()
    ULTIMO["tinha_link_do_audio"] = bool(url)
    if not chave or not url:
        ULTIMO["resultado"] = "sem chave" if not chave else "Aspa nao mandou link do audio"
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
            ULTIMO["content_type"] = r.headers.get("content-type", "")
        ULTIMO["bytes_baixados"] = len(dados or b"")
        if not dados or len(dados) > MAX_BYTES:
            ULTIMO["resultado"] = "audio vazio ou grande demais"
            return ""
        if enviar:
            texto = (enviar(dados, modelo) or "").strip()
            ULTIMO["resultado"] = "transcrito" if texto else "provedor devolveu vazio"
            return texto
        r = httpx.post(endpoint, timeout=TEMPO_S, headers={"Authorization": f"Bearer {chave}"},
                       files={"file": _nome_do_arquivo(dados, ULTIMO.get("content_type", ""))},
                       data={"model": modelo, "language": "pt", "response_format": "json"})
        r.raise_for_status()
        texto = (r.json().get("text") or "").strip()
        ULTIMO["resultado"] = "transcrito" if texto else "provedor devolveu vazio"
        ULTIMO["palavras_transcritas"] = len(texto.split())  # so a contagem, sem o conteudo
        return texto
    except httpx.HTTPStatusError as e:
        ULTIMO["resultado"] = f"erro HTTP {e.response.status_code} em {e.request.url.host}"
        log.warning("falha ao transcrever audio (%s)", provedor)
        return ""
    except Exception as e:  # noqa: BLE001
        ULTIMO["resultado"] = f"falha: {type(e).__name__}"
        log.warning("falha ao transcrever audio (%s)", provedor)
        return ""
