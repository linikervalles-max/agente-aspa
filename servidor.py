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
import json
import logging
import os
import threading
import time
from collections import deque

import base64
import html

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

import registro
from fastapi.concurrency import run_in_threadpool

from agente import MENSAGEM_FALHA, AgenteAspa

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="Agente Maria Brasileira")
_agente: AgenteAspa | None = None
TOKEN = os.environ.get("AGENTE_TOKEN", "")
LIGADO = os.environ.get("AGENTE_LIGADO", "1") == "1"  # botao de desligar
MODO = os.environ.get("AGENTE_MODO", "ia")


# Ultimas chamadas recebidas, sem conteudo nem telefone, para diagnostico (GET /diagnostico).
_ULTIMAS: deque[dict] = deque(maxlen=20)


def _forma(ctx: object) -> str:
    """Formato do context sem o conteudo (so chaves ou tamanho)."""
    if ctx is None:
        return "ausente (null)"
    if isinstance(ctx, dict):
        return f"objeto com chaves {sorted(ctx.keys())}"
    if isinstance(ctx, str):
        return f"texto com {len(ctx)} caracteres, comeca com {ctx[:1]!r}" if ctx else "texto vazio"
    return type(ctx).__name__


def _registrar(request: Request, status: int, detalhe: str, corpo: object = None) -> None:
    auth = request.headers.get("authorization", "")
    item = {
        "quando_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "status": status,
        "detalhe": detalhe,
        "header_authorization": ("Bearer ..." if auth.lower().startswith("bearer ") else ("outro formato" if auth else "ausente")),
        "header_x_agente_token": "presente" if request.headers.get("x-agente-token") else "ausente",
        "content_type": request.headers.get("content-type", ""),
        "chaves_do_corpo": sorted(corpo.keys()) if isinstance(corpo, dict) else type(corpo).__name__,
        "tipo_message": type(corpo.get("message")).__name__ if isinstance(corpo, dict) else "",
        "tipo_context": type(corpo.get("context")).__name__ if isinstance(corpo, dict) else "",
        "context_recebido": _forma(corpo.get("context")) if isinstance(corpo, dict) else "",
    }
    _ULTIMAS.append(item)
    logging.info("aspa: %s", item)


# Mensagens em rajada: o Aspa pode chamar de novo antes de recebermos a resposta da
# anterior, com o context antigo. Uma trava por telefone faz as chamadas andarem em fila,
# e guardamos aqui o context mais novo de cada telefone para nao perder a resposta anterior.
_TRAVAS: dict[str, threading.Lock] = {}
_TRAVA_GERAL = threading.Lock()
_ULTIMO_CTX: dict[str, dict] = {}


def _trava(phone: str) -> threading.Lock:
    with _TRAVA_GERAL:
        return _TRAVAS.setdefault(phone, threading.Lock())


def _processar_em_fila(corpo: dict) -> dict:
    phone = str(corpo.get("phone") or "")
    with _trava(phone):
        recebido = corpo.get("context")
        if isinstance(recebido, str):
            try:
                recebido = json.loads(recebido)
            except ValueError:
                recebido = None
        guardado = _ULTIMO_CTX.get(phone)
        if guardado and (not isinstance(recebido, dict)
                         or (recebido.get("ultima_em") or 0) < (guardado.get("ultima_em") or 0)):
            corpo = {**corpo, "context": guardado}
        saida = agente().processar(corpo)
        if phone and isinstance(saida.get("context"), dict):
            _ULTIMO_CTX[phone] = saida["context"]
        return saida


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
    ctx = corpo.get("context")
    if isinstance(ctx, str):  # o Aspa pode devolver o context como texto JSON
        try:
            ctx = json.loads(ctx)
        except ValueError:
            ctx = {}
    if not isinstance(ctx, dict):
        ctx = {}
    n = int(ctx.get("n", 0)) + 1
    texto = (msg.get("text") or "").strip()
    if ctx.get("transferido"):  # conversa anterior foi transferida: recomeca a contagem
        n = 1
    if texto.lower() == "humano":
        return {"context": {"n": n, "transferido": True}, "messages": [{"text": "Teste: transferindo para humano."}], "variable": "humano"}
    return {"context": {"n": n}, "messages": [{"text": f'Teste {n}: recebi "{texto or msg.get("type")}".'}]}


@app.get("/saude")
def saude() -> dict[str, str]:
    return {"status": "ok", "modo": MODO, "ligado": str(LIGADO), "token_configurado": str(bool(TOKEN))}


@app.get("/diagnostico")
def diagnostico() -> dict:
    return {"modo": MODO, "token_configurado": bool(TOKEN), "ultimas_chamadas": list(_ULTIMAS)}


