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


_PERIODOS = {
    "hoje": "date_trunc('day', now() AT TIME ZONE 'America/Sao_Paulo') AT TIME ZONE 'America/Sao_Paulo'",
    "7 dias": "now() - interval '7 days'",
    "30 dias": "now() - interval '30 days'",
}


# Ponto zero do /volume (Dé pediu "zere o contador" em 11/12/2026 18h47 BRT: testes de antes nao contam).
# O botao "Zerar contador" no /volume grava um novo ponto zero no banco; nada e apagado.
VOLUME_DESDE_PADRAO = os.environ.get("VOLUME_DESDE", "2026-12-11T21:47:00+00:00")


def volume_desde() -> str:
    try:
        with _conectar() as con:
            con.execute("CREATE TABLE IF NOT EXISTS painel_config (chave TEXT PRIMARY KEY, valor TEXT NOT NULL)")
            row = con.execute("SELECT valor FROM painel_config WHERE chave = 'volume_desde'").fetchone()
        return row[0] if row else VOLUME_DESDE_PADRAO
    except Exception:
        return VOLUME_DESDE_PADRAO


def zerar_volume() -> str:
    _garantir_tabela()
    with _conectar() as con:
        con.execute("CREATE TABLE IF NOT EXISTS painel_config (chave TEXT PRIMARY KEY, valor TEXT NOT NULL)")
        valor = con.execute("SELECT now()::text").fetchone()[0]
        con.execute("INSERT INTO painel_config (chave, valor) VALUES ('volume_desde', %s) "
                    "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor", (valor,))
    return valor


# orcamento em que o cliente contratou com o agente: so passa para finalizar, conta como resolvida (De 14/12)
FECHOU = "destino = 'orcamento' AND resumo LIKE '%%Cliente fechou com o agente%%'"


def volume(horas_parada: int = 12) -> dict[str, Any]:
    """Volumetria por periodo: conversas, clientes, mensagens e o que o agente resolveu x passou para a equipe.
    Resolvida pelo agente = sem transferencia e parada ha mais de `horas_parada` horas, OU orcamento em que o
    cliente contratou (o quadro traz a marca "Cliente fechou com o agente")."""
    if not ligado():
        return {}
    _garantir_tabela()
    zero = volume_desde()
    out: dict[str, Any] = {"desde": zero}
    with _conectar() as con:
        for nome, periodo in _PERIODOS.items():
            desde = f"GREATEST({periodo}, %(zero)s::timestamptz)"
            c = con.execute(
                f"SELECT count(*), count(DISTINCT phone), "
                f"count(*) FILTER (WHERE destino <> '' AND NOT ({FECHOU})), "
                f"count(*) FILTER (WHERE (destino = '' AND atualizado < now() - make_interval(hours => %(h)s)) OR ({FECHOU})), "
                f"count(*) FILTER (WHERE destino = '' AND atualizado >= now() - make_interval(hours => %(h)s)) "
                f"FROM conversas WHERE inicio >= {desde}", {"h": horas_parada, "zero": zero}).fetchone()
            m = con.execute(
                f"SELECT count(*) FILTER (WHERE de = 'cliente'), count(*) FILTER (WHERE de <> 'cliente') "
                f"FROM mensagens WHERE quando >= {desde}", {"zero": zero}).fetchone()
            out[nome] = {"conversas": c[0], "clientes": c[1], "passadas_para_equipe": c[2],
                         "resolvidas_pelo_agente": c[3], "em_andamento": c[4],
                         "mensagens_clientes": m[0], "mensagens_agente": m[1]}
        out["destinos_30_dias"] = dict(con.execute(
            "SELECT destino, count(*) FROM conversas WHERE inicio >= GREATEST(now() - interval '30 days', %s::timestamptz) "
            "AND destino <> '' GROUP BY destino ORDER BY 2 DESC", (zero,)).fetchall())
        out["por_dia"] = [(str(d), n) for d, n in con.execute(
            "SELECT (inicio AT TIME ZONE 'America/Sao_Paulo')::date AS d, count(*) FROM conversas "
            "WHERE inicio >= GREATEST(now() - interval '30 days', %s::timestamptz) GROUP BY d ORDER BY d", (zero,)).fetchall()]
    return out


def concluido_depois(phone: str, desde: float) -> bool:
    """O Aspa mandou o historico de conclusao (webhook) deste numero depois de `desde` (epoch)?
    E o sinal de que a transferencia aconteceu de verdade e o atendimento foi encerrado."""
    final = "".join(ch for ch in phone or "" if ch.isdigit())[-8:]
    if not ligado() or len(final) < 8 or not desde:
        return False
    try:
        _garantir_tabela()
        with _conectar() as con:
            row = con.execute("SELECT 1 FROM historicos WHERE right(regexp_replace(phone, '\\D', '', 'g'), 8) = %s "
                              "AND recebido > to_timestamp(%s) LIMIT 1", (final, float(desde))).fetchone()
        return bool(row)
    except Exception:
        log.exception("falha ao conferir conclusao")
        return False
