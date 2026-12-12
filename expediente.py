"""Horario comercial da equipe (De 12/12): fora dele a Mari segue atendendo, mas deixa claro que a equipe
avalia no primeiro horario do proximo dia util, para o cliente nao achar que ja esta resolvido.
AGENTE_EXPEDIENTE="8-18" (seg-sex). Feriados nacionais e de BH/Contagem e os dias fechados contam."""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone

import feriados

BRT = timezone(timedelta(hours=-3))
DIAS = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]
FECHADO = {(12, 24), (12, 25), (12, 31), (1, 1)}
MENCIONOU = re.compile(r"(pr[oó]ximo|primeiro) (dia )?[uú]til|hor[aá]rio comercial|fora do (hor[aá]rio|expediente)|"
                       r"amanh[aã] (cedo|de manh[aã])|segunda[- ]feira|na segunda", re.IGNORECASE)


def _horas() -> tuple[int, int]:
    m = re.match(r"\s*(\d{1,2})\s*-\s*(\d{1,2})", os.environ.get("AGENTE_EXPEDIENTE", "8-18"))
    return (int(m.group(1)), int(m.group(2))) if m else (8, 18)


def dia_util(d: date, cidade: str = "Belo Horizonte", buscar=None) -> bool:
    if d.weekday() >= 5 or (d.month, d.day) in FECHADO:
        return False
    try:
        return not feriados.e_feriado(d, cidade, buscar)
    except Exception:
        return True


def proximo_horario(agora: datetime | None = None, cidade: str = "Belo Horizonte", buscar=None) -> datetime | None:
    """None se estamos no expediente; senao o inicio do proximo expediente."""
    agora = (agora or datetime.now(BRT)).astimezone(BRT)
    ini, fim = _horas()
    if dia_util(agora.date(), cidade, buscar) and ini <= agora.hour < fim:
        return None
    d = agora.date() if agora.hour < ini else agora.date() + timedelta(days=1)
    while not dia_util(d, cidade, buscar):
        d += timedelta(days=1)
    return datetime(d.year, d.month, d.day, ini, tzinfo=BRT)


def quando(prox: datetime, agora: datetime | None = None) -> str:
    agora = (agora or datetime.now(BRT)).astimezone(BRT)
    if prox.date() == agora.date():
        dia = "hoje"
    elif prox.date() == agora.date() + timedelta(days=1):
        dia = "amanhã"
    else:
        dia = f"{DIAS[prox.weekday()]} ({prox:%d/%m})"
    return f"{dia}, a partir das {prox.hour}h"


def texto_para_o_modelo(prox: datetime | None, agora: datetime | None = None) -> str:
    if not prox:
        return ""
    return ("FORA DO HORÁRIO COMERCIAL agora (equipe atende de segunda a sexta, " + "%dh às %dh" % _horas() + "). Converse "
            "normalmente até o fim, sem interromper nem mencionar o horário no meio da conversa. SÓ no fechamento (quando o "
            "cliente confirma ou fica algo para a equipe confirmar), diga numa frase curta que, por ser fora do horário "
            f"comercial, nossa equipe de relacionamento com o cliente avalia e se posiciona aqui neste mesmo chat {quando(prox, agora)}. "
            "Diga sempre 'nossa equipe de relacionamento com o cliente', nunca só 'a equipe'. Nunca dê a entender que já está confirmado.")


def aviso(prox: datetime, agora: datetime | None = None) -> str:
    return (f"Como estamos fora do horário comercial, nossa equipe de relacionamento com o cliente avalia e se posiciona "
            f"aqui neste mesmo chat {quando(prox, agora)}.")
