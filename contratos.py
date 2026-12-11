"""Registro dos envelopes da Clicksign (sem os dados preenchidos)."""

from __future__ import annotations

from typing import Any

import reativacao_painel as rp

CRIAR = """CREATE TABLE IF NOT EXISTS contratos (
    id BIGSERIAL PRIMARY KEY, modelo TEXT, publico TEXT, signatario TEXT, envelope_id TEXT UNIQUE,
    status TEXT, criado TIMESTAMPTZ NOT NULL DEFAULT now(), enviado TIMESTAMPTZ, atualizado TIMESTAMPTZ)"""


def gravar(modelo: str, publico: str, signatario: str, envelope_id: str, status: str) -> None:
    with rp._con() as con:  # noqa: SLF001
        con.execute(CRIAR)
        con.execute("INSERT INTO contratos (modelo, publico, signatario, envelope_id, status, atualizado) "
                    "VALUES (%s,%s,%s,%s,%s, now())", (modelo, publico, rp.primeiro_nome(signatario), envelope_id, status))


def atualizar(envelope_id: str, status: str, enviado: bool = False) -> None:
    with rp._con() as con:  # noqa: SLF001
        con.execute(CRIAR)
        con.execute("UPDATE contratos SET status = %s, atualizado = now()"
                    + (", enviado = now()" if enviado else "") + " WHERE envelope_id = %s", (status, envelope_id))


def listar(limite: int = 100) -> list[dict[str, Any]]:
    with rp._con() as con:  # noqa: SLF001
        con.execute(CRIAR)
        cur = con.execute("SELECT modelo, publico, signatario, envelope_id, status, criado, enviado, atualizado "
                          "FROM contratos ORDER BY criado DESC LIMIT %s", (limite,))
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, l)) for l in cur.fetchall()]
