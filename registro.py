"""Registro das conversas num Postgres (Railway).

Cada conversa tem um id proprio (guardado no context). A cada mensagem gravamos o
estado completo da conversa (upsert): historico, pedido, resumo e destino. Assim nada
se perde, mesmo que a conversa nunca seja "encerrada" formalmente.

Sem DATABASE_URL o registro fica desligado e o agente funciona normalmente.
A gravacao roda em segundo plano para nao atrasar a resposta ao cliente.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any

log = logging.getLogger("agente_aspa.registro")

DATABASE_URL = os.environ.get("DATABASE_URL", "")

_CRIAR = """
CREATE TABLE IF NOT EXISTS conversas (
    id          TEXT PRIMARY KEY,
    phone       TEXT NOT NULL,
    inicio      TIMESTAMPTZ NOT NULL DEFAULT now(),
    atualizado  TIMESTAMPTZ NOT NULL DEFAULT now(),
    mensagens   INTEGER NOT NULL DEFAULT 0,
    destino     TEXT NOT NULL DEFAULT '',
    resumo      TEXT NOT NULL DEFAULT '',
    pedido      JSONB NOT NULL DEFAULT '{}'::jsonb,
    area        JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS mensagens (
    id          BIGSERIAL PRIMARY KEY,
    conversa_id TEXT NOT NULL REFERENCES conversas(id),
    quando      TIMESTAMPTZ NOT NULL DEFAULT now(),
    de          TEXT NOT NULL,
    texto       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS mensagens_conversa ON mensagens (conversa_id, id);
CREATE INDEX IF NOT EXISTS conversas_phone ON conversas (phone);
CREATE INDEX IF NOT EXISTS conversas_atualizado ON conversas (atualizado DESC);
CREATE TABLE IF NOT EXISTS historicos (
    id        BIGSERIAL PRIMARY KEY,
    recebido  TIMESTAMPTZ NOT NULL DEFAULT now(),
    phone     TEXT NOT NULL DEFAULT '',
    payload   JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS historicos_phone ON historicos (phone, recebido DESC);
"""

_UPSERT = """
INSERT INTO conversas (id, phone, mensagens, destino, resumo, pedido, area)
VALUES (%(id)s, %(phone)s, %(novas)s, %(destino)s, %(resumo)s, %(pedido)s, %(area)s)
ON CONFLICT (id) DO UPDATE SET
    atualizado = now(),
    mensagens  = conversas.mensagens + %(novas)s,
    destino    = EXCLUDED.destino,
    resumo     = EXCLUDED.resumo,
    pedido     = EXCLUDED.pedido,
    area       = EXCLUDED.area
"""
_MSG = "INSERT INTO mensagens (conversa_id, de, texto) VALUES (%s, %s, %s)"

_pronto = False
_trava = threading.Lock()


def ligado() -> bool:
    return bool(DATABASE_URL)


def _conectar():
    import psycopg  # so importa quando o banco esta configurado

    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def _garantir_tabela() -> None:
    global _pronto
    with _trava:
        if _pronto:
            return
        with _conectar() as con:
            con.execute(_CRIAR)
        _pronto = True


def _linha(ctx: dict[str, Any], novas: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "id": ctx["conversa_id"],
        "phone": str(ctx.get("phone") or ""),
        "novas": len(novas),
        "destino": ctx.get("transferido") or "",
        "resumo": ctx.get("quadro_para_equipe") or ctx.get("resumo_para_equipe") or "",
        "pedido": json.dumps(ctx.get("pedido") or {}, ensure_ascii=False),
        "area": json.dumps(ctx.get("area") or {}, ensure_ascii=False),
    }


def gravar_agora(ctx: dict[str, Any], novas: list[dict[str, str]]) -> None:
    if not ligado() or not ctx.get("conversa_id"):
        return
    try:
        _garantir_tabela()
        with _conectar() as con:
            con.execute(_UPSERT, _linha(ctx, novas))
            for m in novas:
                con.execute(_MSG, (ctx["conversa_id"], m.get("de", ""), m.get("texto", "")))
    except Exception:
        log.exception("falha ao gravar conversa %s", ctx.get("conversa_id"))


def gravar(ctx: dict[str, Any], novas: list[dict[str, str]]) -> None:
    """Grava em segundo plano as mensagens novas desta rodada e o estado da conversa."""
    if not ligado() or not ctx.get("conversa_id"):
        return
    copia = json.loads(json.dumps(ctx, ensure_ascii=False))
    threading.Thread(target=gravar_agora, args=(copia, list(novas)), daemon=True).start()


def listar(limite: int = 50, phone: str = "") -> list[dict[str, Any]]:
    if not ligado():
        return []
    _garantir_tabela()
    sql = ("SELECT id, phone, inicio, atualizado, mensagens, destino, resumo, pedido "
           "FROM conversas {} ORDER BY atualizado DESC LIMIT %s")
    with _conectar() as con:
        if phone:
            cur = con.execute(sql.format("WHERE phone LIKE %s"), (f"%{phone}%", limite))
        else:
            cur = con.execute(sql.format(""), (limite,))
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def mensagens_da_conversa(conversa_id: str) -> list[dict[str, Any]]:
    if not ligado():
        return []
    _garantir_tabela()
    with _conectar() as con:
        cur = con.execute("SELECT quando, de, texto FROM mensagens WHERE conversa_id = %s ORDER BY id", (conversa_id,))
        return [{"quando": q, "de": d, "texto": t} for q, d, t in cur.fetchall()]


def gravar_historico(phone: str, payload: Any) -> bool:
    """Guarda o historico completo que o Aspa manda na conclusao do atendimento."""
    if not ligado():
        return False
    import json as _json
    try:
        _garantir_tabela()
        with _conectar() as con:
            con.execute("INSERT INTO historicos (phone, payload) VALUES (%s, %s::jsonb)",
                        (phone or "", _json.dumps(payload, ensure_ascii=False)))
        return True
    except Exception:
        log.exception("falha ao gravar historico")
        return False


def resumo_historicos() -> dict[str, Any]:
    """Quantos historicos ha no banco e o payload do mais recente (para ler o formato)."""
    if not ligado():
        return {"banco": "desligado"}
    try:
        _garantir_tabela()
        with _conectar() as con:
            total = con.execute("SELECT count(*) FROM historicos").fetchone()[0]
            ultimo = con.execute("SELECT recebido, payload FROM historicos ORDER BY id DESC LIMIT 1").fetchone()
        return {"total": total, "ultimo_recebido": str(ultimo[0]) if ultimo else "", "ultimo": ultimo[1] if ultimo else None}
    except Exception:
        log.exception("falha ao ler historicos")
        return {"erro": "falha ao ler o banco"}
