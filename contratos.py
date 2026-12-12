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


def modelos_salvos() -> dict[str, dict]:
    """Modelos adicionados pela chave no painel /contratos."""
    try:
        with rp._con() as con:  # noqa: SLF001
            con.execute("CREATE TABLE IF NOT EXISTS clicksign_modelos (nome TEXT PRIMARY KEY, chave TEXT NOT NULL, "
                        "campos JSONB NOT NULL DEFAULT '[]', criado TIMESTAMPTZ NOT NULL DEFAULT now())")
            return {n: {"key": k, "campos": list(c or [])} for n, k, c in
                    con.execute("SELECT nome, chave, campos FROM clicksign_modelos ORDER BY nome").fetchall()}
    except Exception:
        return {}


def salvar_modelo(nome: str, chave: str, campos: list[str]) -> None:
    import json
    with rp._con() as con:  # noqa: SLF001
        con.execute("CREATE TABLE IF NOT EXISTS clicksign_modelos (nome TEXT PRIMARY KEY, chave TEXT NOT NULL, "
                    "campos JSONB NOT NULL DEFAULT '[]', criado TIMESTAMPTZ NOT NULL DEFAULT now())")
        con.execute("INSERT INTO clicksign_modelos (nome, chave, campos) VALUES (%s, %s, %s::jsonb) "
                    "ON CONFLICT (nome) DO UPDATE SET chave = EXCLUDED.chave, campos = EXCLUDED.campos",
                    (nome, chave, json.dumps(campos, ensure_ascii=False)))


def apagar_modelo(nome: str) -> None:
    with rp._con() as con:  # noqa: SLF001
        con.execute("DELETE FROM clicksign_modelos WHERE nome = %s", (nome,))
