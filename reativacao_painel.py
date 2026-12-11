"""Reativacao de clientes, lado do agente (pedido da De 11/12).

O leitor do Conexao grava os candidatos na tabela `reativacao` (mesmo Postgres). Aqui:
- painel /reativacao (PAINEL_SENHA): a De confere a lista, aprova ou descarta;
- /reativacao.csv: os aprovados, no formato do modelo do Aspa, para disparar a campanha;
- "Marcar como enviados": quem foi exportado nao recebe de novo por 90 dias;
- botao "Nao quero receber" do modelo: o cliente sai da lista para sempre.

Nada aqui envia mensagem a cliente. O envio e feito pela De no Aspa (campanha com o modelo
aprovado), ou, quando houver a chave da API publica do Aspa, por um botao que ela aperta.
"""

from __future__ import annotations

import csv
import io
import os
import re
import unicodedata
from datetime import date
from typing import Any

MODELO = ("Olá, {nome}, tudo bem? 😊\n"
          "Vimos que o seu último atendimento com a Maria Brasileira foi em {data}. "
          "Que tal já agendar a próxima limpeza?\n"
          "É só tocar no botão abaixo para falar com a nossa equipe.\n\n"
          "Maria Brasileira {unidade}")

RESPOSTA_OPTOUT = "Tudo bem. Você não vai mais receber esse lembrete. Se precisar de nós, é só chamar por aqui."

_OPTOUT = {"nao quero receber", "nao quero mais receber", "nao quero receber mais"}


def ligado() -> bool:
    return bool(os.environ.get("DATABASE_URL"))


def _con():
    import psycopg
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3)


def _sem_acento(t: Any) -> str:
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", t.lower())).strip()


def final_tel(t: Any) -> str:
    return re.sub(r"\D", "", str(t or ""))[-8:]


def e_optout(texto: Any) -> bool:
    """So o texto do botao do modelo (ou quase igual). Nao pega 'nao quero' solto."""
    return _sem_acento(texto) in _OPTOUT


def primeiro_nome(nome: Any) -> str:
    p = (str(nome or "").strip().split() or [""])[0]
    return p.capitalize() if p.isupper() or p.islower() else p


def telefone_whatsapp(tel: Any) -> str:
    d = re.sub(r"\D", "", str(tel or ""))
    return d if d.startswith("55") and len(d) >= 12 else "55" + d


def data_br(d: Any) -> str:
    if isinstance(d, str):
        d = date.fromisoformat(d[:10])
    return d.strftime("%d/%m/%Y") if d else ""


def texto_da_mensagem(c: dict) -> str:
    return MODELO.format(nome=primeiro_nome(c.get("nome")), data=data_br(c.get("ultimo")),
                         unidade=c.get("unidade") or "")


# ------------------------------------------------------------------ banco
_FUTURO = """NOT EXISTS (SELECT 1 FROM conexao_agenda a WHERE a.cliente_id = r.cliente_id AND a.data >= CURRENT_DATE)"""


def _tem_tabela(con, nome: str) -> bool:
    return bool(con.execute("SELECT to_regclass(%s)", (nome,)).fetchone()[0])


def listar(situacao: str, limite: int = 300) -> list[dict]:
    with _con() as con:
        if not _tem_tabela(con, "reativacao"):
            return []
        futuro = f" AND {_FUTURO}" if _tem_tabela(con, "conexao_agenda") else ""
        optout = " AND NOT EXISTS (SELECT 1 FROM reativacao_optout o WHERE o.finais = r.finais)"
        cur = con.execute(
            "SELECT cliente_id, nome, telefone, ultimo, servico, unidade, os_status, situacao, detectado_em, enviado_em "
            f"FROM reativacao r WHERE situacao = %s{futuro if situacao in ('pendente', 'aprovado') else ''}"
            f"{optout if situacao != 'nao_quer' else ''} ORDER BY ultimo DESC LIMIT %s", (situacao, limite))
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, l)) for l in cur.fetchall()]


def contagens() -> dict:
    with _con() as con:
        if not _tem_tabela(con, "reativacao"):
            return {}
        cont = dict(con.execute("SELECT situacao, count(*) FROM reativacao GROUP BY situacao").fetchall())
        dias = con.execute("SELECT count(*), min(data), max(data), max(lido_em) FROM reativacao_dias").fetchone()
        cont["_dias"] = {"lidos": dias[0], "de": dias[1], "ate": dias[2], "ultima_leitura": dias[3]}
        return cont


def decidir(ids: list[int], situacao: str) -> int:
    """aprovado / descartado / pendente (voltar). So mexe em quem nao foi enviado."""
    if situacao not in ("aprovado", "descartado", "pendente") or not ids:
        return 0
    with _con() as con:
        cur = con.execute("UPDATE reativacao SET situacao = %s, decidido_em = now() "
                          "WHERE cliente_id = ANY(%s) AND situacao IN ('pendente', 'aprovado', 'descartado')",
                          (situacao, ids))
        return cur.rowcount


def marcar_enviados() -> int:
    with _con() as con:
        cur = con.execute("UPDATE reativacao SET situacao = 'enviado', enviado_em = now() WHERE situacao = 'aprovado'")
        return cur.rowcount


def registrar_optout(phone: str) -> bool:
    """Cliente tocou em 'Nao quero receber'. Grava pelo final do telefone (8 digitos)."""
    fin = final_tel(phone)
    if len(fin) < 8 or not ligado():
        return False
    try:
        with _con() as con:
            con.execute("CREATE TABLE IF NOT EXISTS reativacao_optout (finais TEXT PRIMARY KEY, "
                        "em TIMESTAMPTZ NOT NULL DEFAULT now())")
            con.execute("INSERT INTO reativacao_optout (finais) VALUES (%s) ON CONFLICT DO NOTHING", (fin,))
            if _tem_tabela(con, "reativacao"):
                con.execute("UPDATE reativacao SET situacao = 'nao_quer', decidido_em = now() WHERE finais = %s", (fin,))
        return True
    except Exception:
        return False


def csv_aprovados(linhas: list[dict]) -> str:
    """Colunas para a campanha do Aspa: telefone e as 3 variaveis do modelo ({{1}} nome, {{2}} data, {{3}} unidade)."""
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["telefone", "nome", "data_ultimo_atendimento", "unidade"])
    for c in linhas:
        w.writerow([telefone_whatsapp(c["telefone"]), primeiro_nome(c["nome"]), data_br(c["ultimo"]), c.get("unidade") or ""])
    return "﻿" + buf.getvalue()  # BOM: o Excel abre com acento certo