@app.post("/aspa")
async def aspa(request: Request) -> dict:
    try:
        corpo = await request.json()
    except Exception:
        corpo = None
    if not TOKEN:
        _registrar(request, 401, "AGENTE_TOKEN nao configurado no Railway", corpo)
        raise HTTPException(status_code=401, detail="token nao configurado")
    if not hmac.compare_digest(_token_recebido(request), TOKEN):
        _registrar(request, 401, "token recebido diferente do AGENTE_TOKEN", corpo)
        raise HTTPException(status_code=401, detail="token invalido")
    if not isinstance(corpo, dict):
        _registrar(request, 400, "corpo nao e um JSON de objeto", corpo)
        raise HTTPException(status_code=400, detail="corpo invalido")
    if not isinstance(corpo.get("message"), dict):
        corpo["message"] = {"type": "text", "text": str(corpo.get("message") or "")}
    _registrar(request, 200, f"ok, modo {MODO}", corpo)
    if MODO == "eco":
        return _resposta_eco(corpo)
    if not LIGADO:
        # Agente desligado: devolve a conversa para a equipe sem responder nada alem do aviso.
        return {"context": corpo.get("context") or {}, "messages": [{"text": MENSAGEM_FALHA}], "variable": "humano"}
    saida = await run_in_threadpool(_processar_em_fila, corpo)
    if _ULTIMAS:
        _ULTIMAS[-1]["variable_devolvida"] = saida.get("variable") or "(nenhuma, agente continua)"
    return saida


# ---------------------------------------------------------------- painel de conversas
# Abre no navegador: /conversas. Pede usuario e senha (qualquer usuario + PAINEL_SENHA).
PAINEL_SENHA = os.environ.get("PAINEL_SENHA", "")


def _checar_painel(request: Request) -> None:
    auth = request.headers.get("authorization", "")
    ok = False
    if PAINEL_SENHA and auth.lower().startswith("basic "):
        try:
            _, _, senha = base64.b64decode(auth[6:]).decode().partition(":")
            ok = hmac.compare_digest(senha, PAINEL_SENHA)
        except Exception:
            ok = False
    if not ok:
        raise HTTPException(status_code=401, detail="senha", headers={"WWW-Authenticate": 'Basic realm="conversas"'})


def _pagina(titulo: str, corpo: str) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><html lang="pt-br"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(titulo)}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#222}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:6px;text-align:left;vertical-align:top;font-size:14px}}
.c{{background:#f1f1f1;border-radius:8px;padding:8px 10px;margin:6px 0;max-width:75%}}
.a{{background:#e5f4e4;border-radius:8px;padding:8px 10px;margin:6px 0 6px auto;max-width:75%}}
small{{color:#777}} a{{color:#1a6b35}}</style><h2>{html.escape(titulo)}</h2>{corpo}</html>""")


@app.get("/conversas", response_class=HTMLResponse)
def conversas(request: Request, tel: str = "") -> HTMLResponse:
    _checar_painel(request)
    if not registro.ligado():
        return _pagina("Conversas", "<p>Banco não configurado (falta DATABASE_URL).</p>")
    linhas = []
    for c in registro.listar(100, tel):
        linhas.append(
            f"<tr><td><a href='/conversas/{html.escape(c['id'])}'>{c['atualizado']:%d/%m %H:%M}</a></td>"
            f"<td>{html.escape(c['phone'])}</td><td>{c['mensagens']}</td>"
            f"<td>{html.escape(c['destino'] or 'em andamento')}</td><td>{html.escape(c['resumo'])}</td></tr>")
    busca = ("<form><input name='tel' placeholder='filtrar por telefone' value='" + html.escape(tel)
             + "'> <button>Filtrar</button></form><br>")
    tabela = ("<table><tr><th>Última msg (UTC)</th><th>Telefone</th><th>Msgs</th><th>Destino</th><th>Resumo</th></tr>"
              + "".join(linhas) + "</table>")
    return _pagina("Conversas do agente", busca + tabela)


@app.get("/conversas/{conversa_id}", response_class=HTMLResponse)
def conversa(request: Request, conversa_id: str) -> HTMLResponse:
    _checar_painel(request)
    msgs = registro.mensagens_da_conversa(conversa_id)
    corpo = "".join(
        f"<div class='{'a' if m['de'] == 'agente' else 'c'}'>{html.escape(m['texto'])}<br>"
        f"<small>{m['quando']:%d/%m %H:%M} UTC</small></div>" for m in msgs) or "<p>Sem mensagens.</p>"
    return _pagina("Conversa", "<p><a href='/conversas'>← voltar</a></p>" + corpo)
