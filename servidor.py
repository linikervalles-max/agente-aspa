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

import asyncio
import hmac
import json
import logging
import os
import threading
import time
from pathlib import Path
from collections import deque

import base64
from typing import Any
import html

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

import asaas
import conexao_db
import base_planilhas
import fichas
import reativacao_painel
import pos_servico_painel
import clicksign
import contratos
import registro
import transcricao
import vista
import google_diag
import radar
import instagram
from fastapi.concurrency import run_in_threadpool

from area import achar_cep, verificar_cep
from agente import MAX_HISTORICO, MENSAGEM_FALHA, ROTULOS_DESTINO, AgenteAspa

logging.basicConfig(level=logging.INFO)
# a URL de cada pedido aparecia no log com a chave do Google Maps (?key=...): so avisos/erros do httpx
for _nome in ("httpx", "httpx2", "httpcore"):
    logging.getLogger(_nome).setLevel(logging.WARNING)
app = FastAPI(title="Agente Maria Brasileira")


@app.on_event("startup")
def _iniciar_instagram() -> None:
    instagram.iniciar_coleta_automatica()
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


_CHAVES_TELEFONE = ("phone", "telefone", "number", "numero", "whatsapp", "wa_id", "mobile", "mobilePhone",
                    "celular", "cellphone", "phoneNumber", "phone_number", "id")


def _telefone_do_corpo(corpo: dict) -> tuple[str, str]:
    """O Aspa manda o telefone em "phone" ou dentro de "contact" (dict ou texto).
    Devolve (telefone so com digitos, de onde veio)."""
    def digitos(v: object) -> str:
        d = "".join(c for c in str(v or "") if c.isdigit())
        return d if 10 <= len(d) <= 15 else ""

    if digitos(corpo.get("phone")):
        return digitos(corpo.get("phone")), "phone"
    contato = corpo.get("contact")
    if isinstance(contato, str) and contato.strip().startswith("{"):
        try:
            contato = json.loads(contato)
        except ValueError:
            pass
    if digitos(contato) and not isinstance(contato, (dict, list)):
        return digitos(contato), "contact"
    if isinstance(contato, dict):
        for chave in _CHAVES_TELEFONE:
            if digitos(contato.get(chave)):
                return digitos(contato.get(chave)), f"contact.{chave}"
        for chave, valor in contato.items():  # ultimo recurso: um valor com cara de telefone
            if isinstance(valor, (str, int)) and digitos(valor):
                return digitos(valor), f"contact.{chave}"
    return "", "nao encontrado"


def _registrar(request: Request, status: int, detalhe: str, corpo: object = None) -> None:
    auth = request.headers.get("authorization", "")
    item = {
        "quando": _agora_brt(),
        "status": status,
        "detalhe": detalhe,
        "header_authorization": ("Bearer ..." if auth.lower().startswith("bearer ") else ("outro formato" if auth else "ausente")),
        "header_x_agente_token": "presente" if request.headers.get("x-agente-token") else "ausente",
        "content_type": request.headers.get("content-type", ""),
        "chaves_do_corpo": sorted(corpo.keys()) if isinstance(corpo, dict) else type(corpo).__name__,
        "tipo_message": type(corpo.get("message")).__name__ if isinstance(corpo, dict) else "",
        "type_da_message": str((corpo.get("message") or {}).get("type")) if isinstance(corpo, dict) and isinstance(corpo.get("message"), dict) else "",
        "formato_message": _formato(corpo.get("message")) if isinstance(corpo, dict) else "",  # so tipos/tamanhos, sem conteudo
        "tipo_context": type(corpo.get("context")).__name__ if isinstance(corpo, dict) else "",
        "context_recebido": _forma(corpo.get("context")) if isinstance(corpo, dict) else "",
        "chaves_do_contact": (sorted(corpo["contact"].keys()) if isinstance(corpo, dict) and isinstance(corpo.get("contact"), dict)
                              else type(corpo.get("contact")).__name__ if isinstance(corpo, dict) else ""),
        "telefone_veio_de": (corpo.get("_telefone_veio_de") or _telefone_do_corpo(corpo)[1]) if isinstance(corpo, dict) else "",
        "mensagem_tem_cep": bool(achar_cep(str(((corpo.get("message") or {}) if isinstance(corpo, dict) and isinstance(corpo.get("message"), dict) else {}).get("text") or ""))),
    }
    _ULTIMAS.append(item)
    logging.info("aspa: %s", item)


# Mensagens em rajada: o cliente manda duas perguntas seguidas e o Aspa chama de novo
# antes de recebermos a resposta da primeira. Antes as chamadas andavam em fila, e a
# segunda esperava a primeira inteira (o dobro do tempo), o que pode estourar o limite
# de espera do Aspa e a resposta se perde. Agora cada chamada e respondida na hora, em
# paralelo: a mais nova sabe quais mensagens anteriores ainda estao sendo respondidas e
# responde so ao que e novo. No fim, as conversas sao juntadas no context mais recente.
_TRAVA_GERAL = threading.Lock()
_ULTIMO_CTX: dict[str, dict] = {}
_VERSAO: dict[str, int] = {}
_EM_VOO: dict[str, dict[int, str]] = {}
_SEQ = [0]


def _ler_ctx(bruto: object) -> dict | None:
    if isinstance(bruto, str):
        try:
            bruto = json.loads(bruto)
        except ValueError:
            return None
    return bruto if isinstance(bruto, dict) else None


def _juntar(atual: dict, meu: dict, novas: list[dict]) -> dict:
    """Acrescenta ao context mais recente (de outra chamada) o que esta chamada produziu."""
    final = dict(atual)
    final["historico"] = (list(atual.get("historico") or []) + novas)[-MAX_HISTORICO:]
    pedido = dict(atual.get("pedido") or {})
    pedido.update({k: v for k, v in (meu.get("pedido") or {}).items() if v not in (None, "", [], {})})
    final["pedido"] = pedido
    if meu.get("cliente_nome"):
        final["cliente_nome"] = meu["cliente_nome"]
    if meu.get("_area_nova") and meu.get("area"):  # so a chamada que consultou o CEP troca a area
        final["area"] = meu["area"]
    if meu.get("transferido") and not atual.get("transferido"):
        final["transferido"] = meu["transferido"]
        final["resumo_para_equipe"] = meu.get("resumo_para_equipe", "")
        if meu.get("quadro_para_equipe"):
            final["quadro_para_equipe"] = meu["quadro_para_equipe"]
    def _peso(c: dict | None) -> tuple:
        c = c or {}
        return (len(c.get("documentos") or []), c.get("em") or 0)
    if meu.get("cobranca") and _peso(meu["cobranca"]) > _peso(atual.get("cobranca")):
        final["cobranca"] = meu["cobranca"]  # lista de cobrancas conferida mais nova
    final["ultima_em"] = max(atual.get("ultima_em") or 0, meu.get("ultima_em") or 0)
    return final


def _repetida(texto: str, ja_ditas: list[str]) -> bool:
    """Mensagem quase igual a uma que o agente acabou de mandar (ex.: confirmar o endereco duas vezes)."""
    from difflib import SequenceMatcher
    from area import normalizar
    t = normalizar(texto)
    if not t:
        return False
    return any(SequenceMatcher(None, t, normalizar(d)).ratio() >= 0.75 for d in ja_ditas if d)


def _processar_em_fila(corpo: dict, diag: dict | None = None) -> dict:
    phone = str(corpo.get("phone") or "")
    texto = str((corpo.get("message") or {}).get("text") or "")
    with _TRAVA_GERAL:
        _SEQ[0] += 1
        meu_id = _SEQ[0]
        recebido = _ler_ctx(corpo.get("context"))
        guardado = _ULTIMO_CTX.get(phone)
        if guardado and (not recebido or (recebido.get("ultima_em") or 0) < (guardado.get("ultima_em") or 0)):
            recebido = guardado
        paralelas = list(_EM_VOO.get(phone, {}).values())
        _EM_VOO.setdefault(phone, {})[meu_id] = texto
        versao_inicio = _VERSAO.get(phone, 0)
    if diag is not None:
        diag["outras_em_andamento"] = len(paralelas)
    try:
        saida = agente().processar({**corpo, "context": recebido, "_em_paralelo": paralelas})
    finally:
        with _TRAVA_GERAL:
            _EM_VOO.get(phone, {}).pop(meu_id, None)
    meu = saida.get("context")
    if not isinstance(meu, dict):
        return saida
    novas = meu.pop("_novas", [])
    diag_asaas = meu.pop("_diag_asaas", None)
    if diag is not None and diag_asaas:
        diag["consulta_asaas"] = diag_asaas
    diag_conexao = meu.pop("_diag_conexao", None)
    if diag is not None and diag_conexao:
        diag["consulta_conexao"] = diag_conexao  # so contagens e o resultado da vaga
    if diag is not None and meu.get("_area_nova"):
        area = meu.get("area") or {}
        diag["consulta_cep"] = {"resultado": area.get("resultado"), "cidade": area.get("cidade"),
                                "achou_bairro": bool(area.get("bairro")), "achou_rua": bool(area.get("rua"))}
    with _TRAVA_GERAL:
        atual = _ULTIMO_CTX.get(phone)
        if atual is not None and _VERSAO.get(phone, 0) != versao_inicio:
            # Outra chamada (rajada) respondeu enquanto esta pensava: nao repete o que ela ja disse.
            ja_ditas = [h.get("texto", "") for h in (atual.get("historico") or [])[-6:] if h.get("de") == "agente"]
            msgs = saida.get("messages") or []
            manter = [m for m in msgs if not _repetida(m.get("text") or "", ja_ditas)]
            if len(manter) < len(msgs):
                tiradas = {m.get("text") for m in msgs if m not in manter}
                novas = [n for n in novas if not (n.get("de") == "agente" and n.get("texto") in tiradas)]
                saida["messages"] = manter
                if diag is not None:
                    diag["mensagens_repetidas_tiradas"] = len(msgs) - len(manter)
            meu = _juntar(atual, meu, novas)
            if diag is not None:
                diag["juntou_com_outra"] = True
        meu.pop("_area_nova", None)
        if phone:
            _ULTIMO_CTX[phone] = meu
            _VERSAO[phone] = _VERSAO.get(phone, 0) + 1
    saida["context"] = meu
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
    url = os.environ.get("DATABASE_URL", "")
    banco = ("ausente" if "DATABASE_URL" not in os.environ else "existe mas está VAZIA" if not url.strip() else "referência não resolvida (${{...}} literal)" if "${{" in url
             else "configurado")
    return {"status": "ok", "modo": MODO, "ligado": str(LIGADO), "token_configurado": str(bool(TOKEN)),
            "banco": banco, "painel": "/status", "variaveis_com_DATABASE": ", ".join(sorted(k for k in os.environ if "DATABASE" in k.upper()))}


@app.get("/teste-cep/{cep}")
def teste_cep(cep: str) -> dict:
    """Confere um CEP do jeito que o agente confere (abre no navegador)."""
    limpo = "".join(c for c in cep if c.isdigit())
    if len(limpo) != 8:
        raise HTTPException(status_code=400, detail="CEP precisa ter 8 dígitos")
    inicio = time.monotonic()
    r = verificar_cep(limpo)
    r.pop("ponto", None)
    return {**r, "segundos": round(time.monotonic() - inicio, 1)}


