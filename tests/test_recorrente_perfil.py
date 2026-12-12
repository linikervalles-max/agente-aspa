"""Checklist do cliente recorrente e perfil de profissional preferido (De 12/12)."""

from tests.test_agente import ClienteFalso, corpo, decisao

import agente
from agente import AgenteAspa


def test_nao_recorrente_sem_historico():
    assert not agente.e_recorrente({"pedido": {}})


def test_recorrente_pelo_pedido_anterior_e_checklist():
    ctx = {"conhecidos": {"pedidos_anteriores": [{"servico": "residencial", "profissional": "Evelyn"}],
                          "perfil_estilo": "ágil", "prioridades": "banheiros"},
           "base": {"profissionais_elogiadas": ["Rosa"], "profissionais_a_evitar": ["Joana"],
                    "cadastro": {"animais": "2 gatos"}},
           "_cadastro_conexao": {"aceita_fumante": False}, "pedido": {"endereco": "Rua X, 1", "horas": "8h"}}
    assert agente.e_recorrente(ctx)
    falta = agente.faltando_recorrente(ctx["pedido"])
    assert "horário de chegada da profissional" in falta and "endereço atual" not in falta
    perfil = agente.perfil_preferido(ctx)
    assert perfil.startswith("ágil") and "não fumante" in perfil and "2 gatos" in perfil
    assert "Rosa" in perfil and "Evelyn" in perfil and "Joana" not in perfil


def test_prompt_e_quadro_do_recorrente():
    cli = ClienteFalso([decisao(["Oi! Aqui é a Mari."]),
                        decisao(["Continua na Rua Per***?"], destino="orcamento", servico="residencial",
                                perfil_estilo="detalhista", prioridades="armários da cozinha por dentro e por fora")])
    ag = AgenteAspa(cliente=cli, documento="doc")
    ctx = ag.processar(corpo("oi"))["context"]
    ctx["conhecidos"] = {"pedidos_anteriores": [{"servico": "residencial"}], "almoco": "cliente oferece"}
    out = ag.processar(corpo("quero agendar de novo", context=ctx))
    sistema = str(cli.chamadas[-1])
    assert "CLIENTE RECORRENTE" in sistema and "NADA de bloco" in sistema and "cliente oferece" in sistema
    q = out.get("summary") or out["context"].get("quadro_para_equipe", "")
    assert "Prioridades: armários da cozinha" in q and "detalhista" in q and "FALTOU" in q
