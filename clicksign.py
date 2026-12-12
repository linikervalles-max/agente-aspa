"""Contratos e propostas para assinatura na Clicksign (API v3), pedido da De 11/12.

A equipe preenche os campos no painel /contratos, escolhe o modelo cadastrado na Clicksign e o(s)
signatario(s). Nada e enviado sem o clique em "Enviar para assinatura" (rascunho antes).
Guardamos so: modelo, primeiro nome do signatario, id do envelope e status. Os dados preenchidos
(CPF, endereco, valores) vao direto para a Clicksign e nao ficam no nosso banco.

Variaveis no Railway:
- CLICKSIGN_TOKEN: access token (Clicksign > Configuracoes > API). Sem ele, tudo desligado.
- CLICKSIGN_AMBIENTE: sandbox | producao (padrao sandbox).
- CLICKSIGN_MODELOS (opcional): JSON {"Nome": {"key": "<uuid>", "campos": [...]}}. Sem ela, os modelos
  vem da propria Clicksign (GET /templates) e os campos sao lidos do .docx do modelo ({{campo}}).
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import time
import zipfile
from typing import Any

import httpx

log = logging.getLogger("clicksign")
TEMPO_S = 20.0
TIPO = "application/vnd.api+json"


class ErroClicksign(Exception):
    pass


def ligado() -> bool:
    return bool(os.environ.get("CLICKSIGN_TOKEN"))


def base() -> str:
    amb = os.environ.get("CLICKSIGN_AMBIENTE", "sandbox").lower()
    return ("https://app.clicksign.com" if amb.startswith("prod") else "https://sandbox.clicksign.com") + "/api/v3"


_CACHE_MODELOS: dict[str, Any] = {}


def campos_do_docx(conteudo: bytes) -> list[str]:
    """Variaveis {{campo}} do .docx (o Word pode quebrar a chave em pedacos: junta o texto antes)."""
    try:
        with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
            xml = " ".join(z.read(n).decode("utf-8", "ignore") for n in z.namelist()
                           if n.startswith("word/") and n.endswith(".xml"))
    except Exception:
        return []
    texto = re.sub(r"<[^>]+>", "", xml)
    vistos: list[str] = []
    for m in re.finditer(r"\{\{\s*([^{}~#/]+?)\s*\}\}", texto):
        c = m.group(1).strip()
        if c and c not in vistos and len(c) <= 60:
            vistos.append(c)
    return vistos


DIAG: dict[str, Any] = {}  # ultimo resultado da listagem, para o painel mostrar o motivo


def _campos_do_modelo(t: dict, http=None) -> list[str]:
    url = ((t.get("links") or {}).get("files") or {}).get("original")
    if not url:
        return []
    try:
        return campos_do_docx((http or httpx).get(url, timeout=TEMPO_S).content)
    except Exception:
        log.warning("clicksign: nao li o arquivo do modelo")
        return []


def _modelos_da_conta(http=None, recarregar: bool = False) -> dict[str, dict]:
    """Modelos cadastrados na Clicksign (GET /templates), com os campos lidos do arquivo. Guarda 10 min
    (lista vazia ou erro nao ficam guardados)."""
    if not recarregar and _CACHE_MODELOS.get("t", 0) > time.time() - 600:
        return _CACHE_MODELOS["m"]
    out: dict[str, dict] = {}
    try:
        corpo = _req("GET", "/templates", None, http)
        itens = (corpo.get("data") or [])[:50]
        for t in itens:
            nome = re.sub(r"\.docx?$", "", str((t.get("attributes") or {}).get("name") or t.get("id")))
            out[nome] = {"key": t.get("id"), "campos": _campos_do_modelo(t, http)}
        DIAG.update(erro="", encontrados=len(itens), quando=time.time())
    except Exception as e:  # noqa: BLE001
        log.warning("clicksign: nao listei os modelos: %s", e)
        DIAG.update(erro=str(e)[:300], encontrados=None, quando=time.time())
        return _CACHE_MODELOS.get("m") or {}
    if out:
        _CACHE_MODELOS.update(t=time.time(), m=out)
    return out


def modelo_pela_chave(chave: str, http=None) -> dict[str, Any]:
    """Confere a chave na Clicksign (GET /templates/{chave}) e le os campos. Erro vira ErroClicksign."""
    t = (_req("GET", f"/templates/{chave.strip().lower()}", None, http).get("data") or {})
    nome = re.sub(r"\.docx?$", "", str((t.get("attributes") or {}).get("name") or ""))
    return {"key": t.get("id") or chave.strip().lower(), "nome": nome, "campos": _campos_do_modelo(t, http)}


def modelos(http=None, recarregar: bool = False, extras: dict[str, dict] | None = None) -> dict[str, dict]:
    """Modelos da conta + os adicionados pela chave no painel (extras) + CLICKSIGN_MODELOS (prioridade)."""
    fixos: dict[str, dict] = {}
    try:
        m = json.loads(os.environ.get("CLICKSIGN_MODELOS", "") or "{}")
        fixos = {str(k): v for k, v in m.items() if isinstance(v, dict) and v.get("key")}
    except ValueError:
        log.warning("CLICKSIGN_MODELOS nao e um JSON valido")
    conta = _modelos_da_conta(http, recarregar) if ligado() else {}
    return {**conta, **(extras or {}), **fixos}


def _req(metodo: str, caminho: str, corpo: dict | None = None, http=None) -> dict:
    http = http or httpx
    r = http.request(metodo, base() + caminho, timeout=TEMPO_S, json=corpo, headers={
        "Authorization": os.environ.get("CLICKSIGN_TOKEN", ""), "Content-Type": TIPO, "Accept": TIPO})
    if r.status_code >= 400:
        try:
            detalhe = "; ".join(str(e.get("detail") or e.get("title") or e) for e in r.json().get("errors", []))
        except Exception:
            detalhe = r.text[:200]
        raise ErroClicksign(f"{metodo} {caminho.split('/')[-1] or caminho}: HTTP {r.status_code} {detalhe}"[:400])
    return r.json() if r.content else {}


def _so_digitos(t: Any) -> str:
    return "".join(c for c in str(t or "") if c.isdigit())


def criar_envelope(nome: str, modelo_key: str, dados: dict[str, str], signatarios: list[dict],
                   arquivo: str = "documento.docx", http=None) -> dict:
    """Cria envelope + documento do modelo + signatarios + requisitos. Fica em RASCUNHO (nao envia)."""
    return criar_envelope_pacote(nome, [{"key": modelo_key, "arquivo": arquivo, "dados": dados}], signatarios, http)


def criar_envelope_pacote(nome: str, documentos: list[dict], signatarios: list[dict], http=None) -> dict:
    """Pacote de assinatura: varios modelos no MESMO envelope (ex.: contrato + termos da prestadora).
    documentos = [{"key", "arquivo", "dados"}]. signatario "via": email | whatsapp | link (link = a Clicksign
    nao avisa; nos mandamos o link de assinatura pelo WhatsApp do agente). Fica em RASCUNHO."""
    env = _req("POST", "/envelopes", {"data": {"type": "envelopes", "attributes": {"name": nome[:120]}}}, http)
    env_id = env["data"]["id"]
    doc_ids = []
    for d in documentos:
        arq = d.get("arquivo") or "documento.docx"
        doc = _req("POST", f"/envelopes/{env_id}/documents", {"data": {"type": "documents", "attributes": {
            "filename": arq if arq.endswith((".doc", ".docx")) else arq + ".docx",
            "template": {"key": str(d["key"]).strip().lower(), "data": d.get("dados") or {}}}}}, http)
        doc_ids.append(doc["data"]["id"])
    sig_ids = []
    for s in signatarios:
        via = s.get("via") or ("whatsapp" if s.get("telefone") else "email")
        pedido = "none" if via == "link" else via
        attrs: dict[str, Any] = {"name": s["nome"].strip(), "has_documentation": False,
                                 "communicate_events": {"signature_request": pedido,
                                                        "signature_reminder": "email" if s.get("email") and via != "link" else "none",
                                                        "document_signed": "email" if s.get("email") else via}}
        if s.get("email"):
            attrs["email"] = s["email"].strip()
        if s.get("telefone"):
            attrs["phone_number"] = _so_digitos(s["telefone"])[-11:]
        sig = _req("POST", f"/envelopes/{env_id}/signers", {"data": {"type": "signers", "attributes": attrs}}, http)
        sig_id = sig["data"]["id"]
        sig_ids.append(sig_id)
        for doc_id in doc_ids:
            rel = {"document": {"data": {"type": "documents", "id": doc_id}},
                   "signer": {"data": {"type": "signers", "id": sig_id}}}
            _req("POST", f"/envelopes/{env_id}/requirements", {"data": {"type": "requirements", "attributes": {
                "action": "agree", "role": s.get("papel") or "sign"}, "relationships": rel}}, http)
            _req("POST", f"/envelopes/{env_id}/requirements", {"data": {"type": "requirements", "attributes": {
                "action": "provide_evidence", "auth": "whatsapp" if via == "whatsapp" else "email"},
                "relationships": rel}}, http)
    return {"envelope_id": env_id, "documento_id": doc_ids[0] if doc_ids else "", "documentos": doc_ids,
            "signatarios": sig_ids}


def enviar(envelope_id: str, mensagem: str = "", http=None, notificar: bool = True) -> None:
    """Ativa o envelope e (se notificar) pede a Clicksign avisar os signatarios. notificar=False: modo link,
    o link vai pelo nosso WhatsApp."""
    _req("PATCH", f"/envelopes/{envelope_id}", {"data": {"id": envelope_id, "type": "envelopes",
                                                         "attributes": {"status": "running"}}}, http)
    if not notificar:
        return
    corpo: dict[str, Any] = {"data": {"type": "notifications"}}
    if mensagem:
        corpo["data"]["attributes"] = {"message": mensagem[:500]}
    _req("POST", f"/envelopes/{envelope_id}/notifications", corpo, http)


def status(envelope_id: str, http=None) -> str:
    env = _req("GET", f"/envelopes/{envelope_id}", None, http)
    return str(((env.get("data") or {}).get("attributes") or {}).get("status") or "")


ROTULOS = {"draft": "rascunho", "running": "aguardando assinatura", "closed": "assinado",
           "canceled": "cancelado", "cancelled": "cancelado", "expired": "vencido"}