# ---------------------------------------------------------------- historico na conclusao
# O Aspa manda o historico completo quando o atendimento e concluido. Guardamos o payload cru
# no Postgres (tabela historicos) e, sem dados pessoais, o formato dele no /diagnostico.
_HISTORICOS: deque[dict] = deque(maxlen=5)
_ULTIMO_HISTORICO: dict = {}


def _formato(valor: object, nivel: int = 0) -> object:
    """Estrutura do JSON sem o conteudo: chaves, tipos e tamanhos."""
    if nivel > 6:
        return "..."
    if isinstance(valor, dict):
        return {k: _formato(v, nivel + 1) for k, v in list(valor.items())[:40]}
    if isinstance(valor, list):
        return [f"lista com {len(valor)} itens", _formato(valor[0], nivel + 1)] if valor else "lista vazia"
    if isinstance(valor, str):
        return f"texto({len(valor)})"
    return type(valor).__name__


@app.post("/aspa/historico")
async def aspa_historico(request: Request) -> dict:
    try:
        corpo = await request.json()
    except Exception:
        corpo = None
    if not TOKEN or not hmac.compare_digest(_token_recebido(request), TOKEN):
        _HISTORICOS.append({"quando": _agora_brt(), "status": 401})
        raise HTTPException(status_code=401, detail="token invalido")
    phone = _telefone_do_corpo(corpo)[0] if isinstance(corpo, dict) else ""
    gravado = registro.gravar_historico(phone, corpo)
    if gravado and phone:
        fichas.atualizar_telefone(phone)  # 2o plano: refaz a ficha deste numero com a conversa nova
    _ULTIMO_HISTORICO.clear()
    _ULTIMO_HISTORICO.update({"recebido": _agora_brt(), "payload": corpo})
    _HISTORICOS.append({"quando": _ULTIMO_HISTORICO["recebido"], "status": 200,
                        "gravado_no_banco": gravado, "formato": _formato(corpo)})
    return {"ok": True}


def _historicos_no_banco() -> dict:
    r = registro.resumo_historicos()
    if "ultimo" in r:
        r["formato_do_ultimo"] = _formato(r.pop("ultimo"))
    if r.get("ultimo_recebido"):
        r["ultimo_recebido"] = _brt(r["ultimo_recebido"])
    return r


@app.get("/historico-exemplo")
def historico_exemplo(request: Request) -> dict:
    """Ultimo historico recebido, completo (com senha do painel)."""
    _checar_painel(request)
    if _ULTIMO_HISTORICO:
        return _ULTIMO_HISTORICO
    r = registro.resumo_historicos()
    return {"recebido": r.get("ultimo_recebido"), "payload": r.get("ultimo")} if r.get("ultimo") else {
        "aviso": "nenhum historico recebido ainda"}


def _url_publica(request: Request) -> str:
    if os.environ.get("AGENTE_URL_PUBLICA"):
        return os.environ["AGENTE_URL_PUBLICA"].rstrip("/")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return f"https://{host}" if host else ""


_ARTES = {"arte-avaliacao-contagem.png", "arte-avaliacao-bh-centro-sul.png"}


@app.get("/arte/{nome}")
def arte(nome: str):
    """Imagens publicas que o agente envia (QR Code de avaliacao)."""
    from fastapi.responses import FileResponse
    if nome not in _ARTES:
        raise HTTPException(status_code=404, detail="nao encontrado")
    return FileResponse(Path(__file__).with_name("static") / nome, media_type="image/png")


@app.get("/diagnostico")
def diagnostico() -> dict:
    return {"modo": MODO, "token_configurado": bool(TOKEN), "asaas": asaas.diagnostico(),
            **transcricao.situacao(), "ultimo_audio": dict(transcricao.ULTIMO) or "nenhum áudio desde o último deploy",
            "historicos_recebidos": list(_HISTORICOS), "historicos_no_banco": _historicos_no_banco(), "ultimas_chamadas": list(_ULTIMAS),
            "google": _google_diag_json()}


def _google_diag_json() -> dict:
    try:
        g = google_diag.testar()
    except Exception as e:  # noqa: BLE001
        return {"falha": type(e).__name__}
    if not g:
        return {"chave": "ausente (GOOGLE_MAPS_KEY)"}
    return {"teste_em": _hora_brt(g["quando"]), **g["apis"]}


@app.get("/teste-asaas")
def teste_asaas(request: Request, cpf: str = "") -> dict:
    """Confere a chave do Asaas e, com ?cpf=, o cadastro (pede a senha do painel)."""
    _checar_painel(request)
    return asaas.diagnostico(cpf)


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
    corpo["phone"], corpo["_telefone_veio_de"] = _telefone_do_corpo(corpo)
    corpo["_url_base"] = _url_publica(request)
    if request.query_params.get("publico") == "prestadora":  # fluxo das profissionais no Aspa
        corpo["_publico"] = "prestadora"
    _registrar(request, 200, f"ok, modo {MODO}", corpo)
    if reativacao_painel.e_optout(corpo["message"].get("text")):
        # botao "Nao quero receber" do lembrete de reativacao: tira da lista e responde sem chamar a IA
        reativacao_painel.registrar_optout(corpo["phone"])
        return {"context": corpo.get("context") or {}, "messages": [{"text": reativacao_painel.RESPOSTA_OPTOUT}]}
    if pos_servico_painel.e_avaliar(corpo["message"].get("text")):
        # botao "Avaliar" do convite pos-servico: manda o link e o QR Code da unidade, sem chamar a IA
        return _resposta_avaliar(corpo)
    if MODO == "eco":
        return _resposta_eco(corpo)
    if not LIGADO:
        # Agente desligado: devolve a conversa para a equipe sem responder nada alem do aviso.
        return {"context": corpo.get("context") or {}, "messages": [{"text": MENSAGEM_FALHA}], "variable": "humano"}
    diag = _ULTIMAS[-1] if _ULTIMAS else {}
    inicio = time.monotonic()
    saida = await run_in_threadpool(_processar_em_fila, corpo, diag)
    diag["segundos_para_responder"] = round(time.monotonic() - inicio, 1)
    diag["mensagens_devolvidas"] = len(saida.get("messages") or [])
    diag["variable_devolvida"] = saida.get("variable") or "(nenhuma, agente continua)"
    try:
        diag["aspa_desistiu_antes_da_resposta"] = await request.is_disconnected()
    except Exception:
        pass
    logging.info("resposta: %s", {k: diag.get(k) for k in ("quando", "segundos_para_responder",
                 "outras_em_andamento", "juntou_com_outra", "aspa_desistiu_antes_da_resposta")})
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


_VISTA_IMG: dict[tuple[str, str], tuple[bytes, str] | None] = {}


def _vista_imagem(endereco: str, tipo: str) -> tuple[bytes, str] | None:
    k = (endereco, tipo)
    if k not in _VISTA_IMG:
        try:
            _VISTA_IMG[k] = vista.imagem(tipo, endereco)
        except Exception:
            log.exception("vista: falha ao buscar imagem")
            return None
        if len(_VISTA_IMG) > 200:
            _VISTA_IMG.pop(next(iter(_VISTA_IMG)))
    return _VISTA_IMG[k]


@app.get("/assinar/{codigo}", response_class=HTMLResponse)
def assinar_pagina(codigo: str) -> HTMLResponse:
    """Assinatura do pacote pelo link que o agente manda no WhatsApp (widget oficial da Clicksign).
    O codigo e assinado (envelope:signatario); ninguem monta link para outro envelope."""
    import clicksign
    alvo = vista.abrir(codigo)
    if not alvo or ":" not in alvo:
        raise HTTPException(status_code=404)
    signatario = alvo.split(":", 1)[1]
    host = clicksign.base().rsplit("/api/", 1)[0]
    corpo = f"""<p>Confira os documentos e assine logo abaixo. A Clicksign vai pedir um código enviado ao seu e-mail.</p>
<div id="container" style="height:640px"></div>
<p id="ok" style="display:none;font-weight:bold">Assinatura concluída. Obrigado! Pode fechar esta página.</p>
<script src="https://cdn-public-library.clicksign.com/embedded/embedded.min-2.1.0.js"></script>
<script>
var w = new Clicksign({json.dumps(signatario)});
w.endpoint = {json.dumps(host)};
w.origin = window.origin;
w.mount('container');
w.on('resized', function(e) {{ document.getElementById('container').style.height = e.data.height + 'px'; }});
w.on('signed', function() {{ document.getElementById('ok').style.display = 'block'; }});
</script>"""
    return _pagina("Assinatura de documentos", corpo)


@app.get("/vista/img/{codigo}/{tipo}")
def vista_img(codigo: str, tipo: str):
    """Imagem da rua ou do satelite. A chave do Google fica no servidor."""
    from fastapi.responses import Response
    endereco = vista.abrir(codigo)
    if not endereco or tipo not in ("rua", "satelite"):
        raise HTTPException(status_code=404)
    img = _vista_imagem(endereco, tipo)
    if not img:
        raise HTTPException(status_code=404, detail="sem imagem")
    return Response(content=img[0], media_type=img[1], headers={"Cache-Control": "private, max-age=86400"})


@app.get("/vista/{codigo}", response_class=HTMLResponse)
def vista_pagina(codigo: str) -> HTMLResponse:
    """Pagina da atendente: foto da rua, satelite e estimativa de porte (link assinado no quadro-resumo)."""
    endereco = vista.abrir(codigo)
    if not endereco:
        raise HTTPException(status_code=404)
    if not vista.ligado():
        return _pagina("Vista do local", "<p>Desligado (falta GOOGLE_MAPS_KEY ou AGENTE_VISTA=0).</p>")
    imagens = [i for i in (_vista_imagem(endereco, "rua"), _vista_imagem(endereco, "satelite")) if i]
    est = vista.estimar(endereco, imagens) if imagens else None
    rot = {"tipo_de_imovel": "Tipo de imóvel", "andares_aproximados": "Andares (aprox.)",
           "altura_aproximada_m": "Altura aproximada (m)", "fachada": "Fachada", "tem_vidro_grande": "Vidro grande",
           "tem_revestimento_metalico_acm": "Revestimento metálico (ACM)", "acesso_e_observacoes": "Acesso e observações",
           "confianca": "Confiança da estimativa"}
    tab = ""
    if est:
        tab = "<table>" + "".join(
            f"<tr><td>{rot.get(k, k)}</td><td>{html.escape('sim' if v is True else 'não' if v is False else str(v))}</td></tr>"
            for k, v in est.items()) + "</table><p><small>Estimativa automática pela imagem; a foto do Google pode ser antiga " \
            "ou mostrar o vizinho. Confirme com o cliente ou na visita.</small></p>"
    fotos = "".join(
        f"<h3>{t}</h3><img src='/vista/img/{codigo}/{k}' style='max-width:100%;border-radius:8px' alt='{t}'>"
        for k, t in (("rua", "Rua (Street View)"), ("satelite", "Satélite")) if _VISTA_IMG.get((endereco, k)))
    if not imagens:
        fotos = ("<p>O Google não trouxe imagem deste endereço. Se o erro persistir em todos, ative a Street View Static API "
                 "e a Maps Static API no Google Cloud.</p>")
    return _pagina("Vista do local", f"<p><b>{html.escape(endereco)}</b></p>{tab}{fotos}")


