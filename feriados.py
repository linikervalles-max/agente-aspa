"""Feriados nacionais (BrasilAPI, sem chave) e municipais de Belo Horizonte e Contagem.

O agente recebe os feriados dos proximos 60 dias da cidade do cliente, para tratar esses dias como
atendimento especial (regra do documento de contexto) e nao consultar vaga neles.
Municipais (fonte: portaria TJMG/CGJ 1798/2026 e PBH), calculados pela Pascoa:
- BH: Sexta-feira Santa, Corpus Christi, 15/08 Assuncao de Nossa Senhora, 08/12 Imaculada Conceicao.
- Contagem: Jubileu de Nossa Senhora das Dores (sexta antes do Domingo de Ramos), Sexta-feira Santa, Corpus Christi.
AGENTE_FERIADOS_EXTRA="2027-03-01 Nome; 2027-05-02 Outro" acrescenta datas. AGENTE_FERIADOS=0 desliga.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, timedelta

import httpx

log = logging.getLogger("feriados")
TEMPO_S = float(os.environ.get("AGENTE_TEMPO_FERIADOS_S", "3"))
_CACHE: dict[int, tuple[float, dict[date, str]]] = {}
_TRAVA = threading.Lock()
DIAS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]


def ligado() -> bool:
    return os.environ.get("AGENTE_FERIADOS", "1") == "1"


def pascoa(ano: int) -> date:
    a, b, c = ano % 19, ano // 100, ano % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    mes = (h + l_ - 7 * m + 114) // 31
    dia = (h + l_ - 7 * m + 114) % 31 + 1
    return date(ano, mes, dia)


def nacionais_fixos(ano: int) -> dict[date, str]:
    p = pascoa(ano)
    base = {(1, 1): "Confraternização Universal", (4, 21): "Tiradentes", (5, 1): "Dia do Trabalho",
            (9, 7): "Independência", (10, 12): "Nossa Senhora Aparecida", (11, 2): "Finados",
            (11, 15): "Proclamação da República", (11, 20): "Consciência Negra", (12, 25): "Natal"}
    out = {date(ano, m, d): n for (m, d), n in base.items()}
    out[p - timedelta(days=2)] = "Sexta-feira Santa"
    return out


def municipais(ano: int, cidade: str) -> dict[date, str]:
    p = pascoa(ano)
    corpus = p + timedelta(days=60)
    if "contagem" in (cidade or "").lower():
        return {p - timedelta(days=9): "Jubileu de Nossa Senhora das Dores (Contagem)",
                p - timedelta(days=2): "Sexta-feira Santa", corpus: "Corpus Christi (Contagem)"}
    return {p - timedelta(days=2): "Sexta-feira Santa", corpus: "Corpus Christi (BH)",
            date(ano, 8, 15): "Assunção de Nossa Senhora (BH)", date(ano, 12, 8): "Imaculada Conceição (BH)"}


def _buscar(ano: int) -> list[dict]:
    r = httpx.get(f"https://brasilapi.com.br/api/feriados/v1/{ano}", timeout=TEMPO_S)
    r.raise_for_status()
    return r.json()


def _nacionais(ano: int, buscar=None) -> dict[date, str]:
    with _TRAVA:
        g = _CACHE.get(ano)
        if g and time.time() - g[0] < 86400:
            return g[1]
    out = nacionais_fixos(ano)
    buscar = buscar or _buscar
    try:
        for f in buscar(ano):
            if (f.get("type") or "national") == "national" and f.get("date"):
                out[date.fromisoformat(f["date"])] = f.get("name") or "Feriado nacional"
    except Exception:
        log.warning("BrasilAPI de feriados indisponivel; usando a lista fixa")
    with _TRAVA:
        _CACHE[ano] = (time.time(), out)
    return out


def _extras() -> dict[date, str]:
    out = {}
    for parte in os.environ.get("AGENTE_FERIADOS_EXTRA", "").split(";"):
        p = parte.strip().split(" ", 1)
        try:
            out[date.fromisoformat(p[0])] = p[1].strip() if len(p) > 1 else "Feriado"
        except (ValueError, IndexError):
            continue
    return out


def do_periodo(cidade: str, inicio: date, dias: int = 60, buscar=None) -> dict[date, str]:
    fim = inicio + timedelta(days=dias)
    tudo: dict[date, str] = {}
    for ano in {inicio.year, fim.year}:
        tudo.update(_nacionais(ano, buscar))
        tudo.update(municipais(ano, cidade))
    tudo.update(_extras())
    return {d: n for d, n in sorted(tudo.items()) if inicio <= d <= fim}


def e_feriado(d: date, cidade: str, buscar=None) -> str:
    return do_periodo(cidade, d, 0, buscar).get(d, "")


def texto_para_o_modelo(cidade: str, hoje: date | None = None, buscar=None) -> str:
    if not ligado():
        return ""
    hoje = hoje or date.today()
    from expediente import FECHADO
    lista = do_periodo(cidade, hoje, 60, buscar)
    nome_cidade = "Contagem" if "contagem" in (cidade or "").lower() else "Belo Horizonte"
    fechados = [hoje + timedelta(days=i) for i in range(61) if ((hoje + timedelta(days=i)).month, (hoje + timedelta(days=i)).day) in FECHADO]
    lista = {d: n for d, n in lista.items() if d not in fechados}
    partes = []
    if fechados:
        # De: 24, 25 e 31/12 e 01/01 NAO tem atendimento (nem especial). Vale mais que a regra de feriado.
        partes.append("DIAS FECHADOS, SEM NENHUM ATENDIMENTO (nem especial, nem com adicional): "
                      + ", ".join(f"{DIAS[d.weekday()]} {d:%d/%m}" for d in fechados)
                      + ". Se o cliente pedir um deles, diga com gentileza que nesse dia não temos atendimento e "
                      "ofereça o dia útil mais próximo.")
    if lista:
        partes.append(f"Feriados em {nome_cidade} nos próximos 60 dias (contam como atendimento especial, igual a fim de semana; "
                      "não consulte vaga neles): " + "; ".join(f"{DIAS[d.weekday()]} {d:%d/%m}: {n}" for d, n in lista.items()))
    return "\n".join(partes) or f"Feriados em {nome_cidade} nos próximos 60 dias: nenhum."
