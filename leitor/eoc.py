"""Marcacao do check E.O.C pela Mari (De 14/12): o cliente confirmou a mensagem de agenda da equipe.

So atendimento de hoje a +10 dias (o citado na mensagem de confirmacao da equipe), so pela O.S. que o agente achou pelo telefone, um de cada vez,
no maximo EOC_MAX_DIA por dia. Roda em 2o plano (leva ~1 min); o resultado fica em RECENTES (sem nomes)."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("leitor.eoc")
BRT = timezone(timedelta(hours=-3))
_LOCK = threading.Lock()
RECENTES: list[dict] = []          # [{os, data, estado, detalhe, em}] mais novo primeiro
_PEDIDOS: dict[str, dict] = {}     # os -> ultimo registro
_POR_DIA: dict[str, int] = {}


def _max_dia() -> int:
    try:
        return int(os.environ.get("EOC_MAX_DIA", "40"))
    except ValueError:
        return 40


def validar(os_codigo: str, data_iso: str, agora: datetime | None = None) -> str:
    """'' se pode marcar; senao o motivo."""
    agora = agora or datetime.now(BRT)
    if not re.fullmatch(r"\d{3,9}", os_codigo or ""):
        return "O.S. invalida"
    try:
        dia = datetime.fromisoformat((data_iso or "")[:10]).date()
    except ValueError:
        return "data invalida"
    # De 14/12: a equipe confirma ate 1 semana antes; o atendimento e o citado na mensagem (hoje a +10 dias)
    if os.environ.get("EOC_QUALQUER_DIA", "0") != "1" and not (agora.date() <= dia <= agora.date() + timedelta(days=10)):
        return "data fora da janela (hoje a +10 dias)"
    ant = _PEDIDOS.get(os_codigo)
    if ant and ant.get("estado") in ("marcando", "marcado", "ja estava marcado"):
        return "ja pedido: " + ant["estado"]
    if _POR_DIA.get(agora.date().isoformat(), 0) >= _max_dia():
        return "limite do dia atingido (EOC_MAX_DIA)"
    return ""


def _registrar(os_codigo: str, data_iso: str, estado: str, detalhe: str = "") -> dict:
    reg = {"os": os_codigo, "data": data_iso[:10], "estado": estado, "detalhe": detalhe[:160],
           "em": datetime.now(BRT).isoformat(timespec="seconds")}
    _PEDIDOS[os_codigo] = reg
    RECENTES[:] = [r for r in RECENTES if r["os"] != os_codigo][:19]
    RECENTES.insert(0, reg)
    return reg


def classificar(r: dict) -> str:
    res = str(r.get("resultado") or "")
    if res == "marcado":
        return "marcado"
    if res.startswith("o check ja estava marcado"):
        return "ja estava marcado"
    return "falhou"


def _rodar(os_codigo: str, data_iso: str, cliente: str, marcar) -> None:
    with _LOCK:  # um navegador de cada vez
        try:
            d = datetime.fromisoformat(data_iso[:10]).date()
            r = marcar(cliente, True, os_codigo, d.strftime("%d/%m/%Y"))
            estado = classificar(r)
            _registrar(os_codigo, data_iso, estado, "" if estado != "falhou" else str(r.get("resultado") or ""))
        except Exception as e:  # noqa: BLE001
            log.exception("eoc: falha")
            _registrar(os_codigo, data_iso, "falhou", type(e).__name__)


def pedir(os_codigo: str, data_iso: str, cliente: str, marcar=None) -> dict:
    os_codigo = (os_codigo or "").strip()
    motivo = validar(os_codigo, data_iso)
    if motivo:
        return {"ok": motivo.startswith("ja pedido"), "estado": motivo}
    if marcar is None:
        from conexao import testar_eoc as marcar
    hoje = datetime.now(BRT).date().isoformat()
    _POR_DIA[hoje] = _POR_DIA.get(hoje, 0) + 1
    _registrar(os_codigo, data_iso, "marcando")
    threading.Thread(target=_rodar, args=(os_codigo, data_iso, cliente or "", marcar), daemon=True).start()
    return {"ok": True, "estado": "marcando"}
