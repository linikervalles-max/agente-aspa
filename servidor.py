"""Servidor HTTP que o Aspa chama a cada mensagem do cliente.

Rodar localmente:
    AGENTE_TOKEN=um-segredo uvicorn servidor:app --port 8080

O que informar ao Aspa:
    URL:    https://<seu-dominio>/aspa
    Header: Authorization: Bearer um-segredo

Modos (variavel AGENTE_MODO):
    ia   (padrao) responde com o Claude
    eco  teste de integracao sem IA: devolve "Teste N: recebi ..." e transfere
         para humano se o cliente escrever "humano". Nao precisa de chave da Anthropic.
"""

from __future__ import annotations

import hmac
import logging
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from agente import MENSAGEM_FALHA, AgenteAspa

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="Agente Maria Brasileira")
_agente: AgenteAspa | None = None
TOKEN = os.environ.get("AGENTE_TOKEN", "")
LIGADO = os.environ.get("AGENTE_LIGADO", "1") == "1"  # botao de desligar
MODO = os.environ.get("AGENTE_MODO", "ia")


def agente() -> AgenteAspa:
    global _agente
    if _agente is None:
        _agente = AgenteAspa()
    return _agente


def _token_recebido(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        auth = auth[7:]
    return auth.strip() or request.headers.get("x-agente-token", "") or request.query_params.get("token", "")


def _resposta_eco(corpo: dict) -> dict:
    msg = corpo.get("message") or {}
    ctx = corpo.get("context") if isinstance(corpo.get("context"), dict) else {}
    n = int(ctx.get("n", 0)) + 1
    texto = (msg.get("text") or "").strip()
    if texto.lower() == "humano":
        return {"context": {"n": n}, "messages": [{"text": "Teste: transferindo para humano."}], "variable": "humano"}
    return {"context": {"n": n}, "messages": [{"text": f'Teste {n}: recebi "{texto or msg.get("type")}".'}]}


@app.get("/saude")
def saude() -> dict[str, str]:
    return {"status": "ok", "modo": MODO, "ligado": str(LIGADO)}


@app.post("/aspa")
async def aspa(request: Request) -> dict:
    if not TOKEN or not hmac.compare_digest(_token_recebido(request), TOKEN):
        raise HTTPException(status_code=401, detail="token invalido")
    corpo = await request.json()
    logging.info("aspa: mensagem type=%s", (corpo.get("message") or {}).get("type"))
    if MODO == "eco":
        return _resposta_eco(corpo)
    if not LIGADO:
        # Agente desligado: devolve a conversa para a equipe sem responder nada alem do aviso.
        return {"context": corpo.get("context") or {}, "messages": [{"text": MENSAGEM_FALHA}], "variable": "humano"}
    return await run_in_threadpool(agente().processar, corpo)
