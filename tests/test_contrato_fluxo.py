"""Contrato pelo WhatsApp: gatilho nosso + sim do cliente, dados mascarados, o que falta, envio automatico."""

from tests.test_agente import ClienteFalso, corpo, decisao

from agente import AgenteAspa
import contrato_fluxo as cf

MODELOS = {"Contrato cliente": {"key": "k1", "campos": ["razao_social", "cnpj", "endereco", "valor_mensal"]}}


def _agente(enviados, extrair_resp):
    return AgenteAspa(cliente=ClienteFalso([decisao(["Podemos te enviar o contrato para assinatura?"])]),
                      documento="doc", feriados=lambda c: "", cnpj=lambda c: None,
                      contrato={"modelos": MODELOS, "extrair": lambda campos, t: extrair_resp.pop(0),
                                "criar_e_enviar": lambda m, v, s, tel: enviados.append((m, dict(v), dict(s))) or {"envelope_id": "env1"}})


def test_fluxo_completo(monkeypatch):
    monkeypatch.setenv("CLICKSIGN_MODELO_CLIENTE", "Contrato cliente")
    monkeypatch.delenv("CLICKSIGN_ENVIO", raising=False)
    enviados = []
    ag = _agente(enviados, [{"valores": {"valor_mensal": "R$ 2.400,00"}, "assinante_nome": "Ana Souza",
                             "assinante_email": "ana@padaria.com"}])
    ctx = ag.processar(corpo("quero fechar o mensal"))["context"]  # modelo pergunta do contrato
    ctx["pedido"]["endereco"] = "Rua das Flores, 120, Eldorado, Contagem"
    ctx["empresa_cnpj"] = {"razao_social": "Padaria Bom Pao Ltda"}
    ctx["cobranca"] = {"doc_informado": "11222333000181"}
    out = ag.processar(corpo("sim", context=ctx))
    txt = " ".join(m["text"] for m in out["messages"])
    assert "Padaria Bom Pao" in txt and "11222333000181" not in txt and "Rua das F***" in txt
    assert "Valor mensal" in txt and "e-mail" in txt and "variable" not in out
    out = ag.processar(corpo("2.400 por mês, assina a Ana Souza, ana@padaria.com", context=out["context"]))
    assert "Está tudo certo" in out["messages"][-1]["text"] and not enviados
    out = ag.processar(corpo("sim, pode enviar", context=out["context"]))
    assert enviados and enviados[0][1]["cnpj"] == "11222333000181" and enviados[0][2]["email"] == "ana@padaria.com"
    assert out["variable"] == "orcamento" and "env1" in out["summary"]


def test_sem_pergunta_nossa_sim_solto_nao_dispara():
    assert not cf.disparou("Qual o melhor turno para você?", "sim")
    assert cf.disparou("Podemos seguir com o contrato?", "pode sim")
    assert cf.disparou("Posso te mandar o contrato para assinar?", "claro")
    assert not cf.disparou("Podemos enviar o contrato?", "não, ainda não")
    assert cf.disparou("", "pode enviar o contrato")
