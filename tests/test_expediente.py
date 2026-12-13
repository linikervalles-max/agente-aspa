from datetime import datetime

import expediente
from expediente import BRT



def test_proximo_horario(monkeypatch):
    import importlib
    mod = importlib.reload(expediente)  # desfaz o patch do conftest
    sab = datetime(2026, 12, 12, 9, 30, tzinfo=BRT)  # sabado
    p = mod.proximo_horario(sab)
    assert p == datetime(2026, 12, 14, 8, tzinfo=BRT) and mod.quando(p, sab) == "segunda (14/12), a partir das 8h"
    noite = datetime(2026, 12, 15, 19, 0, tzinfo=BRT)  # terca 19h
    assert mod.quando(mod.proximo_horario(noite), noite) == "amanhã, a partir das 8h"
    cedo = datetime(2026, 12, 15, 6, 0, tzinfo=BRT)
    assert mod.quando(mod.proximo_horario(cedo), cedo) == "hoje, a partir das 8h"
    assert mod.proximo_horario(datetime(2026, 12, 15, 10, 0, tzinfo=BRT)) is None
    natal = datetime(2026, 12, 23, 18, 30, tzinfo=BRT)  # 24 e 25 fechados, 26/27 fim de semana
    assert mod.proximo_horario(natal) == datetime(2026, 12, 28, 8, tzinfo=BRT)


def test_aviso_na_transferencia_fora_do_expediente(monkeypatch):
    from tests.test_agente import ClienteFalso, corpo, decisao
    from agente import AgenteAspa
    prox = datetime(2026, 12, 14, 8, tzinfo=BRT)
    monkeypatch.setattr(expediente, "proximo_horario", lambda *a, **k: prox)
    cli = ClienteFalso([decisao(["Vou passar para a equipe."], destino="reclamacao")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("quero reclamar"))
    textos = [m["text"] for m in out["messages"]]
    assert textos[-1].startswith("Como estamos fora do horário comercial, nossa equipe de relacionamento com o cliente avalia e se posiciona aqui neste mesmo chat") and "8h" in textos[-1]
    assert "FORA DO HORÁRIO COMERCIAL" in str(cli.chamadas[-1])


def test_sem_aviso_repetido_se_a_mari_ja_disse(monkeypatch):
    from tests.test_agente import ClienteFalso, corpo, decisao
    from agente import AgenteAspa
    monkeypatch.setattr(expediente, "proximo_horario", lambda *a, **k: datetime(2026, 12, 14, 8, tzinfo=BRT))
    cli = ClienteFalso([decisao(["Como é fora do horário comercial, a equipe avalia na segunda."], destino="orcamento")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("quero orçamento"))
    assert len(out["messages"]) == 1


def test_primeira_conversa_real_regina():
    import agente
    assert agente.PROMESSA_DE_RETORNO.search("Vou montar o orçamento da diária de 8h e te mando aqui, Regina.")
    assert agente.PROMESSA_DE_RETORNO.search("Para segunda, 14/12, a equipe confirma o horário de manhã.")
    hist = [{"de": "agente", "texto": "A diária de 8h fica R$ 290, para espaços de até 110 m². Qual o tamanho do imóvel?"}]
    assert agente._sem_preco_repetido(["Para 80 m², a diária de 8h de R$ 290 atende bem. Qual dia fica melhor para você?"],
                                      hist) == ["Qual dia fica melhor para você?"]
    assert agente._sem_preco_repetido(["A diária de 6h fica R$ 245."], hist) == ["A diária de 6h fica R$ 245."]


def test_promessa_sem_pergunta_transfere_com_quadro():
    from tests.test_agente import ClienteFalso, corpo, decisao
    from agente import AgenteAspa
    cli = ClienteFalso([decisao(["Vou montar o orçamento da diária de 8h e te mando aqui, Regina.",
                                 "Para segunda, 14/12, a equipe confirma o horário de manhã."], servico="residencial")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("Rua Flórida, 202/1000"))
    assert out.get("variable") == "orcamento" and "RESUMO" in out.get("summary", "")
