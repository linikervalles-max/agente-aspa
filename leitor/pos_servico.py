"""Pos-servico (pedido da De 11/12): quem foi atendido hoje recebe, pela campanha do Aspa, o convite de
avaliacao no Google. Aqui so a leitura: 1x por noite (POS_SERVICO=1, a partir de POS_SERVICO_HORA, 20h),
le os atendimentos DO DIA (ate 3 paginas, nenhuma consulta por cliente) e grava em `pos_servico`.
O painel /pos-servico do agente mostra a lista; nada e enviado sem a De disparar no Aspa.
"""

from __future__ import annotations

from datetime import date

import reativacao as r
import sincronizar as s

CRIAR = """
CREATE TABLE IF NOT EXISTS pos_servico (
    cliente_id BIGINT PRIMARY KEY, nome TEXT, telefone TEXT, finais TEXT, data DATE, servico TEXT,
    unidade TEXT, situacao TEXT NOT NULL DEFAULT 'pendente',
    detectado_em TIMESTAMPTZ NOT NULL DEFAULT now(), enviado_em TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS pos_servico_situacao ON pos_servico (situacao);
"""

# Novo atendimento do mesmo cliente: volta a 'pendente' so se o ultimo convite foi ha mais de 90 dias.
UPSERT = """
INSERT INTO pos_servico (cliente_id, nome, telefone, finais, data, servico, unidade)
VALUES (%(cliente_id)s, %(nome)s, %(telefone)s, %(finais)s, %(ultimo)s, %(servico)s, %(unidade)s)
ON CONFLICT (cliente_id) DO UPDATE SET
    nome = EXCLUDED.nome, telefone = EXCLUDED.telefone, finais = EXCLUDED.finais,
    data = GREATEST(pos_servico.data, EXCLUDED.data), servico = EXCLUDED.servico,
    unidade = COALESCE(EXCLUDED.unidade, pos_servico.unidade),
    situacao = CASE WHEN pos_servico.situacao IN ('enviado', 'descartado')
                         AND COALESCE(pos_servico.enviado_em, pos_servico.detectado_em) < now() - interval '90 days'
                    THEN 'pendente' ELSE pos_servico.situacao END,
    detectado_em = CASE WHEN EXCLUDED.data > pos_servico.data THEN now() ELSE pos_servico.detectado_em END
"""


def ler(get: s.Get, d: date) -> list[dict]:
    areas = r.nomes_das_areas(get)
    clientes = r.clientes_do_dia(get, d)
    for c in clientes:
        c["unidade"] = r.unidade_de(areas.get(int(c["area_id"]))) if c.get("area_id") is not None else None
    return clientes


def gravar(con, clientes: list[dict]) -> None:
    con.execute(CRIAR)
    for c in clientes:
        con.execute(UPSERT, {**c, "finais": s.final_tel(c["telefone"])})