@app.get("/radar", response_class=HTMLResponse)
def radar_pagina(request: Request, atualizar: str = "") -> HTMLResponse:
    """Eventos do dia e de amanha que podem atrapalhar atendimentos (chuva, greve, agua, luz)."""
    _checar_painel(request)
    if not radar.ligado():
        return _pagina("Radar do dia", "<p>Desligado (AGENTE_RADAR=0).</p>")
    st = radar.atualizar() if atualizar else radar.estado(esperar=True)
    linhas = "".join(
        f"<tr><td>{html.escape(radar.ROTULO[e['tipo']])}</td><td>{html.escape(', '.join(e['cidades']))}"
        + (f"<br><small>{html.escape(', '.join(e['bairros']))}</small>" if e["bairros"] else "")
        + f"</td><td>{e['de'][8:10]}/{e['de'][5:7]}" + (f" a {e['ate'][8:10]}/{e['ate'][5:7]}" if e["ate"] != e["de"] else "")
        + f"</td><td>{html.escape(e['titulo'])}<br><small><a href='{html.escape(e['link'])}' rel=noreferrer target=_blank>"
        f"{html.escape(e['fonte'])}</a></small></td></tr>" for e in st["eventos"])
    erros = ", ".join(f"{k} ({v})" for k, v in (st.get("erros") or {}).items())
    corpo = (f"<p><small>Lido às {_hora_brt(st['em'])} (Brasília) · <a href='/radar?atualizar=1'>ler agora</a>"
             + (f" · fontes fora agora: {html.escape(erros)}" if erros else "") + "</small></p>"
             + (f"<table><tr><th>Evento</th><th>Onde</th><th>Quando</th><th>Notícia / aviso</th></tr>{linhas}</table>"
                if linhas else "<p>Nenhum evento encontrado para hoje e os próximos 2 dias.</p>")
             + "<p><small>Fontes públicas e gratuitas: INMET, Open-Meteo e Google Notícias (Copasa, Cemig, transporte). "
             "Água e luz só aparecem no atendimento quando a notícia cita o bairro do cliente. A Mari só avisa; quem decide "
             "remarcar é a equipe.</small></p>")
    return _pagina("Radar do dia", corpo)


@app.get("/volume", response_class=HTMLResponse)
def volume_painel(request: Request) -> HTMLResponse:
    """Volumetria de conversas e mensagens (hoje, 7 e 30 dias) e quanto o agente resolveu sozinho."""
    _checar_painel(request)
    if not registro.ligado():
        return _pagina("Volume de conversas", "<p>Banco não configurado (falta DATABASE_URL).</p>")
    try:
        v = registro.volume()
    except Exception as e:  # noqa: BLE001
        return _pagina("Volume de conversas", f"<p>Não consegui ler o banco ({html.escape(type(e).__name__)}).</p>")
    zero = _brt(v.get("desde"))
    topo = (f"<p><small>Contando desde {html.escape(zero)} (horário de Brasília). Testes de antes disso não entram.</small></p>"
            "<form method=post action='/volume/zerar' onsubmit=\"return confirm('Zerar o contador agora? Nada é apagado.')\">"
            "<button>Zerar contador agora</button></form>")
    return _pagina("Volume de conversas", topo + _html_volume(v))


@app.post("/volume/zerar")
def volume_zerar(request: Request):
    from fastapi.responses import RedirectResponse
    _checar_painel(request)
    registro.zerar_volume()
    return RedirectResponse("/volume", status_code=303)


def _pct(a: int, b: int) -> str:
    return f" ({round(100 * a / b)}%)" if b else ""


def _html_volume(v: dict) -> str:
    rotulos = [("conversas", "Conversas"), ("clientes", "Clientes diferentes"), ("mensagens_clientes", "Mensagens de clientes"),
               ("mensagens_agente", "Mensagens do agente"), ("resolvidas_pelo_agente", "Resolvidas pelo agente"),
               ("passadas_para_equipe", "Passadas para a equipe"), ("em_andamento", "Em andamento")]
    periodos = [p for p in ("hoje", "7 dias", "30 dias") if p in v]
    linhas = ""
    for k, rot in rotulos:
        cels = ""
        for p in periodos:
            n = v[p].get(k, 0)
            extra = _pct(n, v[p].get("conversas", 0)) if k in ("resolvidas_pelo_agente", "passadas_para_equipe") else ""
            cels += f"<td>{n}{extra}</td>"
        linhas += f"<tr><td>{rot}</td>{cels}</tr>"
    tabela = ("<table><tr><th></th>" + "".join(f"<th>{p.capitalize()}</th>" for p in periodos) + "</tr>" + linhas + "</table>")
    dest = v.get("destinos_30_dias") or {}
    tab_dest = ("<h3>Para onde foram (30 dias)</h3><table>" + "".join(
        f"<tr><td>{html.escape(ROTULOS_DESTINO.get(str(d), str(d)))}</td><td>{n}</td></tr>" for d, n in dest.items()) + "</table>") if dest else ""
    dias = v.get("por_dia") or []
    maior = max((n for _, n in dias), default=0) or 1
    barras = ("<h3>Conversas por dia (30 dias)</h3><table>" + "".join(
        f"<tr><td style='width:90px'>{d[8:10]}/{d[5:7]}</td><td><div style='background:#1a6b35;height:12px;"
        f"width:{max(2, int(300 * n / maior))}px;display:inline-block'></div> {n}</td></tr>" for d, n in dias) + "</table>") if dias else ""
    nota = ("<p><small>Resolvida pelo agente = sem transferência e parada há mais de 12 h, ou orçamento em que o cliente fechou com o agente (só passou para finalizar). Conversa = cada atendimento "
            "(um novo começa após transferência ou 12 h parada). Horário de Brasília.</small></p>")
    return tabela + nota + tab_dest + barras


def _fichas_andamento() -> str:
    """Bloco de contagem e andamento da página /fichas (atualizado sozinho a cada 10 s)."""
    c = fichas.contagem()
    p = fichas.PROGRESSO
    html_ = (f"<p>{c.get('fichas', 0)} fichas · última atualização "
             f"{html.escape(_brt(c.get('ultima_atualizacao')) or '-')} (horário de Brasília)</p>")
    if p.get("total") is not None:
        html_ += (f"<p><b>{'Processando' if p.get('rodando') else 'Última rodada'}</b> (início {html.escape(str(p.get('inicio', '')))}): "
                  f"{p.get('feitas', 0)} de {p.get('total', 0)} telefones · {p.get('fichas', 0)} fichas · "
                  f"{p.get('puladas', 0)} sem dado de cliente · {p.get('erros', 0)} erros.</p>")
    return html_ + f"<p><small>Atualiza sozinho a cada 10 s · conferido às {html.escape(_agora_brt())}</small></p>"


@app.get("/fichas/andamento", response_class=HTMLResponse)
def fichas_andamento(request: Request) -> HTMLResponse:
    _checar_painel(request)
    if not fichas.ligado():
        return HTMLResponse("<p>Desligado.</p>")
    return HTMLResponse(_fichas_andamento())


@app.get("/fichas", response_class=HTMLResponse)
def fichas_painel(request: Request, tel: str = "", ok: str = "") -> HTMLResponse:
    """Fichas dos clientes tiradas das conversas antigas: importar o backup, gerar do banco, ver e apagar (LGPD)."""
    _checar_painel(request)
    if not fichas.ligado():
        return _pagina("Fichas dos clientes", "<p>Desligado (falta DATABASE_URL ou AGENTE_FICHAS=0).</p>")
    andamento = _fichas_andamento()
    aviso = f"<p style='background:#e5f4e4;padding:8px'>{html.escape(ok)}</p>" if ok else ""
    ver = ""
    if tel:
        f = fichas.ficha_do_telefone(tel)
        ver = ("<pre style='white-space:pre-wrap;background:#f6f6f6;padding:8px'>"
               + html.escape(json.dumps(f, ensure_ascii=False, indent=1) if f else "Nenhuma ficha para este número.") + "</pre>"
               + (f"<form method=post action='/fichas/apagar'><input type=hidden name=tel value='{html.escape(tel)}'>"
                  "<button>Apagar a ficha deste número (pedido do cliente)</button></form>" if f else ""))
    corpo = f"""{aviso}<div id=andamento>{andamento}</div>
<script>setInterval(async()=>{{try{{const r=await fetch('/fichas/andamento',{{cache:'no-store'}});
if(r.ok)document.getElementById('andamento').innerHTML=await r.text();}}catch(e){{}}}},10000);</script>
<h3>1. Importar o backup do Aspa (uma vez)</h3>
<p><small>Escolha o .zip de texto do backup. Só o WhatsApp de clientes é lido; as conversas não ficam guardadas, só a ficha.</small></p>
<input type=file id=zip accept='.zip'> <button onclick="enviar()">Importar</button> <span id=st></span>
<script>async function enviar(){{const f=document.getElementById('zip').files[0];if(!f)return;
document.getElementById('st').textContent='enviando...';
const r=await fetch('/fichas/importar',{{method:'POST',body:f,headers:{{'Content-Type':'application/zip'}}}});
document.getElementById('st').textContent=r.ok?'recebido, processando (o andamento acima atualiza a cada 10 s)':'falhou ('+r.status+')';}}</script>
<h3>Planilhas do Conexão (Clientes, Profissionais, CSAT)</h3>
<p><small>{html.escape(json.dumps(base_planilhas.contagem(), ensure_ascii=False))} · Envie as 3 (uma de cada vez); o tipo é reconhecido pelo cabeçalho.
CPF, CNPJ, RG, e-mail, telefones das profissionais e nascimento são descartados na leitura.</small></p>
<input type=file id=xl accept='.xlsx'> <button onclick="planilha()">Enviar planilha</button> <span id=st2></span>
<script>async function planilha(){{const f=document.getElementById('xl').files[0];if(!f)return;
document.getElementById('st2').textContent='enviando...';
const r=await fetch('/fichas/planilha',{{method:'POST',body:f}});const j=await r.json().catch(()=>({{}}));
document.getElementById('st2').textContent=r.ok?('ok: '+j.tipo+', '+j.registros+' registros'):('falhou: '+(j.detail||r.status));}}</script>
<h3>2. Gerar a partir dos históricos do banco</h3>
<form method=post action='/fichas/gerar'><button>Gerar fichas dos históricos já recebidos</button></form>
<h3>3. Consultar ou apagar</h3>
<form><input name=tel placeholder='telefone com DDD' value='{html.escape(tel)}'> <button>Ver ficha</button></form>{ver}"""
    return _pagina("Fichas dos clientes", corpo)


@app.post("/fichas/importar")
async def fichas_importar(request: Request) -> dict:
    _checar_painel(request)
    conteudo = await request.body()
    if not fichas.ligado():
        raise HTTPException(status_code=400, detail="fichas desligadas")
    if fichas.PROGRESSO.get("rodando"):
        raise HTTPException(status_code=409, detail="já tem uma importação rodando")
    try:
        n = await run_in_threadpool(fichas.importar_backup, conteudo)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"zip inválido ({type(e).__name__})") from e
    return {"ok": True, "telefones": n}


@app.post("/fichas/planilha")
async def fichas_planilha(request: Request) -> dict:
    _checar_painel(request)
    if not fichas.ligado():
        raise HTTPException(status_code=400, detail="banco desligado")
    conteudo = await request.body()
    try:
        r = await run_in_threadpool(base_planilhas.importar, conteudo)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"planilha inválida ({type(e).__name__})") from e
    if not r["tipo"]:
        raise HTTPException(status_code=400, detail="não reconheci a planilha (Clientes, Profissionais ou CSAT)")
    return {"ok": True, **r}


