"""Reativacao de clientes (pedido da De 11/12): acha quem nao tem atendimento ha X dias.

Sem carga em massa no Conexao (ele bloqueia volume). Uma vez por dia, de noite:
- le SO os atendimentos de um dia passado (o dia de REATIVACAO_DIAS atras, padrao 45), no
  maximo 3 paginas;
- para cada cliente desse dia, 1 consulta: tem atendimento depois dessa data (feito ou marcado,
  ate +60 dias)? Se nao tem, vira candidato;
- volta alguns dias por noite (REATIVACAO_RETRO_POR_NOITE, padrao 5) ate cobrir
  REATIVACAO_JANELA dias (padrao 180), para pegar quem parou ha mais tempo.

Os candidatos vao para a tabela `reativacao`. O agente mostra a lista no painel /reativacao;
nada e enviado sem a aprovacao da De. Este modulo so faz GET no Conexao.
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from typing import Any, Callable

import sincronizar as s

log = logging.getLogger("leitor.reativacao")


def _env_int(nome: str, padrao: int) -> int:
    try:
        return int(os.environ.get(nome, padrao))
    except ValueError:
        return padrao


def dias_alvo(hoje: date, ja_lidos: set[date], dias: int | None = None, janela: int | None = None,
              retro: int | None = None) -> list[date]:
    """Dias a ler nesta rodada: o dia de `dias` atras e ate `retro` dias mais antigos ainda nao lidos."""
    dias = _env_int("REATIVACAO_DIAS", 45) if dias is None else dias
    janela = _env_int("REATIVACAO_JANELA", 180) if janela is None else janela
    retro = _env_int("REATIVACAO_RETRO_POR_NOITE", 5) if retro is None else retro
    alvo = hoje - timedelta(days=dias)
    saida = [] if alvo in ja_lidos else [alvo]
    d = alvo - timedelta(days=1)
    while len(saida) < 1 + retro and (hoje - d).days <= janela:
        if d not in ja_lidos:
            saida.append(d)
        d -= timedelta(days=1)
    return saida


def _status_filtro() -> list[str]:
    """REATIVACAO_STATUS: codigos de status do atendimento a considerar (ex. '3,4'); vazio = sem filtro."""
    return [x.strip() for x in os.environ.get("REATIVACAO_STATUS", "").split(",") if x.strip()]


def clientes_do_dia(get: s.Get, d: date, max_paginas: int = 3) -> list[dict]:
    """Clientes atendidos num dia (1 linha por cliente, so quem tem telefone)."""
    base = {"filter[start_date]": d.isoformat(), "filter[end_date]": d.isoformat(), "sort": "attendance_date"}
    filtros = [{**base, "filter[status]": st} for st in _status_filtro()] or [base]
    por_cliente: dict[int, dict] = {}
    for params in filtros:
        for os_ in s.paginas(get, f"{s.API}/order_services", params, maximo=max_paginas):
            l = s.linha_agenda(os_, 0)
            if not l or l.get("data") != d.isoformat() or not l.get("cliente_id"):
                continue
            tel = next((t for t in l["cliente_telefones"] if len(t) >= 10), None)
            if not tel:
                continue
            por_cliente.setdefault(int(l["cliente_id"]), {
                "cliente_id": int(l["cliente_id"]), "nome": l["cliente_nome"], "telefone": tel,
                "ultimo": d, "servico": l["servico"], "area_id": l["area_id"],
                "os_status": None if l.get("status") is None else str(l["status"]),
            })
    return list(por_cliente.values())


def tem_atendimento_depois(get: s.Get, cliente_id: int, d: date, hoje: date, futuro: int = 60) -> bool | None:
    """True = tem atendimento depois de `d` (feito ou marcado); False = nao tem;
    None = o Conexao nao filtrou pelo cliente (na duvida, nao vira candidato)."""
    corpo = s._chamar(get, f"{s.API}/order_services", {
        "filter[client_id]": str(int(cliente_id)), "filter[start_date]": (d + timedelta(days=1)).isoformat(),
        "filter[end_date]": (hoje + timedelta(days=futuro)).isoformat(), "page[size]": "5", "page[number]": "1"})
    itens = s.dados(corpo)
    if any(int((o.get("client") or {}).get("id") or o.get("client_id") or 0) != int(cliente_id) for o in itens):
        return None
    return bool(itens)


def unidade_de(nome_area: Any) -> str | None:
    n = str(nome_area or "").strip()
    if not n:
        return None
    return "Contagem" if "contagem" in n.lower() else "BH Centro-Sul"


def nomes_das_areas(get: s.Get) -> dict[int, str]:
    """1 consulta por rodada: id da area -> nome (para escrever Contagem ou BH Centro-Sul)."""
    for caminho in (f"{s.API}/reports/filters/zones", f"{s.API}/zones"):
        try:
            itens = s.dados(s._chamar(get, caminho))
        except s.SessaoCaiu:
            raise
        except Exception:
            continue
        nomes = {int(z["id"]): str(z.get("name") or z.get("nome") or "") for z in itens if z.get("id") is not None}
        if nomes:
            return nomes
    return {}


def varrer(get: s.Get, hoje: date, dias: list[date], entre: Callable[[], None] | None = None) -> tuple[list[dict], list[dict]]:
    """Le os dias pedidos. Devolve (candidatos, resumo por dia)."""
    areas = nomes_das_areas(get)
    candidatos: list[dict] = []
    resumo: list[dict] = []
    for d in dias:
        s.progresso(f"reativacao: {d.isoformat()}")
        clientes = clientes_do_dia(get, d)
        achados = conferir = 0
        for c in clientes:
            if entre:
                entre()
            depois = tem_atendimento_depois(get, c["cliente_id"], d, hoje)
            if depois is None:
                conferir += 1
                continue
            if not depois:
                c["unidade"] = unidade_de(areas.get(int(c["area_id"]))) if c.get("area_id") is not None else None
                candidatos.append(c)
                achados += 1
        resumo.append({"data": d, "clientes": len(clientes), "candidatos": achados, "filtro_ignorado": conferir})
    return candidatos, resumo


# ------------------------------------------------------------------ banco
CRIAR = """
CREATE TABLE IF NOT EXISTS reativacao (
    cliente_id BIGINT PRIMARY KEY, nome TEXT, telefone TEXT, finais TEXT, ultimo DATE, servico TEXT,
    area_id BIGINT, unidade TEXT, os_status TEXT,
    situacao TEXT NOT NULL DEFAULT 'pendente',
    detectado_em TIMESTAMPTZ NOT NULL DEFAULT now(), decidido_em TIMESTAMPTZ, enviado_em TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS reativacao_situacao ON reativacao (situacao);
CREATE INDEX IF NOT EXISTS reativacao_finais ON reativacao (finais);
CREATE TABLE IF NOT EXISTS reativacao_dias (
    data DATE PRIMARY KEY, lido_em TIMESTAMPTZ NOT NULL DEFAULT now(), clientes INT, candidatos INT, filtro_ignorado INT
);
CREATE TABLE IF NOT EXISTS reativacao_optout (finais TEXT PRIMARY KEY, em TIMESTAMPTZ NOT NULL DEFAULT now());
"""

# Mesmo cliente de novo: atualiza a data se for mais recente. Quem ja recebeu volta para a lista
# so depois de 90 dias; quem pediu para nao receber, ou foi descartado, fica como esta.
UPSERT = """
INSERT INTO reativacao (cliente_id, nome, telefone, finais, ultimo, servico, area_id, unidade, os_status)
VALUES (%(cliente_id)s, %(nome)s, %(telefone)s, %(finais)s, %(ultimo)s, %(servico)s, %(area_id)s, %(unidade)s, %(os_status)s)
ON CONFLICT (cliente_id) DO UPDATE SET
    nome = EXCLUDED.nome, telefone = EXCLUDED.telefone, finais = EXCLUDED.finais,
    ultimo = GREATEST(reativacao.ultimo, EXCLUDED.ultimo),
    servico = CASE WHEN EXCLUDED.ultimo >= reativacao.ultimo THEN EXCLUDED.servico ELSE reativacao.servico END,
    area_id = COALESCE(EXCLUDED.area_id, reativacao.area_id), unidade = COALESCE(EXCLUDED.unidade, reativacao.unidade),
    situacao = CASE WHEN reativacao.situacao = 'enviado' AND reativacao.enviado_em < now() - interval '90 days'
                    THEN 'pendente' ELSE reativacao.situacao END,
    detectado_em = CASE WHEN reativacao.situacao = 'enviado' AND reativacao.enviado_em < now() - interval '90 days'
                    THEN now() ELSE reativacao.detectado_em END
"""


def criar(con) -> None:
    con.execute(CRIAR)


def dias_lidos(con) -> set[date]:
    return {r[0] for r in con.execute("SELECT data FROM reativacao_dias").fetchall()}


def gravar(con, candidatos: list[dict], resumo: list[dict]) -> None:
    for c in candidatos:
        con.execute(UPSERT, {**c, "finais": s.final_tel(c["telefone"])})
    for r in resumo:
        con.execute("INSERT INTO reativacao_dias (data, clientes, candidatos, filtro_ignorado) "
                    "VALUES (%(data)s, %(clientes)s, %(candidatos)s, %(filtro_ignorado)s) "
                    "ON CONFLICT (data) DO UPDATE SET lido_em = now(), clientes = EXCLUDED.clientes, "
                    "candidatos = EXCLUDED.candidatos, filtro_ignorado = EXCLUDED.filtro_ignorado", r)
