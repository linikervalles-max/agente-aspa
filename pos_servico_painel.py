"""Convite de avaliacao no Google depois do servico (pedido da De 11/12), lado do agente.

O leitor grava em `pos_servico` quem foi atendido no dia. Aqui:
- painel /pos-servico (PAINEL_SENHA): lista, descartar, baixar o CSV para a campanha do Aspa, marcar enviados;
- ficam de fora: quem pediu para nao receber, quem tem reclamacao no CSAT e quem ja foi convidado ha menos de 90 dias;
- botao "Avaliar" do modelo: o agente responde na hora com o link e o QR Code da unidade, sem IA.
Nada e enviado daqui: o disparo e da De no Aspa.
"""

from __future__ import annotations

import csv
import io
from typing import Any

import reativacao_painel as rp

MODELO = ("Olá, {nome}! Obrigado por escolher a Maria Brasileira {unidade}. 💚\n"
          "Como foi o atendimento de hoje?\n"
          "Se gostou, sua avaliação no Google ajuda muito: toque em Avaliar.\n"
          "Se algo não saiu como esperado, toque em Falar com a equipe.")

_AVALIAR = {"avaliar", "quero avaliar", "avaliar no google"}


def e_avaliar(texto: Any) -> bool:
    return rp._sem_acento(texto) in _AVALIAR  # noqa: SLF001


def texto_da_mensagem(c: dict) -> str:
    return MODELO.format(nome=rp.primeiro_nome(c.get("nome")), unidade=c.get("unidade") or "")


def _com_reclamacao(con) -> set[str]:
    """Finais de telefone com CSAT de reclamacao (nao recebem convite)."""
    if not rp._tem_tabela(con, "base_csat"):  # noqa: SLF001
        return set()
    return {str(k)[-8:] for (k,) in con.execute("SELECT DISTINCT chave FROM base_csat WHERE sinal = 'reclamacao'")}


def listar(situacao: str, limite: int = 500) -> list[dict]:
    with rp._con() as con:  # noqa: SLF001
        if not rp._tem_tabela(con, "pos_servico"):  # noqa: SLF001
            return []
        optout = ""
        if rp._tem_tabela(con, "reativacao_optout"):  # noqa: SLF001
            optout = " AND NOT EXISTS (SELECT 1 FROM reativacao_optout o WHERE o.finais = p.finais)"
        cur = con.execute("SELECT cliente_id, nome, telefone, finais, data, servico, unidade, situacao, enviado_em "
                          f"FROM pos_servico p WHERE situacao = %s{optout if situacao == 'pendente' else ''} "
                          "ORDER BY data DESC, nome LIMIT %s", (situacao, limite))
        cols = [c.name for c in cur.description]
        linhas = [dict(zip(cols, l)) for l in cur.fetchall()]
        if situacao == "pendente":
            ruins = _com_reclamacao(con)
            for l in linhas:
                l["reclamacao"] = (l.get("finais") or "")[-8:] in ruins
        return linhas


def contagens() -> dict:
    with rp._con() as con:  # noqa: SLF001
        if not rp._tem_tabela(con, "pos_servico"):  # noqa: SLF001
            return {}
        return dict(con.execute("SELECT situacao, count(*) FROM pos_servico GROUP BY situacao").fetchall())


def decidir(ids: list[int], situacao: str) -> int:
    if situacao not in ("descartado", "pendente") or not ids:
        return 0
    with rp._con() as con:  # noqa: SLF001
        return con.execute("UPDATE pos_servico SET situacao = %s WHERE cliente_id = ANY(%s) AND situacao <> 'enviado'",
                           (situacao, ids)).rowcount


def para_enviar() -> list[dict]:
    """Pendentes sem reclamacao no CSAT."""
    return [l for l in listar("pendente") if not l.get("reclamacao")]


def marcar_enviados(ids: list[int]) -> int:
    if not ids:
        return 0
    with rp._con() as con:  # noqa: SLF001
        return con.execute("UPDATE pos_servico SET situacao = 'enviado', enviado_em = now() "
                           "WHERE cliente_id = ANY(%s) AND situacao = 'pendente'", (ids,)).rowcount


def csv_para_enviar(linhas: list[dict]) -> str:
    """Campanha do Aspa: telefone, {{1}} nome, {{2}} unidade."""
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["telefone", "nome", "unidade"])
    for c in linhas:
        w.writerow([rp.telefone_whatsapp(c["telefone"]), rp.primeiro_nome(c["nome"]), c.get("unidade") or ""])
    return "﻿" + buf.getvalue()


def unidade_do_telefone(phone: str) -> str:
    """Unidade do ultimo atendimento deste numero (para o link certo de avaliacao)."""
    fin = rp.final_tel(phone)
    if len(fin) < 8 or not rp.ligado():
        return ""
    try:
        with rp._con() as con:  # noqa: SLF001
            if not rp._tem_tabela(con, "pos_servico"):  # noqa: SLF001
                return ""
            row = con.execute("SELECT unidade FROM pos_servico WHERE finais = %s ORDER BY data DESC LIMIT 1",
                              (fin,)).fetchone()
            return (row[0] or "") if row else ""
    except Exception:
        return ""