@app.post("/fichas/gerar")
def fichas_gerar(request: Request):
    from fastapi.responses import RedirectResponse
    _checar_painel(request)
    fichas.gerar_do_banco()
    return RedirectResponse("/fichas?ok=Gerando+as+fichas+dos+históricos+do+banco", status_code=303)


@app.post("/fichas/apagar")
async def fichas_apagar(request: Request):
    from urllib.parse import parse_qs, quote
    from fastapi.responses import RedirectResponse
    _checar_painel(request)
    tel = (parse_qs((await request.body()).decode()).get("tel") or [""])[0]
    apagou = fichas.apagar(tel)
    return RedirectResponse("/fichas?ok=" + quote("Ficha apagada." if apagou else "Não havia ficha."), status_code=303)


@app.get("/conversas", response_class=HTMLResponse)
def conversas(request: Request, tel: str = "") -> HTMLResponse:
    _checar_painel(request)
    if not registro.ligado():
        return _pagina("Conversas", "<p>Banco não configurado (falta DATABASE_URL).</p>")
    linhas = []
    for c in registro.listar(100, tel):
        linhas.append(
            f"<tr><td><a href='/conversas/{html.escape(c['id'])}'>{_brt(c['atualizado'])}</a></td>"
            f"<td>{html.escape(c['phone'])}</td><td>{c['mensagens']}</td>"
            f"<td>{html.escape(c['destino'] or 'em andamento')}</td><td>{html.escape(c['resumo'])}</td></tr>")
    busca = ("<form><input name='tel' placeholder='filtrar por telefone' value='" + html.escape(tel)
             + "'> <button>Filtrar</button></form><br>")
    tabela = ("<table><tr><th>Última msg</th><th>Telefone</th><th>Msgs</th><th>Destino</th><th>Resumo</th></tr>"
              + "".join(linhas) + "</table>")
    return _pagina("Conversas do agente", busca + tabela)


@app.get("/conversas/{conversa_id}", response_class=HTMLResponse)
def conversa(request: Request, conversa_id: str) -> HTMLResponse:
    _checar_painel(request)
    msgs = registro.mensagens_da_conversa(conversa_id)
    corpo = "".join(
        f"<div class='{'a' if m['de'] == 'agente' else 'c'}'>{html.escape(m['texto'])}<br>"
        f"<small>{_brt(m['quando'])}</small></div>" for m in msgs) or "<p>Sem mensagens.</p>"
    return _pagina("Conversa", "<p><a href='/conversas'>← voltar</a></p>" + corpo)


def _resposta_avaliar(corpo: dict) -> dict:
    from agente import ARTES_AVALIACAO, texto_convite_avaliacao
    unidade = pos_servico_painel.unidade_do_telefone(corpo["phone"])
    unidade = unidade if unidade in ARTES_AVALIACAO else "Contagem"
    texto = texto_convite_avaliacao(unidade).replace("Que bom que gostou! ", "Obrigado! ", 1)
    base = (corpo.get("_url_base") or os.environ.get("AGENTE_URL_PUBLICA", "")).rstrip("/")
    msg: dict[str, Any] = {"text": texto}
    if base:
        msg.update(attachment=f"{base}/arte/{ARTES_AVALIACAO[unidade]}", filename="avaliacao-maria-brasileira.png")
    return {"context": corpo.get("context") or {}, "messages": [msg]}


# ---------------------------------------------------------------- convite de avaliacao pos-servico
@app.get("/pos-servico", response_class=HTMLResponse)
def pos_servico(request: Request, ver: str = "pendente", ok: str = "") -> HTMLResponse:
    _checar_painel(request)
    ps = pos_servico_painel
    if not reativacao_painel.ligado():
        return _pagina("Convite de avaliação", "<p>Banco não configurado (falta DATABASE_URL).</p>")
    nomes = {"pendente": "Para enviar", "enviado": "Enviados", "descartado": "Descartados"}
    ver = ver if ver in nomes else "pendente"
    try:
        cont = ps.contagens()
        linhas = ps.listar(ver)
    except Exception as e:  # noqa: BLE001
        return _pagina("Convite de avaliação", f"<p>Não consegui ler o banco ({html.escape(type(e).__name__)}).</p>")
    abas = " · ".join((f"<b>{n} ({cont.get(k, 0)})</b>" if k == ver else f"<a href='/pos-servico?ver={k}'>{n} ({cont.get(k, 0)})</a>")
                      for k, n in nomes.items())
    aviso = f"<p style='background:#e5f4e4;padding:8px'>{html.escape(ok)}</p>" if ok else ""
    explica = ("<p><small>Quem foi atendido no dia (o leitor lê às 20h). Ficam de fora quem pediu para não receber "
               "e quem já recebeu nos últimos 90 dias. Quem tem reclamação no CSAT aparece marcado e não vai no CSV.</small></p>")
    exemplo = ""
    if linhas:
        exemplo = ("<details><summary>Como a mensagem fica (1º da lista)</summary><pre style='white-space:pre-wrap'>"
                   + html.escape(ps.texto_da_mensagem(linhas[0])) + "\n\n[Avaliar] [Falar com a equipe] [Não quero receber]</pre></details>")
    corpo_tab = "".join(
        f"<tr><td><input type=checkbox name=id value='{int(c['cliente_id'])}'></td>"
        f"<td>{html.escape(c['nome'] or '?')}{' <b style=\'color:#b00\'>reclamação no CSAT</b>' if c.get('reclamacao') else ''}</td>"
        f"<td>…{html.escape(reativacao_painel.final_tel(c['telefone'])[-4:])}</td>"
        f"<td>{reativacao_painel.data_br(c['data'])}</td><td>{html.escape(c['servico'] or '')}</td>"
        f"<td>{html.escape(c['unidade'] or '?')}</td></tr>" for c in linhas)
    botoes = {"pendente": "<button name=acao value=descartado>Descartar marcados</button>",
              "descartado": "<button name=acao value=pendente>Voltar para a lista</button>"}.get(ver, "")
    tabela = (f"<form method=post action='/pos-servico?ver={ver}'><table>"
              "<tr><th></th><th>Cliente</th><th>Tel.</th><th>Atendimento</th><th>Serviço</th><th>Unidade</th></tr>"
              + (corpo_tab or "<tr><td colspan=6>Ninguém aqui.</td></tr>") + f"</table><br>{botoes}</form>")
    envio = ""
    if ver == "pendente" and linhas:
        envio = ("<h3>Enviar</h3><p>1. Baixe a lista e suba na campanha do Aspa com o modelo aprovado: "
                 "<a href='/pos-servico.csv'>pos-servico.csv</a></p>"
                 "<form method=post action='/pos-servico?ver=pendente'><p>2. Depois de disparar no Aspa: "
                 "<button name=acao value=enviado>Marcar os da lista como enviados</button></p></form>")
    return _pagina("Convite de avaliação (pós-serviço)", aviso + abas + explica + exemplo + tabela + envio)


@app.post("/pos-servico", response_class=HTMLResponse)
async def pos_servico_decidir(request: Request, ver: str = "pendente"):
    _checar_painel(request)
    from urllib.parse import parse_qs, quote
    from fastapi.responses import RedirectResponse
    form = parse_qs((await request.body()).decode())
    acao = (form.get("acao") or [""])[0]
    ids = [int(x) for x in form.get("id") or [] if x.isdigit()]
    if acao == "enviado":  # so os que foram no CSV (pendentes sem reclamacao)
        alvo = [int(c["cliente_id"]) for c in await run_in_threadpool(pos_servico_painel.para_enviar)]
        n = await run_in_threadpool(pos_servico_painel.marcar_enviados, alvo)
        msg = f"{n} marcados como enviados. Só voltam para a lista depois de 90 dias."
    else:
        n = await run_in_threadpool(pos_servico_painel.decidir, ids, acao)
        msg = f"{n} cliente(s) movidos."
    return RedirectResponse(f"/pos-servico?ver={ver}&ok={quote(msg)}", status_code=303)


