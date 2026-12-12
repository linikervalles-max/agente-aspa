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


def test_pacote_prestadora_com_link_pelo_whatsapp(monkeypatch):
    monkeypatch.setenv("CLICKSIGN_PACOTE_PRESTADORA", "Contrato prestadora; Termo de conduta ; Contrato prestadora")
    monkeypatch.delenv("CLICKSIGN_ENVIO", raising=False)
    assert cf.pacote("prestadora") == ["Contrato prestadora", "Termo de conduta"] and cf.modo_envio() == "link"
    modelos = {"Contrato prestadora": {"key": "a", "campos": ["cpf", "endereco"]},
               "Termo de conduta": {"key": "b", "campos": ["cpf", "data"]}}
    assert cf.campos_do_pacote(cf.pacote("prestadora"), modelos) == ["cpf", "endereco", "data"]
    enviados = []
    extrair = [{"valores": {"cpf": "12345678901", "endereco": "Rua X, 1, Centro", "data": "12/12/2026"},
                "assinante_nome": "Maria Lima", "assinante_email": "maria@x.com"}]
    ctx = {}
    r = cf.passo(ctx, "quero assinar o contrato", "5531999990000", "prestadora", modelos, lambda c, t: extrair.pop(0),
                 lambda nomes, v, s, t: enviados.append(nomes) or {"envelope_id": "e1", "link": "https://x/assinar/abc"})
    assert not r["fim"]
    cf.passo(ctx, "cpf 123.456.789-01, Rua X, 1, Centro, 12/12/2026, Maria Lima maria@x.com", "", "prestadora",
             modelos, lambda c, t: extrair.pop(0), None)
    assert ctx["contrato"]["etapa"] == "confirmar"
    r = cf.passo(ctx, "sim", "", "prestadora", modelos, None,
                 lambda nomes, v, s, t: enviados.append(nomes) or {"envelope_id": "e1", "link": "https://x/assinar/abc"})
    assert enviados == [["Contrato prestadora", "Termo de conduta"]] and r["fim"]
    assert "https://x/assinar/abc" in r["mensagens"][0] and "os documentos" in r["mensagens"][0]


def test_pagina_de_assinatura_so_com_codigo_valido():
    from fastapi.testclient import TestClient
    import servidor
    import vista
    c = TestClient(servidor.app)
    assert c.get("/assinar/abc.def").status_code == 404
    p = c.get("/assinar/" + vista.assinar("env1:sig9"))
    assert p.status_code == 200 and '"sig9"' in p.text and "embedded.min" in p.text
