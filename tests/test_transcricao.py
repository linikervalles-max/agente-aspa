import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import transcricao  # noqa: E402
from test_agente import ClienteFalso, corpo, decisao  # noqa: E402
from agente import AgenteAspa, MENSAGEM_AUDIO  # noqa: E402


def test_audio_transcrito_vira_texto_para_o_modelo():
    cli = ClienteFalso([decisao(["Faço sim! Qual o tamanho do escritório?"])])
    ag = AgenteAspa(cliente=cli, documento="doc", transcrever=lambda url: "quero orçamento de limpeza de escritório")
    out = ag.processar(corpo(None, tipo="audio", attachment="https://exemplo/audio.ogg"))
    enviado = json.dumps(cli.chamadas[0]["messages"], ensure_ascii=False)
    assert "ÁUDIO" in enviado and "limpeza de escritório" in enviado
    assert out["messages"][0]["text"].startswith("Faço sim")
    assert out["context"]["historico"][-2]["texto"].startswith("[áudio] quero")


def test_audio_sem_transcricao_pede_texto():
    cli = ClienteFalso([])
    out = AgenteAspa(cliente=cli, documento="doc", transcrever=lambda url: "").processar(
        corpo(None, tipo="audio", attachment="https://exemplo/audio.ogg"))
    assert out["messages"][0]["text"] == MENSAGEM_AUDIO and not cli.chamadas


def test_transcrever_desligado_sem_chave():
    os.environ.pop("TRANSCRICAO_CHAVE", None)
    assert transcricao.transcrever("https://x") == ""


def test_transcrever_com_chave(monkeypatch):
    monkeypatch.setenv("TRANSCRICAO_CHAVE", "gsk_teste")
    t = transcricao.transcrever("https://x", baixar=lambda u: b"ogg", enviar=lambda d, m: " olá ")
    assert t == "olá"