@app.get("/pos-servico.csv")
def pos_servico_csv(request: Request):
    _checar_painel(request)
    from fastapi.responses import Response
    texto = pos_servico_painel.csv_para_enviar(pos_servico_painel.para_enviar())
    return Response(texto, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=pos-servico.csv"})


# ---------------------------------------------------------------- contratos e propostas (Clicksign)
@app.get("/contratos", response_class=HTMLResponse)
def contratos_painel(request: Request, modelo: str = "", ok: str = "", recarregar: str = "") -> HTMLResponse:
    """A equipe preenche o modelo e cria o envelope (rascunho); outro clique envia para assinatura."""
    _checar_painel(request)
    if not clicksign.ligado():
        return _pagina("Contratos e propostas", "<p>Desligado: falta CLICKSIGN_TOKEN no Railway.</p>")
    ms = clicksign.modelos(recarregar=bool(recarregar), extras=contratos.modelos_salvos())
    aviso = f"<p style='background:#e5f4e4;padding:8px'>{html.escape(ok)}</p>" if ok else ""
    amb = "produção" if "app." in clicksign.base() else "sandbox (teste)"
    d = clicksign.DIAG
    diag = ("<p><small>Lista automática da Clicksign: "
            + (f"<b style='color:#b00'>falhou</b> ({html.escape(d['erro'])})" if d.get("erro")
               else f"{d.get('encontrados', 0)} modelo(s) encontrados pela API")
            + " · <a href='/contratos?recarregar=1'>recarregar</a></small></p>")
    import contrato_fluxo
    pac = []
    for pub, rot in (("cliente", "Clientes/empresas"), ("prestadora", "Prestadoras")):
        nomes = contrato_fluxo.pacote(pub)
        itens = ", ".join(html.escape(n) + ("" if n in ms else " <b style='color:#b00'>(não encontrado)</b>") for n in nomes)
        pac.append(f"{rot}: {itens or '<i>não configurado</i>'}")
    diag += ("<p><small>Pacotes pelo WhatsApp (CLICKSIGN_PACOTE_CLIENTE / _PRESTADORA, nomes separados por ;): "
             + " · ".join(pac) + f" · envio: {contrato_fluxo.modo_envio()}</small></p>")
    adicionar = ("<details" + ("" if ms else " open") + "><summary>Adicionar modelo pela chave</summary>"
                 "<form method=post action='/contratos'><p><small>Na Clicksign: Automação &gt; Modelos, copie a CHAVE do modelo. "
                 "Os campos são lidos do modelo; se não forem, escreva-os separados por vírgula (ex.: razao_social, cnpj, valor).</small></p>"
                 "<input name=nome_modelo placeholder='Nome (ex.: Proposta empresa)'> "
                 "<input name=chave_modelo placeholder='Chave' style='width:22em'><br>"
                 "<input name=campos_modelo placeholder='Campos (opcional)' style='width:100%;margin-top:6px'><br>"
                 "<button name=acao value=modelo style='margin-top:6px'>Adicionar modelo</button></form></details>")
    if not ms:
        return _pagina("Contratos e propostas", aviso + f"<p>Ambiente: {amb}. Nenhum modelo ainda.</p>" + diag + adicionar)
    escolha = " · ".join((f"<b>{html.escape(n)}</b>" if n == modelo else
                          f"<a href='/contratos?modelo={html.escape(n)}'>{html.escape(n)}</a>") for n in ms)
    form = ""
    if modelo in ms:
        campos = "".join(f"<p><label>{html.escape(c)}<br><input name='campo:{html.escape(c)}' style='width:100%'></label></p>"
                         for c in ms[modelo].get("campos") or []) or (
            "<p><small>Não achei campos {{...}} neste modelo; ele será gerado como está.</small></p>")
        sig = "".join(
            f"<fieldset><legend>Signatário {i}{' (opcional)' if i > 1 else ''}</legend>"
            f"<input name=nome{i} placeholder='Nome completo'> <input name=email{i} placeholder='E-mail'> "
            f"<input name=tel{i} placeholder='WhatsApp com DDD'> <select name=via{i}><option value=whatsapp>enviar por WhatsApp</option>"
            f"<option value=email>enviar por e-mail</option></select></fieldset>" for i in (1, 2))
        form = (f"<form method=post action='/contratos'><input type=hidden name=modelo value='{html.escape(modelo)}'>"
                f"<p><label>Nome do envelope<br><input name=envelope style='width:100%' placeholder='Ex.: Contrato Padaria X dez/2026'></label></p>"
                f"{campos}{sig}<p><button name=acao value=rascunho>Criar rascunho na Clicksign</button></p>"
                "<p><small>Os dados vão direto para a Clicksign; aqui guardamos só o modelo, o primeiro nome e o status. "
                "O rascunho não é enviado: confira na Clicksign e clique em Enviar abaixo.</small></p></form>")
    try:
        lista = contratos.listar()
    except Exception as e:  # noqa: BLE001
        lista = []
        aviso += f"<p>Banco indisponível ({html.escape(type(e).__name__)}).</p>"
    linhas = "".join(
        f"<tr><td>{_brt(c['criado'])}</td><td>{html.escape(c['modelo'] or '')}</td><td>{html.escape(c['signatario'] or '')}</td>"
        f"<td>{html.escape(clicksign.ROTULOS.get(c['status'] or '', c['status'] or '?'))}</td><td>"
        + (f"<form method=post action='/contratos' style='display:inline'><input type=hidden name=envelope_id value='{html.escape(c['envelope_id'])}'>"
           + ("<button name=acao value=enviar onclick=\"return confirm('Enviar para assinatura agora?')\">Enviar para assinatura</button> "
              if c["status"] == "draft" else "")
           + "<button name=acao value=atualizar>Atualizar status</button></form>")
        + "</td></tr>" for c in lista)
    tabela = ("<h3>Envelopes</h3><table><tr><th>Criado</th><th>Modelo</th><th>Signatário</th><th>Situação</th><th></th></tr>"
              + (linhas or "<tr><td colspan=5>Nenhum ainda.</td></tr>") + "</table>")
    return _pagina("Contratos e propostas", aviso + f"<p>Ambiente: <b>{amb}</b>. Modelo: {escolha}</p>" + form + tabela
                   + diag + adicionar)


@app.post("/contratos")
async def contratos_acao(request: Request):
    _checar_painel(request)
    from urllib.parse import parse_qs, quote
    from fastapi.responses import RedirectResponse
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
    acao, msg = form.get("acao"), ""
    try:
        if acao == "modelo":
            nome_m = (form.get("nome_modelo") or "").strip()
            chave_m = (form.get("chave_modelo") or "").strip()
            if not nome_m or len(chave_m) < 30:
                raise clicksign.ErroClicksign("informe o nome e a chave completa do modelo")
            campos = [c.strip().strip("{} ") for c in (form.get("campos_modelo") or "").split(",") if c.strip()]
            achado = ""
            try:
                m = await run_in_threadpool(clicksign.modelo_pela_chave, chave_m)
                campos = campos or m["campos"]
                achado = " Conferido na Clicksign."
            except Exception as e:  # noqa: BLE001
                achado = f" Atenção: a Clicksign não confirmou a chave ({e})."
            await run_in_threadpool(contratos.salvar_modelo, nome_m, chave_m.lower(), campos)
            msg = f"Modelo {nome_m} adicionado com {len(campos)} campo(s).{achado}"
            return RedirectResponse(f"/contratos?modelo={quote(nome_m)}&ok={quote(msg)}", status_code=303)
        if acao == "rascunho":
            ms = clicksign.modelos(extras=contratos.modelos_salvos())
            modelo = form.get("modelo", "")
            if modelo not in ms:
                raise clicksign.ErroClicksign("modelo desconhecido")
            dados = {k[6:]: v for k, v in form.items() if k.startswith("campo:")}
            sigs = [{"nome": form[f"nome{i}"], "email": form.get(f"email{i}", ""), "telefone": form.get(f"tel{i}", ""),
                     "via": form.get(f"via{i}", "whatsapp")} for i in (1, 2) if form.get(f"nome{i}", "").strip()]
            if not sigs:
                raise clicksign.ErroClicksign("informe ao menos um signatário")
            for s in sigs:
                if len(s["nome"].split()) < 2:
                    raise clicksign.ErroClicksign("o nome do signatário precisa ter nome e sobrenome")
                if s["via"] == "whatsapp" and len("".join(c for c in s["telefone"] if c.isdigit())) < 10:
                    raise clicksign.ErroClicksign("para enviar por WhatsApp, informe o celular com DDD")
                if s["via"] == "email" and "@" not in s["email"]:
                    raise clicksign.ErroClicksign("para enviar por e-mail, informe o e-mail")
            nome = form.get("envelope") or f"{modelo} - {sigs[0]['nome']}"
            r = await run_in_threadpool(clicksign.criar_envelope, nome, ms[modelo]["key"], dados, sigs,
                                        modelo.lower().replace(" ", "-") + ".docx")
            publico = "prestadora" if "prestad" in modelo.lower() or "profission" in modelo.lower() else "cliente"
            await run_in_threadpool(contratos.gravar, modelo, publico, sigs[0]["nome"], r["envelope_id"], "draft")
            msg = "Rascunho criado na Clicksign. Confira lá e depois clique em Enviar para assinatura."
        elif acao == "enviar":
            await run_in_threadpool(clicksign.enviar, form["envelope_id"])
            await run_in_threadpool(contratos.atualizar, form["envelope_id"], "running", True)
            msg = "Enviado para assinatura."
        elif acao == "atualizar":
            st = await run_in_threadpool(clicksign.status, form["envelope_id"])
            await run_in_threadpool(contratos.atualizar, form["envelope_id"], st)
            msg = f"Situação: {clicksign.ROTULOS.get(st, st)}."
    except Exception as e:  # noqa: BLE001
        msg = f"Não deu certo: {e}"
        log.warning("contratos: %s", e)
    return RedirectResponse(f"/contratos?ok={quote(msg)}", status_code=303)


# ---------------------------------------------------------------- reativacao de clientes
_SITUACOES = {"pendente": "Para conferir", "aprovado": "Aprovados (prontos para enviar)",
              "enviado": "Enviados", "descartado": "Descartados", "nao_quer": "Pediram para não receber"}


@app.get("/reativacao", response_class=HTMLResponse)
def reativacao(request: Request, ver: str = "pendente", ok: str = "") -> HTMLResponse:
    _checar_painel(request)
    rp = reativacao_painel
    if not rp.ligado():
        return _pagina("Reativação de clientes", "<p>Banco não configurado (falta DATABASE_URL).</p>")
    ver = ver if ver in _SITUACOES else "pendente"
    try:
        cont = rp.contagens()
        linhas = rp.listar(ver)
    except Exception as e:  # noqa: BLE001
        return _pagina("Reativação de clientes", f"<p>Não consegui ler o banco ({html.escape(type(e).__name__)}).</p>")
    dias = cont.pop("_dias", {}) if cont else {}
    abas = " · ".join(
        (f"<b>{html.escape(n)} ({cont.get(k, 0)})</b>" if k == ver else
         f"<a href='/reativacao?ver={k}'>{html.escape(n)} ({cont.get(k, 0)})</a>") for k, n in _SITUACOES.items())
    aviso = f"<p style='background:#e5f4e4;padding:8px'>{html.escape(ok)}</p>" if ok else ""
    lidos = ("<form method=post action='/reativacao?ver=pendente'><p><button name=acao value=planilha>"
             "Atualizar a lista pela planilha de Clientes</button> <small>Usa a planilha importada em /fichas "
             "(último atendimento entre 45 e 180 dias). Nada é lido do Conexão. Para dados novos, importe uma planilha "
             "nova em /fichas antes.</small></p></form>")
    exemplo = ""
    if linhas:
        exemplo = ("<details><summary>Como a mensagem fica (1º da lista)</summary><pre style='white-space:pre-wrap'>"
                   + html.escape(rp.texto_da_mensagem(linhas[0])) + "</pre></details>")
    corpo_tab = "".join(
        f"<tr><td><input type=checkbox name=id value='{int(c['cliente_id'])}'></td>"
        f"<td>{html.escape(c['nome'] or '?')}</td><td>…{html.escape(rp.final_tel(c['telefone'])[-4:])}</td>"
        f"<td>{rp.data_br(c['ultimo'])}</td><td>{html.escape(c['servico'] or '')}</td>"
        f"<td>{html.escape(c['unidade'] or '?')}</td></tr>" for c in linhas)
    botoes = {
        "pendente": "<button name=acao value=aprovado>Aprovar marcados</button> "
                    "<button name=acao value=descartado>Descartar marcados</button>",
        "aprovado": "<button name=acao value=pendente>Voltar para conferir</button>",
        "descartado": "<button name=acao value=pendente>Voltar para conferir</button>",
    }.get(ver, "")
    marcar_todos = ("<label><input type=checkbox onclick=\"document.querySelectorAll('input[name=id]')"
                    ".forEach(x=>x.checked=this.checked)\"> marcar todos</label>")
    tabela = (f"<form method=post action='/reativacao?ver={ver}'>{marcar_todos if botoes else ''}<table>"
              "<tr><th></th><th>Cliente</th><th>Tel.</th><th>Último atendimento</th><th>Serviço</th><th>Unidade</th></tr>"
              + (corpo_tab or "<tr><td colspan=6>Ninguém aqui.</td></tr>") + f"</table><br>{botoes}</form>")
    envio = ""
    if ver == "aprovado" and linhas:
        envio = ("<h3>Enviar</h3><p>1. Baixe a lista e suba na campanha do Aspa com o modelo aprovado: "
                 "<a href='/reativacao.csv'>reativacao.csv</a></p>"
                 "<form method=post action='/reativacao?ver=aprovado'><p>2. Depois de disparar no Aspa: "
                 "<button name=acao value=enviado>Marcar todos os aprovados como enviados</button></p></form>")
    return _pagina("Reativação de clientes", aviso + abas + lidos + exemplo + tabela + envio)


@app.post("/reativacao", response_class=HTMLResponse)
async def reativacao_decidir(request: Request, ver: str = "pendente"):
    _checar_painel(request)
    from urllib.parse import parse_qs, quote
    from fastapi.responses import RedirectResponse
    form = parse_qs((await request.body()).decode())
    acao = (form.get("acao") or [""])[0]
    ids = [int(x) for x in form.get("id") or [] if x.isdigit()]
    if acao == "planilha":
        r = await run_in_threadpool(reativacao_painel.gerar_da_planilha)
        msg = r.get("erro") or (f"Lista atualizada: {r['candidatos']} clientes com último atendimento entre {r['dias']} e "
                                f"{r['janela']} dias ({r['sem_celular']} sem celular ficaram de fora).")
        return RedirectResponse(f"/reativacao?ver={ver}&ok={quote(msg)}", status_code=303)
    if acao == "enviado":
        n = await run_in_threadpool(reativacao_painel.marcar_enviados)
        msg = f"{n} marcados como enviados. Eles só voltam para a lista depois de 90 dias."
    else:
        n = await run_in_threadpool(reativacao_painel.decidir, ids, acao)
        msg = f"{n} cliente(s) movidos para: {_SITUACOES.get(acao, acao)}."
    return RedirectResponse(f"/reativacao?ver={ver}&ok={quote(msg)}", status_code=303)


@app.get("/reativacao.csv")
def reativacao_csv(request: Request):
    _checar_painel(request)
    from fastapi.responses import Response
    texto = reativacao_painel.csv_aprovados(reativacao_painel.listar("aprovado", 2000))
    return Response(texto, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=reativacao.csv"})


_INICIO = time.time()
_CEP_TESTE: tuple = ()


def _brt(v) -> str:
    """Qualquer horario (datetime, texto ISO ou timestamp) em Brasilia (UTC-3), dd/mm HH:MM."""
    from datetime import datetime, timedelta, timezone
    if v in (None, ""):
        return ""
    try:
        if isinstance(v, (int, float)):
            d = datetime.fromtimestamp(v, timezone.utc)
        elif isinstance(v, datetime):
            d = v
        else:
            d = datetime.fromisoformat(str(v).strip().replace(" ", "T").replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone(timedelta(hours=-3))).strftime("%d/%m %H:%M")
    except (ValueError, TypeError, OSError):
        return str(v)[:16]


def _agora_brt() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 3 * 3600))


