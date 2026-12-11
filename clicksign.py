"""Contratos e propostas para assinatura na Clicksign (API v3), pedido da De 11/12.

A equipe preenche os campos no painel /contratos, escolhe o modelo cadastrado na Clicksign e o(s)
signatario(s). Nada e enviado sem o clique em "Enviar para assinatura" (rascunho antes).
Guardamos so: modelo, primeiro nome do signatario, id do envelope e status. Os dados preenchidos
(CPF, endereco, valores) vao direto para a Clicksign e nao ficam no nosso banco.

Variaveis no Railway:
- CLICKSIGN_TOKEN: access token (Clicksign > Configuracoes > API). Sem ele, tudo desligado.
- CLICKSIGN_AMBIENTE: sandbox | producao (padrao sandbox).
- CLICKSIGN_MODELOS: JSON {"Nome do modelo": {"key": "<uuid do modelo>", "campos": ["campo1", ...]}}.
  Os campos sao as variaveis {{campo}} do modelo na Clicksign.
"""

from __future__ import annotations

import json
import logging
import os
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


def modelos() -> dict[str, dict]:
    try:
        m = json.loads(os.environ.get("CLICKSIGN_MODELOS", "") or "{}")
        return {str(k): v for k, v in m.items() if isinstance(v, dict) and v.get("key")}
    except ValueError:
        log.warning("CLICKSIGN_MODELOS nao e um JSON valido")
        return {}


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
    env = _req("POST", "/envelopes", {"data": {"type": "envelopes", "attributes": {"name": nome[:120]}}}, http)
    env_id = env["data"]["id"]
    doc = _req("POST", f"/envelopes/{env_id}/documents", {"data": {"type": "documents", "attributes": {
        "filename": arquivo if arquivo.endswith((".doc", ".docx")) else arquivo + ".docx",
        "template": {"key": modelo_key, "data": dados}}}}, http)
    doc_id = doc["data"]["id"]
    for s in signatarios:
        via = s.get("via") or ("whatsapp" if s.get("telefone") else "email")
        attrs: dict[str, Any] = {"name": s["nome"].strip(), "has_documentation": False,
                                 "communicate_events": {"signature_request": via, "signature_reminder": "email"
                                                        if s.get("email") else "none", "document_signed": "email"
                                                        if s.get("email") else via}}
        if s.get("email"):
            attrs["email"] = s["email"].strip()
        if s.get("telefone"):
            attrs["phone_number"] = _so_digitos(s["telefone"])[-11:]
        sig = _req("POST", f"/envelopes/{env_id}/signers", {"data": {"type": "signers", "attributes": attrs}}, http)
        sig_id = sig["data"]["id"]
        rel = {"document": {"data": {"type": "documents", "id": doc_id}},
               "signer": {"data": {"type": "signers", "id": sig_id}}}
        _req("POST", f"/envelopes/{env_id}/requirements", {"data": {"type": "requirements", "attributes": {
            "action": "agree", "role": s.get("papel") or "sign"}, "relationships": rel}}, http)
        _req("POST", f"/envelopes/{env_id}/requirements", {"data": {"type": "requirements", "attributes": {
            "action": "provide_evidence", "auth": "whatsapp" if via == "whatsapp" else "email"},
            "relationships": rel}}, http)
    return {"envelope_id": env_id, "documento_id": doc_id}


def enviar(envelope_id: str, mensagem: str = "", http=None) -> None:
    """Ativa o envelope e notifica os signatarios (so depois do clique da equipe)."""
    _req("PATCH", f"/envelopes/{envelope_id}", {"data": {"id": envelope_id, "type": "envelopes",
                                                         "attributes": {"status": "running"}}}, http)
    corpo: dict[str, Any] = {"data": {"type": "notifications"}}
    if mensagem:
        corpo["data"]["attributes"] = {"message": mensagem[:500]}
    _req("POST", f"/envelopes/{envelope_id}/notifications", corpo, http)


def status(envelope_id: str, http=None) -> str:
    env = _req("GET", f"/envelopes/{envelope_id}", None, http)
    return str(((env.get("data") or {}).get("attributes") or {}).get("status") or "")


ROTULOS = {"draft": "rascunho", "running": "aguardando assinatura", "closed": "assinado",
           "canceled": "cancelado", "cancelled": "cancelado", "expired": "vencido"}