def _hora_brt(ts: float | None = None) -> str:
    return time.strftime("%d/%m %H:%M", time.gmtime((ts or time.time()) - 3 * 3600))


def _itens_status() -> list[tuple[str, str, str, str]]:
    """(peca, cor, situacao, o que fazer) para o painel /status. Cores: ok, atencao, erro, desligado."""
    import transcricao
    from agente import ESFORCO, MODELO
    itens: list[tuple[str, str, str, str]] = []

    commit = os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")[:7]
    msg = os.environ.get("RAILWAY_GIT_COMMIT_MESSAGE", "").splitlines()[0][:80] if os.environ.get("RAILWAY_GIT_COMMIT_MESSAGE") else ""
    itens.append(("Versão no ar", "ok", f"commit {commit or '?'} {html.escape(msg)}<br><small>no ar desde {_hora_brt(_INICIO)}</small>",
                  "Se uma mudança nova não aparece aqui, veja em Railway > Deployments se o último deploy falhou."))

    if MODO != "ia":
        itens.append(("Agente (IA)", "atencao", f"modo <b>{html.escape(MODO)}</b> (teste sem IA)", "No Railway, AGENTE_MODO = ia."))
    elif not LIGADO:
        itens.append(("Agente (IA)", "atencao", "DESLIGADO: tudo vai para a equipe", "Para religar: AGENTE_LIGADO = 1."))
    elif not os.environ.get("ANTHROPIC_API_KEY"):
        itens.append(("Agente (IA)", "erro", "sem ANTHROPIC_API_KEY", "Criar a variável ANTHROPIC_API_KEY no Railway."))
    else:
        itens.append(("Agente (IA)", "ok", f"ligado, modelo {html.escape(MODELO)} ({html.escape(ESFORCO)})", ""))

    chamadas = list(_ULTIMAS)
    if not TOKEN:
        itens.append(("Aspa", "erro", "AGENTE_TOKEN não configurado", "Criar AGENTE_TOKEN no Railway (o mesmo do passo Agente de IA no Aspa)."))
    elif not chamadas:
        itens.append(("Aspa", "atencao", "nenhuma mensagem recebida desde que o agente subiu", "Normal logo após um deploy. Mande uma mensagem de teste."))
    else:
        erros = [c for c in chamadas if c.get("status") != 200]
        falhas = [c for c in chamadas if c.get("variable_devolvida") == "humano" and c.get("mensagens_devolvidas") == 1 and (c.get("segundos_para_responder") or 0) >= 20]
        desistiu = [c for c in chamadas if c.get("aspa_desistiu_antes_da_resposta")]
        tempos = [c["segundos_para_responder"] for c in chamadas if c.get("segundos_para_responder") is not None]
        media = sum(tempos) / len(tempos) if tempos else 0
        ultima = chamadas[-1].get("quando", "")
        cor = "erro" if erros or desistiu else ("atencao" if falhas or media > 15 else "ok")
        itens.append(("Aspa", cor, f"{len(chamadas)} mensagens recentes, última {html.escape(ultima)}; resposta média {media:.1f} s"
                      + (f"; <b>{len(erros)} recusadas</b>" if erros else "") + (f"; <b>Aspa desistiu de esperar {len(desistiu)}x</b>" if desistiu else ""),
                      "Recusadas: conferir o token no Aspa. Aspa desistiu: resposta lenta, ver tempos no /diagnostico." if cor != "ok" else ""))

    banco_url = os.environ.get("DATABASE_URL", "")
    if not banco_url.strip() or "${{" in banco_url:
        itens.append(("Banco (Postgres)", "erro", "DATABASE_URL ausente, vazia ou referência não resolvida",
                      "No Railway, DATABASE_URL = ${{Postgres.DATABASE_URL}} e conferir se o Postgres tem a variável preenchida."))
    else:
        try:
            h = registro.resumo_historicos()
            itens.append(("Banco (Postgres)", "ok", "conectado", ""))
            total = h.get("total")
            itens.append(("Históricos do Aspa", "ok" if total else "atencao",
                          f"{total or 0} recebidos; último {html.escape(_brt(h.get('ultimo_recebido')) or '-')}",
                          "" if total else "Configurar no Aspa o webhook de conclusão para /aspa/historico."))
            try:
                vol = registro.volume().get("hoje") or {}
                itens.append(("Volume hoje", "ok", f"{vol.get('conversas', 0)} conversas · {vol.get('mensagens_clientes', 0)} msgs de clientes · "
                              f"{vol.get('passadas_para_equipe', 0)} passadas para a equipe · <a href='/volume'>ver 7 e 30 dias</a>", ""))
            except Exception:  # noqa: BLE001
                pass
            fc = fichas.contagem()
            if fichas.ligado():
                itens.append(("Fichas dos clientes", "ok" if fc.get("fichas") else "atencao",
                              f"{fc.get('fichas', 0)} fichas" + (" (processando)" if fichas.PROGRESSO.get("rodando") else "")
                              + " · planilhas: " + ", ".join(f"{k} {v}" for k, v in base_planilhas.contagem().items()),
                              "" if fc.get("fichas") else "Abrir /fichas e importar o backup do Aspa."))
        except Exception as e:  # noqa: BLE001
            itens.append(("Banco (Postgres)", "erro", f"falha ao conectar ({type(e).__name__})", "Ver se o serviço Postgres está ativo no Railway."))

    a = asaas.diagnostico()
    if not a.get("chave_configurada"):
        itens.append(("Asaas (boleto/Pix/NF)", "desligado", "sem chave: pedidos vão para o financeiro", "Opcional. Ver passo 1 do passo a passo de produção."))
    elif not a.get("chave_e_do_ambiente"):
        itens.append(("Asaas (boleto/Pix/NF)", "erro", f"a chave não é do ambiente {html.escape(a.get('ambiente', ''))}",
                      "Chave de produção começa com $aact_prod_ e pede ASAAS_AMBIENTE = producao."))
    elif a.get("erro_ao_acessar"):
        cod = a.get("http_status")
        motivo = html.escape(a.get("motivo_asaas") or a.get("erro_ao_acessar") or "")[:300]
        if cod == 401:
            fazer = ("Chave inválida para este ambiente: copiar de novo a chave inteira (com o $ do começo), "
                     "conferir se é da conta de produção e se não foi desativada/expirada; depois Deploy.")
        elif cod == 403:
            fazer = ("Chave aceita mas sem acesso: no Asaas, ver se a chave tem leitura de Clientes, Cobranças e Notas fiscais, "
                     "se há lista de IPs autorizados (liberar ou tirar a lista) e se a conta está aprovada para usar a API.")
        else:
            fazer = "Asaas não respondeu como esperado; tentar de novo em alguns minutos. Se persistir, mandar este texto."
        itens.append(("Asaas (boleto/Pix/NF)", "erro", f"a chave foi recusada pelo Asaas (HTTP {cod or '-'})<br><small>{motivo}</small>", fazer))
    else:
        cor = "atencao" if a.get("ambiente") != "producao" else "ok"
        itens.append(("Asaas (boleto/Pix/NF)", cor, f"funcionando no ambiente <b>{html.escape(a.get('ambiente', ''))}</b>",
                      "Ainda é a conta de teste: trocar pela chave de produção." if cor != "ok" else ""))

    t = transcricao.situacao().get("transcricao", "")
    ult = transcricao.ULTIMO
    cor = "desligado" if t.startswith("desligada") else ("ok" if "chave OK" in t else "erro")
    extra = f"<br><small>último áudio: {html.escape(str(ult.get('resultado')))}</small>" if ult else ""
    ig_cor, ig_sit, ig_faz = instagram.resumo_status()
    itens.append(("Instagram (API do Meta)", ig_cor, html.escape(ig_sit).replace("&lt;br&gt;", "<br>") + " · <a href='/instagram'>abrir</a>", ig_faz))
    itens.append(("Áudio (transcrição)", cor, html.escape(t) + extra,
                  "Recriar TRANSCRICAO_CHAVE (chave gsk_ da Groq), sem espaços." if cor == "erro" else ""))

    try:
        from area import verificar_cep
        global _CEP_TESTE
        if not _CEP_TESTE or time.time() - _CEP_TESTE[0] > 600:  # testa no maximo a cada 10 min
            _CEP_TESTE = (time.time(), verificar_cep("30130010"))
        v = _CEP_TESTE[1]
        fonte = v.get("localizacao_no_mapa", "nenhuma")
        if not v.get("bairro"):
            cor, sit = "erro", "CEP de teste não foi encontrado (ViaCEP/BrasilAPI sem resposta)"
            faz = "As consultas de CEP estão fora agora; o agente pede rua e bairro ao cliente. Se persistir, me avise."
        elif os.environ.get("GOOGLE_MAPS_KEY") and fonte != "google":
            cor, sit = "atencao", f"CEP ok (bairro {html.escape(v['bairro'])}), mas o ponto no mapa veio de: {html.escape(str(fonte))}"
            faz = "A chave do Google não localizou o CEP: veja a linha 'Google: Geocoding API' abaixo, com o erro exato."
        else:
            cor, sit, faz = "ok", f"CEP de teste ok (bairro {html.escape(v['bairro'])}); ponto no mapa: {html.escape(str(fonte))}", ""
        itens.append(("Consulta de CEP", cor, sit + f"<br><small>teste às {_hora_brt(_CEP_TESTE[0])}</small>", faz))
    except Exception as e:  # noqa: BLE001
        itens.append(("Consulta de CEP", "erro", f"falha no teste ({type(e).__name__})", "Me avise."))

    itens.append(("Clima", "ok" if os.environ.get("AGENTE_CLIMA", "1") == "1" else "desligado",
                  "ligado (Open-Meteo, sem chave)" if os.environ.get("AGENTE_CLIMA", "1") == "1" else "desligado", ""))
    g = google_diag.testar()
    if not g:
        itens.append(("Google Maps", "desligado", "desligado (sem GOOGLE_MAPS_KEY)", ""))
    apis = g.get("apis") or {}
    if apis:
        ruins = {n: r for n, r in apis.items() if r["status"] != "OK"}
        if not ruins:
            itens.append(("Google", "ok", f"{len(apis)} APIs respondendo (CEP, Street View, satélite, rotas)", ""))
        else:
            det = "".join(f"<br><b>{html.escape(n)}</b>: {html.escape(r['status'])} <code>{html.escape(r['erro'][:160])}</code>"
                          for n, r in ruins.items())
            dicas = list(dict.fromkeys(r["dica"] for r in ruins.values() if r["dica"]))
            itens.append(("Google", "erro", f"{len(apis) - len(ruins)} de {len(apis)} APIs ok{det}"
                          f"<br><small>teste às {_hora_brt(g['quando'])}</small>",
                          html.escape(" ".join(dicas) or "Confira se a API está ativada no MESMO projeto da chave e se as restrições da chave a incluem.")
                          + " Depois de mudar, espere uns 5 min e abra <a href='/status?testar=1'>/status?testar=1</a>."))

    if radar.ligado():
        st = radar.estado()
        n, erros = len(st.get("eventos") or []), st.get("erros") or {}
        itens.append(("Radar do dia", "atencao" if erros else "ok",
                      (f"{n} evento(s) · lido às {_hora_brt(st['em'])}" if st.get("em") else "primeira leitura em andamento")
                      + (f"<br><small>fora agora: {html.escape(', '.join(erros))}</small>" if erros else ""),
                      "Abra <a href='/radar'>/radar</a> para ver os eventos." if n else ""))
    itens += _status_integracoes_publicas()
    itens.append(_status_conexao())
    return itens


_VISTA_TESTE: dict[str, Any] = {}


def _status_integracoes_publicas() -> list[tuple]:
    """Feriados, CNPJ e vista do local (Street View / satelite)."""
    import cnpj
    import feriados
    from datetime import date
    out = []
    if feriados.ligado():
        prox = feriados.do_periodo("Belo Horizonte", date.today(), 60)
        out.append(("Feriados", "ok", f"{len(prox)} nos próximos 60 dias (BH)"
                    + (f"; próximo {next(iter(prox)):%d/%m}" if prox else ""), ""))
    else:
        out.append(("Feriados", "desligado", "desligado (AGENTE_FERIADOS=0)", ""))
    out.append(("Consulta de CNPJ", "ok" if cnpj.ligado() else "desligado",
                "ligada (BrasilAPI, sem chave)" if cnpj.ligado() else "desligada", ""))
    if clicksign.ligado():
        amb = "produção" if "app." in clicksign.base() else "sandbox"
        n = len(clicksign.modelos(extras=contratos.modelos_salvos()))
        out.append(("Clicksign", "ok" if n else "atencao", f"ligada ({amb}), {n} modelo(s)",
                    "" if n else "Cadastrar os modelos .docx na Clicksign (campos como {{nome_do_campo}})."))
    else:
        out.append(("Clicksign", "desligado", "desligada (sem CLICKSIGN_TOKEN)", ""))
    if not vista.ligado():
        out.append(("Vista do local", "desligado", "desligada (sem GOOGLE_MAPS_KEY ou AGENTE_VISTA=0)", ""))
        return out
    if time.time() - _VISTA_TESTE.get("t", 0) > 300:
        try:
            import httpx
            r = httpx.get("https://maps.googleapis.com/maps/api/streetview/metadata",
                          params={"location": "Praça Sete de Setembro, Belo Horizonte", "key": os.environ["GOOGLE_MAPS_KEY"]},
                          timeout=5).json()
            _VISTA_TESTE.update(t=time.time(), status=r.get("status"), erro=r.get("error_message", ""))
        except Exception as e:  # noqa: BLE001
            _VISTA_TESTE.update(t=time.time(), status=f"falha ({type(e).__name__})", erro="")
    st = _VISTA_TESTE.get("status")
    if st == "OK":
        out.append(("Vista do local", "ok", "Street View respondendo", ""))
    else:
        erro = _VISTA_TESTE.get("erro", "")
        out.append(("Vista do local", "atencao", f"Street View: {html.escape(str(st))}"
                    + (f": <code>{html.escape(erro)}</code>" if erro else ""),
                    html.escape(google_diag.dica(erro) or "No Google Cloud, ative a Street View Static API e a Maps Static API no projeto da chave.")))
    return out


def _status_conexao() -> tuple[str, str, str, str]:
    """Linha do /status: ligação do agente com o Conexão (variáveis, leitor, token, login, última leitura)."""
    nome = "Conexão (leitor)"
    leitor = os.environ.get("LEITOR_URL", "").rstrip("/")
    token = os.environ.get("LEITOR_TOKEN", "")
    linhas, cor, faz = [], "ok", ""

    def pior(c: str) -> None:
        nonlocal cor
        ordem = {"ok": 0, "desligado": 1, "atencao": 2, "erro": 3}
        if ordem.get(c, 0) > ordem.get(cor, 0):
            cor = c

    if os.environ.get("AGENTE_CONEXAO", "1") == "0":
        return (nome, "desligado", "consulta desligada (AGENTE_CONEXAO=0)", "")
    falta = [n for n, v in (("LEITOR_URL", leitor), ("LEITOR_TOKEN", token)) if not v]
    if falta:
        return (nome, "erro", "variáveis do agente: falta " + " e ".join(falta),
                "No serviço do agente, criar " + " e ".join(falta) + " e aplicar (Deploy).")
    linhas.append("variáveis do agente: ok")
    if not leitor.startswith("https://"):
        pior("atencao")
        linhas.append("LEITOR_URL sem https://")
        faz = faz or "Começar a LEITOR_URL com https://"
    try:
        import httpx
        r = httpx.get(leitor + "/saude", timeout=6)
        saude = r.json() if r.status_code == 200 else {}
        if r.status_code != 200:
            pior("erro")
            linhas.append(f"leitor: HTTP {r.status_code}")
            faz = faz or "Ver se o serviço do leitor está ativo no Railway."
        else:
            linhas.append("leitor: responde")
            login = str(saude.get("login") or "-")
            linhas.append("login no Conexão: " + html.escape(login[:80]))
            if login != "ok" and login != "-":
                pior("erro" if "PARADO" in login.upper() or "falhou" in login else "atencao")
                faz = faz or "Login do leitor com problema: ver a conversa do leitor do Conexão."
            if saude.get("rodando_agora"):
                linhas.append("agora: " + html.escape(str(saude["rodando_agora"])[:60]))
            dia = next((e for e in saude.get("ultimas") or [] if e.get("tipo") in ("dia", "teste_dia")), None)
            if dia:
                linhas.append(f"última leitura de dia: {'ok' if dia.get('ok') else 'falhou'} ({html.escape(_brt(dia.get('fim')))})")
        try:  # E.O.C marcado pela Mari (confirmacao da vespera): ultimos resultados, so O.S. e estado
            e = httpx.get(leitor + "/eoc-recentes", headers={"authorization": f"Bearer {token}"}, timeout=6)
            recentes = e.json() if e.status_code == 200 else []
            if recentes:
                falhas = [r for r in recentes if r.get("estado") == "falhou"]
                linhas.append("E.O.C pela Mari: " + ", ".join(
                    f"O.S. {html.escape(str(r.get('os')))} {html.escape(str(r.get('estado')))}" for r in recentes[:5]))
                if falhas:
                    pior("atencao")
                    faz = faz or ("Marcar à mão o E.O.C em Previstos: O.S. "
                                  + ", ".join(html.escape(str(r.get("os"))) for r in falhas[:5]))
        except Exception:  # noqa: BLE001
            pass
        t = httpx.get(leitor + "/conferir-token", headers={"authorization": f"Bearer {token}"}, timeout=6)
        if t.status_code == 200:
            linhas.append("token: igual nos 2 serviços")
        elif t.status_code == 401:
            pior("erro")
            linhas.append("token: DIFERENTE entre agente e leitor")
            faz = faz or "Deixar LEITOR_TOKEN igual no agente e no leitor (sweet-balance)."
        elif t.status_code == 503:
            pior("erro")
            linhas.append("token: falta LEITOR_TOKEN no leitor")
            faz = faz or "Criar LEITOR_TOKEN no serviço do leitor (sweet-balance)."
        else:
            pior("atencao")
            linhas.append(f"token: não conferido (HTTP {t.status_code})")
    except Exception as e:  # noqa: BLE001
        pior("erro")
        linhas.append(f"leitor sem resposta ({type(e).__name__})")
        faz = faz or "Ver se o serviço do leitor está ativo e se a LEITOR_URL está certa."
    ultima = dict(getattr(conexao_db, "ULTIMA_LEITURA", {}) or {})
    if ultima:
        linhas.append(f"última consulta do agente: {html.escape(ultima.get('dia', ''))} → {html.escape(str(ultima.get('estado'))[:70])}")
        if str(ultima.get("estado", "")).startswith("erro"):
            pior("atencao")
    return (nome, cor, "<br>".join(linhas), faz)


@app.get("/status", response_class=HTMLResponse)
def status(request: Request, testar: str = "") -> HTMLResponse:
    """Painel único do ambiente, com cores e o que fazer (senha do painel). ?testar=1 refaz o teste do Google."""
    _checar_painel(request)
    if testar:
        global _CEP_TESTE
        google_diag.testar(forcar=True)
        _CEP_TESTE = ()
        _VISTA_TESTE.clear()
    cores = {"ok": ("#1a7f37", "OK"), "atencao": ("#b58100", "Atenção"), "erro": ("#c62828", "Problema"), "desligado": ("#888", "Desligado")}
    linhas = "".join(
        f"<tr><td><b>{p}</b></td><td><span style='color:#fff;background:{cores[c][0]};border-radius:10px;padding:2px 8px;font-size:12px'>"
        f"{cores[c][1]}</span></td><td>{s}</td><td><small>{f}</small></td></tr>" for p, c, s, f in _itens_status())
    return _pagina("Status do agente", f"<p><small>Atualizado {_hora_brt()} (horário de Brasília). Recarregue a página para atualizar.</small></p>"
                   f"<table><tr><th>Peça</th><th></th><th>Situação</th><th>O que fazer</th></tr>{linhas}</table>"
                   "<p><small>Detalhes técnicos: <a href='/diagnostico'>/diagnostico</a> · <a href='/saude'>/saude</a> · "
                   "<a href='/conversas'>conversas</a> · <a href='/volume'>volume</a> · <a href='/fichas'>fichas</a> · <a href='/pos-servico'>pós-serviço</a> · <a href='/contratos'>contratos</a> · <a href='/radar'>radar</a> · <a href='/instagram'>instagram</a> · "
                   "<a href='/rota'>rota e chegada</a></small></p>")


@app.get("/rota", response_class=HTMLResponse)
def rota(request: Request, origem: str = "", destino: str = "") -> HTMLResponse:
    """Para a equipe: tempo e tarifa de onibus, carro com transito e previsao de chegada (senha do painel)."""
    _checar_painel(request)
    import mapas
    form = (f"<form><p>De onde sai (endereço da profissional):<br><input name='origem' size='60' value='{html.escape(origem)}'></p>"
            f"<p>Para onde vai (endereço do cliente):<br><input name='destino' size='60' value='{html.escape(destino)}'></p>"
            "<p><button>Calcular</button></p></form>")
    if not (origem and destino):
        return _pagina("Rota e chegada", form)
    r = mapas.resumo_rota(origem, destino)
    if r.get("erro"):
        return _pagina("Rota e chegada", form + f"<p>{html.escape(r['erro'])}</p>")
    linhas = []
    if "onibus_min" in r:
        linhas.append(f"<tr><td><b>Ônibus</b></td><td>{r['onibus_min']} min · chega ~{r['onibus_chegada']}"
                      f"{' · passagem ' + html.escape(r['onibus_tarifa']) if r.get('onibus_tarifa') else ''}"
                      f"<br><small>{html.escape(r.get('onibus_rota', ''))}</small></td></tr>")
    else:
        linhas.append(f"<tr><td><b>Ônibus</b></td><td>{html.escape(r.get('onibus_erro', 'sem rota'))}</td></tr>")
    if "carro_min" in r:
        linhas.append(f"<tr><td><b>Carro/app</b></td><td>{r['carro_min']} min agora ({r['carro_sem_transito_min']} sem trânsito)"
                      f" · {r['distancia_km']} km · chega ~{r['carro_chegada']}</td></tr>")
    return _pagina("Rota e chegada", form + "<table>" + "".join(linhas) + "</table>"
                   "<p><small>Previsões a partir de agora (horário de Brasília). Uso interno: não repasse o endereço da profissional ao cliente.</small></p>")


# ---------------------------------------------------------------- Instagram (API oficial do Meta, so leitura)
def _checar_painel_ou_bearer(request: Request) -> None:
    """Navegador: usuario e senha (PAINEL_SENHA). Rotinas: Authorization: Bearer <PAINEL_SENHA>."""
    auth = request.headers.get("authorization", "")
    if PAINEL_SENHA and auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip(), PAINEL_SENHA):
        return
    _checar_painel(request)


@app.get("/instagram/painel")
def instagram_painel(request: Request, dias: int = 60) -> dict:
    """As 5 tabelas do Instagram do painel de inteligencia (mesmas colunas do Windsor). Para a rotina da manha."""
    _checar_painel_ou_bearer(request)
    if not instagram.ligado():
        raise HTTPException(status_code=503, detail="instagram desligado")
    return instagram.painel(dias=max(1, min(dias, 400)))


@app.get("/instagram/dados")
def instagram_dados(request: Request, dias: int = 30, conta: str = "", atualizar: str = "") -> dict:
    """JSON para as rotinas (posts, comentarios com respostas, metricas por dia, publico). ?atualizar=1 coleta antes."""
    _checar_painel_ou_bearer(request)
    if not instagram.ligado():
        raise HTTPException(status_code=503, detail="instagram desligado (falta IG_TOKEN_* ou DATABASE_URL)")
    if conta and conta not in instagram.CONTAS:
        raise HTTPException(status_code=400, detail="conta: contagem ou bh")
    if atualizar:
        instagram.coletar()
    return instagram.dados(dias=max(1, min(dias, 400)), conta=conta)


@app.get("/instagram/pendentes")
def instagram_pendentes(atualizar: str = "", dias: int = 30) -> dict:
    """Sem senha de proposito: so comentarios publicos ainda sem resposta (para a rotina das 21h57)."""
    if not instagram.ligado():
        raise HTTPException(status_code=503, detail="instagram desligado")
    return instagram.pendentes(atualizar=atualizar in ("1", "sim", "true"), dias=dias)


@app.post("/instagram/responder")
async def instagram_responder(request: Request) -> dict:
    """Unica escrita do Instagram: responde UM comentario. Senha do painel (Bearer). Corpo JSON:
    {"conta": "contagem"|"bh", "comentario_id": "...", "mensagem": "..."}"""
    _checar_painel_ou_bearer(request)
    if not instagram.ligado():
        raise HTTPException(status_code=503, detail="instagram desligado")
    try:
        corpo = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="corpo JSON invalido")
    try:
        return instagram.responder(str(corpo.get("conta") or ""), str(corpo.get("comentario_id") or ""),
                                   str(corpo.get("mensagem") or ""))
    except instagram.RespostaRecusada as e:
        raise HTTPException(status_code=409, detail=str(e))
    except instagram.ErroMeta as e:
        raise HTTPException(status_code=502, detail=f"Meta recusou: {e}")


@app.post("/instagram/republicar")
async def instagram_republicar(request: Request) -> dict:
    """Copia um post (padrao de Contagem) para outra conta. Senha do painel (Bearer). JSON:
    {"origem_id": "...", "destino": "bh", "legenda": "...", "origem": "contagem"}"""
    _checar_painel_ou_bearer(request)
    if not instagram.ligado():
        raise HTTPException(status_code=503, detail="instagram desligado")
    try:
        corpo = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="corpo JSON invalido")
    try:
        return await asyncio.to_thread(instagram.republicar, str(corpo.get("origem_id") or ""),
                                       str(corpo.get("destino") or "bh"), str(corpo.get("legenda") or ""),
                                       str(corpo.get("origem") or "contagem"), base_url=_url_publica(request))
    except instagram.RespostaRecusada as e:
        raise HTTPException(status_code=409, detail=str(e))
    except instagram.ErroMeta as e:
        raise HTTPException(status_code=502, detail=f"Meta recusou: {e}")


@app.post("/instagram/publicar")
async def instagram_publicar(request: Request) -> dict:
    """Publica um post novo da agenda. Senha do painel (Bearer). JSON:
    {"chave": "2026-12-20-natal", "conta": "contagem", "legenda": "...", "midias": [{"tipo": "image/jpeg", "base64": "..."}]}"""
    _checar_painel_ou_bearer(request)
    if not instagram.ligado():
        raise HTTPException(status_code=503, detail="instagram desligado")
    try:
        corpo = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="corpo JSON invalido")
    try:
        return await asyncio.to_thread(instagram.publicar_novo, str(corpo.get("chave") or ""),
                                       str(corpo.get("conta") or ""), str(corpo.get("legenda") or ""),
                                       list(corpo.get("midias") or []), base_url=_url_publica(request))
    except instagram.RespostaRecusada as e:
        raise HTTPException(status_code=409, detail=str(e))
    except instagram.ErroMeta as e:
        raise HTTPException(status_code=502, detail=f"Meta recusou: {e}")


@app.get("/instagram/agendados")
def instagram_agendados(request: Request) -> dict:
    _checar_painel_ou_bearer(request)
    return {"agendados": instagram.agendados()}


@app.post("/instagram/agenda")
async def instagram_agenda_guardar(request: Request) -> dict:
    """Guarda um post na agenda. JSON {chave, conta, dia: AAAA-MM-DD, legenda, titulo, midias[{tipo, base64}]}."""
    _checar_painel_ou_bearer(request)
    try:
        c = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="corpo JSON invalido")
    try:
        return await asyncio.to_thread(instagram.agenda_guardar, str(c.get("chave") or ""), str(c.get("conta") or ""),
                                       str(c.get("dia") or ""), str(c.get("legenda") or ""),
                                       list(c.get("midias") or []), str(c.get("titulo") or ""),
                                       str(c.get("formato") or "feed"))
    except instagram.RespostaRecusada as e:
        raise HTTPException(status_code=409, detail=str(e))


@app.get("/instagram/agenda")
def instagram_agenda(request: Request) -> dict:
    _checar_painel_ou_bearer(request)
    return {"agenda": instagram.agenda_listar()}


@app.post("/instagram/agenda/executar")
async def instagram_agenda_executar(request: Request) -> dict:
    """Publica o post do dia (1 por chamada). A rotina diaria chama isto."""
    _checar_painel_ou_bearer(request)
    if not instagram.ligado():
        raise HTTPException(status_code=503, detail="instagram desligado")
    try:
        return await asyncio.to_thread(instagram.agenda_executar, "", _url_publica(request))
    except instagram.RespostaRecusada as e:
        raise HTTPException(status_code=409, detail=str(e))
    except instagram.ErroMeta as e:
        raise HTTPException(status_code=502, detail=f"Meta recusou: {e}")


@app.get("/ig-midia/{chave}")
def ig_midia(chave: str):
    """Copia temporaria (1 h) de uma midia que o Meta vai baixar para publicar no outro Instagram."""
    from fastapi.responses import Response
    item = instagram.MIDIA_TEMP.get(chave)
    if not item or item[2] < time.time():
        raise HTTPException(status_code=404)
    return Response(content=item[0], media_type=item[1])


@app.get("/instagram/republicados")
def instagram_republicados(request: Request, destino: str = "bh") -> dict:
    _checar_painel_ou_bearer(request)
    return {"republicados": instagram.republicados(destino)}


@app.post("/instagram/coletar")
def instagram_coletar(request: Request):
    from fastapi.responses import RedirectResponse
    _checar_painel_ou_bearer(request)
    if instagram.ligado():
        instagram.coletar()
    return RedirectResponse("/instagram", status_code=303)


@app.get("/instagram", response_class=HTMLResponse)
def instagram_pagina(request: Request) -> HTMLResponse:
    _checar_painel(request)
    cor, sit, faz = instagram.resumo_status()
    topo = (f"<p>{html.escape(sit).replace('&lt;br&gt;', '<br>')}</p>" + (f"<p><b>O que fazer:</b> {html.escape(faz)}</p>" if faz else "")
            + "<form method=post action='/instagram/coletar'><button>Coletar agora</button></form>")
    if not instagram.ligado():
        return _pagina("Instagram", topo)
    try:
        d = instagram.dados(dias=30)
    except Exception as e:  # noqa: BLE001
        return _pagina("Instagram", topo + f"<p>Não consegui ler o banco ({html.escape(type(e).__name__)}).</p>")
    pend = [c for c in d["comentarios"] if not c["pai_id"] and not c["nosso"] and not c["respondido"]]
    posts = "".join(
        f"<tr><td>{html.escape(instagram.NOME_CONTA.get(p['conta'], p['conta']))}</td><td>{html.escape(_brt(p['publicado_em']))}</td>"
        f"<td><a href='{html.escape(p['link'] or '')}' target=_blank rel=noreferrer>{html.escape((p['legenda'] or '(sem legenda)')[:80])}</a></td>"
        f"<td>{p['curtidas'] or 0}</td><td>{p['comentarios'] or 0}</td><td>{(p['metricas'] or {}).get('reach', '-')}</td>"
        f"<td>{(p['metricas'] or {}).get('views', '-')}</td></tr>" for p in d["posts"][:30])
    dias = "".join(
        f"<tr><td>{html.escape(instagram.NOME_CONTA.get(x['conta'], x['conta']))}</td><td>{x['dia'][8:10]}/{x['dia'][5:7]}</td>"
        f"<td>{x['metricas'].get('reach', '-')}</td><td>{x['metricas'].get('views', '-')}</td>"
        f"<td>{x['metricas'].get('total_interactions', '-')}</td><td>{x['metricas'].get('novos_seguidores', '-')}</td></tr>"
        for x in d["por_dia"][:28])
    corpo = (topo + f"<h3>Comentários sem resposta nossa (30 dias): {len(pend)}</h3>"
             + f"<h3>Posts (30 dias)</h3><table><tr><th>Conta</th><th>Quando</th><th>Post</th><th>Curtidas</th><th>Coment.</th><th>Alcance</th><th>Visualiz.</th></tr>{posts}</table>"
             + f"<h3>Por dia</h3><table><tr><th>Conta</th><th>Dia</th><th>Alcance</th><th>Visualiz.</th><th>Interações</th><th>Novos seguidores</th></tr>{dias}</table>"
             + "<p><small>Só leitura: nada aqui publica ou responde no Instagram. Dados para as rotinas em /instagram/dados (JSON).</small></p>")
    return _pagina("Instagram", corpo)
