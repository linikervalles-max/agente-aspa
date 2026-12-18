"""Testes do contrato com o Aspa, sem chamar o Claude (cliente falso)."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import os
os.environ["AGENTE_CLIMA"] = "0"
os.environ.pop("GOOGLE_MAPS_KEY", None)
os.environ.pop("ASAAS_API_KEY", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agente import AgenteAspa, MENSAGEM_AUDIO, MENSAGEM_FALHA  # noqa: E402

PEDIDO_VAZIO = {
    "nome": "", "unidade": "", "servico": "", "tipo_espaco": "", "bairro": "",
    "cidade": "", "tamanho": "", "data_desejada": "", "empresa": "", "fotos_recebidas": 0, "endereco": "",
    "turno": "", "profissional": "", "horas": "", "horario_chegada": "", "almoco": "", "forma_pagamento": "",
    "ponto_referencia": "", "prioridades": "", "perfil_estilo": "", "perfil_profissional": "", "nome_completo": "",
    "predio_condominio": "", "grau_sujidade": "", "pavimentos": "", "reforma": "", "ultima_limpeza": "", "animais": "", "como_conheceu": ""}


class ClienteFalso:
    def __init__(self, decisoes):
        self.decisoes = list(decisoes)
        self.chamadas = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.chamadas.append(kw)
        d = self.decisoes.pop(0)
        if isinstance(d, Exception):
            raise d
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(d))])


def decisao(msgs, destino="continuar", resumo="", **pedido):
    return {"mensagens": msgs, "destino": destino, "resumo_para_equipe": resumo, "pedido": {**PEDIDO_VAZIO, **pedido}}


def corpo(texto=None, tipo="text", context=None, attachment=None):
    return {"message": {"type": tipo, "text": texto, "attachment": attachment}, "phone": "5531999990000", "context": context}


def test_primeira_mensagem_cria_contexto_e_responde():
    cli = ClienteFalso([decisao(["Olá! Aqui é a Mari, da Maria Brasileira 😊 Como posso te chamar?"])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("Oi, quero orçamento"))
    assert out["messages"] == [{"text": "Olá! Aqui é a Mari, da Maria Brasileira 😊 Como posso te chamar?"}]
    assert "variable" not in out
    assert out["context"]["historico"][0] == {"de": "cliente", "texto": "Oi, quero orçamento"}


def test_contexto_volta_e_historico_vai_ao_modelo():
    cli = ClienteFalso([decisao(["Qual o bairro?"], servico="vidros"), decisao(["Perfeito!"], bairro="Savassi")])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("Limpeza de vidros"))
    out2 = ag.processar(corpo("Savassi", context=json.dumps(out1["context"])))  # Aspa pode devolver como string
    msgs = cli.chamadas[1]["messages"]
    assert msgs[0]["role"] == "user" and "Limpeza de vidros" in msgs[0]["content"]
    assert msgs[1] == {"role": "assistant", "content": [
        {"type": "text", "text": "Qual o bairro?", "cache_control": {"type": "ephemeral"}}]}  # cache do historico
    assert out2["context"]["pedido"]["bairro"] == "Savassi"


def test_transferencia_define_variable_e_resumo():
    cli = ClienteFalso([decisao(["Sinto muito! Já passei para a equipe."], "reclamacao", "Cliente reclama de atraso")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("A moça não veio!"))
    assert out["variable"] == "reclamacao"
    assert out["context"]["resumo_para_equipe"] == "Cliente reclama de atraso"


def test_falha_do_modelo_transfere_para_humano():
    cli = ClienteFalso([RuntimeError("timeout")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("Oi"))
    assert out["variable"] == "humano"
    assert out["messages"] == [{"text": MENSAGEM_FALHA}]


def test_audio_pede_texto_sem_chamar_modelo():
    cli = ClienteFalso([])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo(tipo="audio", attachment="https://x/a.ogg"))
    assert out["messages"] == [{"text": MENSAGEM_AUDIO}]
    assert cli.chamadas == []


def test_foto_vai_como_imagem():
    cli = ClienteFalso([decisao(["Recebi a foto, obrigado!"], fotos_recebidas=1)])
    AgenteAspa(cliente=cli, documento="doc").processar(corpo(tipo="midia", attachment="https://x/f.jpg"))
    blocos = cli.chamadas[0]["messages"][-1]["content"]
    assert blocos[0] == {"type": "image", "source": {"type": "url", "url": "https://x/f.jpg"}}


def test_no_maximo_duas_mensagens_e_destino_invalido_ignorado():
    cli = ClienteFalso([decisao(["1", "2", "3", "4"], "inventado")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("Oi"))
    assert len(out["messages"]) == 2
    assert "variable" not in out


def test_resposta_vazia_transfere():
    cli = ClienteFalso([decisao([" "])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("Oi"))
    assert out["variable"] == "humano"


def test_servidor_exige_token(monkeypatch):
    monkeypatch.setenv("AGENTE_TOKEN", "segredo")
    import importlib
    import servidor
    importlib.reload(servidor)
    from fastapi.testclient import TestClient
    servidor._agente = AgenteAspa(cliente=ClienteFalso([decisao(["Olá!"])]), documento="doc")
    c = TestClient(servidor.app)
    assert c.post("/aspa", json=corpo("Oi")).status_code == 401
    r = c.post("/aspa?token=segredo", json=corpo("Oi"))
    assert r.status_code == 200 and r.json()["messages"] == [{"text": "Olá!"}]


def test_servidor_aceita_bearer_e_modo_eco(monkeypatch):
    monkeypatch.setenv("AGENTE_TOKEN", "segredo")
    monkeypatch.setenv("AGENTE_MODO", "eco")
    import importlib
    import servidor
    importlib.reload(servidor)
    from fastapi.testclient import TestClient
    c = TestClient(servidor.app)
    h = {"Authorization": "Bearer segredo"}
    assert c.post("/aspa", json=corpo("Oi"), headers={"Authorization": "Bearer errado"}).status_code == 401
    r1 = c.post("/aspa", json=corpo("Oi"), headers=h).json()
    assert r1["messages"] == [{"text": 'Teste 1: recebi "Oi".'}]
    r2 = c.post("/aspa", json=corpo("humano", context=r1["context"]), headers=h).json()
    assert r2["variable"] == "humano" and r2["context"] == {"n": 2, "transferido": True}


def test_conversa_nova_depois_de_transferir(monkeypatch):
    import agente as mod
    monkeypatch.setattr(mod, "_concluido_depois", lambda *a: True)  # o Aspa mandou o historico de conclusao
    cli = ClienteFalso([decisao(["Vou te passar."], destino="humano", resumo="quer falar com gente"),
                        decisao(["Olá de novo!"])])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("quero falar com alguém"))
    assert out1["variable"] == "humano" and out1["context"]["transferido"] == "humano"
    out1["context"]["ultima_em"] -= (mod.HORAS_APOS_TRANSFERENCIA + 1) * 3600
    out2 = ag.processar(corpo("oi", context=out1["context"]))
    ctx = out2["context"]
    assert "transferido" not in ctx
    assert [h["texto"] for h in ctx["historico"]] == ["oi", "Olá de novo!"]
    assert ctx["anterior"]["resumo"] == "quer falar com gente"
    assert "Atendimento anterior" in json.dumps(cli.chamadas[1]["messages"], ensure_ascii=False)


def test_conversa_parada_ha_muito_tempo_recomeca():
    cli = ClienteFalso([decisao(["Oi!"]), decisao(["Oi de novo!"])])
    ag = AgenteAspa(cliente=cli, documento="doc")
    ctx = ag.processar(corpo("oi"))["context"]
    ctx["ultima_em"] -= 13 * 3600
    ctx2 = ag.processar(corpo("oi", context=ctx))["context"]
    assert len(ctx2["historico"]) == 2 and ctx2["anterior"]["terminou"] == "parada"


def test_mensagem_depois_de_transferir_e_atendimento_novo(monkeypatch):
    import agente as _agm
    monkeypatch.setattr(_agm, "_concluido_depois", lambda *a: True)
    # O Aspa encerra o bot ao receber a variable: o que volta depois e conversa nova.
    cli = ClienteFalso([decisao(["Vou te passar pro RH."], destino="candidata", resumo="quer vaga"),
                        decisao(["Recebi, tudo certo por aqui."])])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("quero trabalhar com vocês"))
    out2 = ag.processar(corpo("teste de áudio", context=out1["context"]))
    ctx = out2["context"]
    assert ctx["anterior"]["destino"] == "candidata" and len(ctx["historico"]) == 2
    enviado = json.dumps(cli.chamadas[1]["messages"], ensure_ascii=False)
    assert "já foi encaminhada" not in enviado and "mantenha o mesmo destino" not in enviado
    assert not out2.get("variable")


def test_com_janela_apos_transferencia_continua_a_mesma_conversa(monkeypatch):
    import agente
    monkeypatch.setenv("AGENTE_SILENCIO_APOS_TRANSFERENCIA", "0")
    monkeypatch.setattr(agente, "HORAS_APOS_TRANSFERENCIA", 4.0)
    cli = ClienteFalso([decisao(["Sinto muito."], destino="reclamacao", resumo="atraso"),
                        decisao(["Já estou vendo isso."], destino="reclamacao")])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("atendimento demorado"))
    out2 = ag.processar(corpo("quero falar com humano", context=out1["context"]))
    ctx = out2["context"]
    assert "anterior" not in ctx and len(ctx["historico"]) == 4
    enviado = json.dumps(cli.chamadas[1]["messages"], ensure_ascii=False)
    assert "já foi encaminhada" in enviado and "NÃO cumprimente" in enviado
    assert out2["variable"] == "reclamacao"


def test_rajada_usa_o_context_mais_novo():
    import servidor
    from fastapi.testclient import TestClient
    servidor.TOKEN, servidor.MODO, servidor.LIGADO = "t", "ia", True
    servidor._ULTIMO_CTX.clear()
    cli = ClienteFalso([decisao(["Que bom!"]), decisao(["O pagamento eu confirmo junto com o orçamento."])])
    servidor._agente = AgenteAspa(cliente=cli, documento="doc", verificar_area=lambda c: {})
    c = TestClient(servidor.app)
    h = {"Authorization": "Bearer t"}
    c.post("/aspa", json=corpo("perfeito"), headers=h)
    # segunda mensagem chega com o context antigo (vazio), como numa rajada
    r2 = c.post("/aspa", json=corpo("e quais as condições de pagamento?"), headers=h).json()
    textos = [x["texto"] for x in r2["context"]["historico"]]
    assert textos == ["perfeito", "Que bom!", "e quais as condições de pagamento?",
                      "O pagamento eu confirmo junto com o orçamento."]


def test_rajada_simultanea_responde_as_duas_em_paralelo():
    """Segunda pergunta chega enquanto a primeira ainda esta no modelo: nao espera na fila,
    sabe da anterior e responde so a nova; o context final tem as duas trocas."""
    import threading
    import time
    import servidor
    servidor.TOKEN, servidor.MODO, servidor.LIGADO = "t", "ia", True
    servidor._ULTIMO_CTX.clear(); servidor._VERSAO.clear(); servidor._EM_VOO.clear()
    primeira_no_modelo = threading.Event()
    libera_primeira = threading.Event()

    class ClienteLento(ClienteFalso):
        def _create(self, **kw):
            texto = json.dumps(kw["messages"], ensure_ascii=False)
            if "quanto custa" in texto and "pagamento" not in texto:
                primeira_no_modelo.set()
                assert libera_primeira.wait(5)
                d = decisao(["Pra 4h fica R$ 200."])
            else:
                d = decisao(["Pode ser Pix ou boleto."])
            self.chamadas.append(kw)
            return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(d))])

    cli = ClienteLento([])
    servidor._agente = AgenteAspa(cliente=cli, documento="doc", verificar_area=lambda c: {})
    res = {}
    t = threading.Thread(target=lambda: res.setdefault("a", servidor._processar_em_fila(corpo("quanto custa?"))))
    t.start()
    assert primeira_no_modelo.wait(5)
    inicio = time.monotonic()
    b = servidor._processar_em_fila(corpo("e aceitam cartão de pagamento?"))
    assert time.monotonic() - inicio < 2  # nao esperou a primeira
    assert b["messages"][0]["text"].startswith("Pode ser Pix")
    enviado = json.dumps(cli.chamadas[-1]["messages"], ensure_ascii=False)
    assert "quanto custa?" in enviado and "várias mensagens seguidas" in enviado
    libera_primeira.set(); t.join(5)
    textos = [x["texto"] for x in servidor._ULTIMO_CTX["5531999990000"]["historico"]]
    assert sorted(textos) == sorted(["quanto custa?", "Pra 4h fica R$ 200.",
                                     "e aceitam cartão de pagamento?", "Pode ser Pix ou boleto."])
    assert "_novas" not in servidor._ULTIMO_CTX["5531999990000"]


def _area_contagem(cep):
    return {"cep": cep, "cidade": "Contagem", "bairro": "Eldorado", "rua": "Rua Teste",
            "resultado": "nossa", "unidade": "Contagem", "motivo": "Contagem é toda nossa"}


def test_cep_so_em_digitos_em_mensagem_separada():
    import servidor
    servidor._ULTIMO_CTX.clear(); servidor._VERSAO.clear(); servidor._EM_VOO.clear()
    velho = {"v": 1, "phone": "5531999990000", "historico": [{"de": "cliente", "texto": "31310490"}],
             "pedido": {}, "area": {"cep": "31310490", "resultado": "conferir", "motivo": "falha"},
             "ultima_em": __import__("time").time()}
    cli = ClienteFalso([decisao(["Pode mandar!"]), decisao(["Contagem, atendemos sim!"])])
    servidor._agente = AgenteAspa(cliente=cli, documento="doc", verificar_area=_area_contagem)
    servidor._processar_em_fila(corpo("consulte este cep", context=velho))
    r = servidor._processar_em_fila(corpo("32220060", context=velho))
    assert r["context"]["area"]["cep"] == "32220060" and r["context"]["area"]["resultado"] == "nossa"
    enviado = json.dumps(cli.chamadas[-1]["messages"], ensure_ascii=False)
    assert enviado.count("32220060") >= 2 and "Rua Teste" in enviado
    assert "_area_nova" not in r["context"]


def test_cep_em_rajada_nao_e_apagado_pela_mensagem_anterior():
    """A 1a mensagem (sem CEP) termina DEPOIS da 2a (com CEP): a area nova tem de ficar."""
    import threading
    import servidor
    servidor._ULTIMO_CTX.clear(); servidor._VERSAO.clear(); servidor._EM_VOO.clear()
    velho = {"v": 1, "phone": "5531999990000", "historico": [], "pedido": {},
             "area": {"cep": "31310490", "resultado": "conferir"}, "ultima_em": __import__("time").time()}
    no_modelo, libera = threading.Event(), threading.Event()

    class Cli(ClienteFalso):
        def _create(self, **kw):
            texto = json.dumps(kw["messages"], ensure_ascii=False)
            if "32220060" not in texto:
                no_modelo.set(); assert libera.wait(5)
                d = decisao(["Pode mandar!"])
            else:
                d = decisao(["Contagem, atendemos sim!"])
            self.chamadas.append(kw)
            return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(d))])

    servidor._agente = AgenteAspa(cliente=Cli([]), documento="doc", verificar_area=_area_contagem)
    t = threading.Thread(target=servidor._processar_em_fila, args=(corpo("consulte este cep", context=velho),))
    t.start(); assert no_modelo.wait(5)
    servidor._processar_em_fila(corpo("32220060", context=velho))
    libera.set(); t.join(5)
    final = servidor._ULTIMO_CTX["5531999990000"]
    assert final["area"]["cep"] == "32220060"


def test_cep_de_contagem_mesmo_sem_consulta():
    from area import verificar_cep
    r = verificar_cep("32220060", consultar=lambda c: None)
    assert r["resultado"] == "nossa" and r["cidade"] == "Contagem"
    r = verificar_cep("30130150", consultar=lambda c: None)
    assert r["resultado"] == "conferir" and r["cidade"] == "Belo Horizonte"


def test_promessa_de_retorno_passa_para_a_equipe():
    cli = ClienteFalso([decisao(["Vou conferir se esse endereço fica com a gente e te retorno aqui."])])
    out = AgenteAspa(cliente=cli, documento="doc", verificar_area=lambda c: {}).processar(corpo("atende o João Pinheiro?"))
    assert out["variable"] == "humano" and out["context"]["resumo_para_equipe"]


def test_promessa_com_pergunta_continua_a_conversa():
    cli = ClienteFalso([decisao(["A equipe confere a agenda da Francisca e te retorno aqui. Prefere manhã ou tarde?"])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("a Francisca pode terça?"))
    assert not out.get("variable")


def test_area_consultada_com_regra_antiga_e_conferida_de_novo():
    import time
    velho = {"v": 1, "phone": "5531999990000", "historico": [{"de": "cliente", "texto": "30530020"}],
             "pedido": {}, "area": {"cep": "30530020", "resultado": "neutra"}, "ultima_em": time.time()}
    chamadas = []
    def area(c):
        chamadas.append(c)
        return {"cep": c, "resultado": "outra_unidade", "unidade": "Maria Brasileira Prado"}
    cli = ClienteFalso([decisao(["Esse endereço é da unidade Prado."])])
    out = AgenteAspa(cliente=cli, documento="doc", verificar_area=area).processar(corpo("tem certeza?", context=velho))
    assert chamadas == ["30530020"] and out["context"]["area"]["resultado"] == "outra_unidade"


def test_chave_pix_vai_sozinha():
    cli = ClienteFalso([decisao(["Pode pagar no Pix, a chave é 896c1503-a323-4ad9-9d6c-b7367f7da6ae. Me manda o comprovante aqui."])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("como pago?"))
    textos = [m["text"] for m in out["messages"]]
    assert textos[-1] == "896c1503-a323-4ad9-9d6c-b7367f7da6ae" and "896c" not in textos[0]


def test_nome_guardado_nao_pergunta_de_novo():
    import time
    velho = {"v": 1, "phone": "5531999990000", "historico": [{"de": "cliente", "texto": "oi"}],
             "pedido": {"nome": "Carla"}, "transferido": "orcamento", "ultima_em": time.time() - 13 * 3600}
    cli = ClienteFalso([decisao(["Oi, Carla! Tudo bem?"])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("oi", context=velho))
    enviado = json.dumps(cli.chamadas[0]["messages"], ensure_ascii=False)
    assert "JÁ É CONHECIDO" in enviado and "Carla" in enviado
    assert out["context"]["cliente_nome"] == "Carla"


def test_tira_abertura_de_robo_e_excesso_de_emoji():
    cli = ClienteFalso([decisao(["Perfeito, Carla! Aí é a diária de 6h, R$ 245 😊", "Seria só uma vez? 🙏"])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("60 m²"))
    assert [m["text"] for m in out["messages"]] == ["Aí é a diária de 6h, R$ 245 😊", "Seria só uma vez?"]


def test_webhook_de_historico_guarda_formato_sem_conteudo():
    import servidor
    from fastapi.testclient import TestClient
    servidor.TOKEN = "t"
    c = TestClient(servidor.app)
    assert c.post("/aspa/historico", json={"x": 1}).status_code == 401
    r = c.post("/aspa/historico", json={"contact": {"phone": "5531999990000"}, "messages": [{"text": "segredo"}]},
               headers={"Authorization": "Bearer t"})
    assert r.status_code == 200
    diag = json.dumps(c.get("/diagnostico").json(), ensure_ascii=False)
    assert "segredo" not in diag and "lista com 1 itens" in diag


def test_convite_de_avaliacao_com_qr_code():
    cli = ClienteFalso([decisao(["[CONVITE_AVALIACAO]"])])
    c = corpo("adorei a faxina!")
    c["_url_base"] = "https://agente.exemplo"
    c["context"] = {"v": 1, "phone": "5531999990000", "historico": [{"de": "cliente", "texto": "oi"}],
                    "pedido": {"cidade": "Contagem"}, "ultima_em": __import__("time").time()}
    out = AgenteAspa(cliente=cli, documento="doc").processar(c)
    msgs = out["messages"]
    assert msgs[0]["attachment"] == "https://agente.exemplo/arte/arte-avaliacao-contagem.png"
    assert "writereview?placeid=ChIJreqau62" in msgs[0]["text"] and "R$ 25 de desconto" in msgs[0]["text"]


def test_dados_sensiveis_saem_mascarados():
    cli = ClienteFalso([decisao(["Confirma: CPF 529.982.247-25, e-mail joao.silva@gmail.com, tel (31) 98877-6655?"])])
    out = AgenteAspa(cliente=cli, documento="Unidade Prado: (31) 99810-6001").processar(corpo("pode confirmar meus dados?"))
    t = out["messages"][0]["text"]
    assert "529.***.***-25" in t and "j***@gmail.com" in t and "(31) ****-6655" in t
    from agente import mascarar_dados_sensiveis
    assert "(31) 99810-6001" in mascarar_dados_sensiveis("liga na Prado: (31) 99810-6001")


def test_aviso_de_privacidade_so_na_primeira_resposta_do_contato(monkeypatch):
    import agente
    monkeypatch.setattr(agente, "AVISO_PRIVACIDADE", "AVISO-LGPD")
    cli = ClienteFalso([decisao(["Oi! Como posso te chamar?"]), decisao(["Qual o bairro?"])])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("Oi"))
    assert out1["messages"] == [{"text": "Oi! Como posso te chamar?\n\nAVISO-LGPD"}]
    out2 = ag.processar(corpo("Carla", context=out1["context"]))
    assert all("AVISO-LGPD" not in m["text"] for m in out2["messages"])
    # conversa nova do mesmo contato não repete o aviso
    novo = agente.iniciar_conversa_se_preciso({**out2["context"], "ultima_em": 1}, "5531", 10**10)
    assert novo["privacidade_avisada"] is True


def test_tira_oferta_de_ajuda():
    from agente import _menos_robo
    assert _menos_robo(["Oi, boa tarde! Aqui é da Maria Brasileira. Em que posso te ajudar?"], []) == [
        "Oi, boa tarde! Aqui é da Maria Brasileira."]
    assert _menos_robo(["Fica R$ 245. Posso te ajudar em mais alguma coisa?"], []) == ["Fica R$ 245."]
    assert _menos_robo(["Como posso ajudar?"], []) == ["Como posso ajudar?"]  # sozinha, não some
    assert _menos_robo(["Como posso te chamar?"], []) == ["Como posso te chamar?"]


def test_desfecho_favoravel_transfere_com_quadro():
    cli = ClienteFalso([decisao(["Ótimo!"], nome="Ana", servico="diária 6h", tamanho="70 m²", data_desejada="terça",
                                endereco="Rua A, 10, Eldorado, Contagem")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("combinado, pode agendar"))
    assert out["variable"] == "orcamento"
    assert out["summary"].startswith("📋 RESUMO DO AGENTE") and "diária 6h" in out["summary"]
    assert "summary" not in json.dumps(out["messages"])  # quadro nunca vai ao cliente


def test_combinado_sem_servico_nao_transfere():
    cli = ClienteFalso([decisao(["Qual serviço você quer?"])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("combinado"))
    assert not out.get("variable")


def test_endereco_de_atendimento_anterior_nao_e_pedido_de_novo(monkeypatch):
    import agente as _agm
    monkeypatch.setattr(_agm, "_concluido_depois", lambda *a: True)
    cli = ClienteFalso([decisao(["Já estou passando pra agendar."], destino="orcamento", servico="diária 6h",
                                endereco="Rua Pernambuco, 100, ap 2, Savassi, BH", bairro="Savassi", cidade="Belo Horizonte"),
                        decisao(["É no mesmo endereço, na Rua Pern***, no Savassi?"])])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("pode agendar"))
    out2 = ag.processar(corpo("quero outra diária", context=out1["context"]))
    ctx = out2["context"]
    assert ctx["conhecidos"]["endereco"].startswith("Rua Pernambuco")
    enviado = json.dumps(cli.chamadas[1], ensure_ascii=False)
    assert "DADOS JÁ CONHECIDOS" in enviado and "Rua Pernambuco, 100" in enviado


def test_mensagem_repetida_na_rajada_e_detectada():
    from servidor import _repetida
    ja = ["Rua Cruzeiro do ***, 390, Jardim Industrial, Contagem. Isso?"]
    assert _repetida("Rua Cruzeiro do ***, 390, Jardim Industrial, Contagem. Está certo?", ja)
    assert not _repetida("Qual o serviço: limpeza da casa ou passadoria?", ja)


def test_preferencias_do_cliente_sao_lembradas_e_sugeridas(monkeypatch):
    import agente as _agm
    monkeypatch.setattr(_agm, "_concluido_depois", lambda *a: True)
    cli = ClienteFalso([decisao(["Ótimo! Já estou passando para agendar."], destino="orcamento", servico="diária 6h",
                                turno="manhã", profissional="Evelyn", endereco="Rua A, 10, Eldorado, Contagem"),
                        decisao(["A diária de 6h de manhã, como da última vez?"])])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("pode agendar"))
    out2 = ag.processar(corpo("quero outra diária", context=out1["context"]))
    ant = out2["context"]["conhecidos"]["pedidos_anteriores"]
    assert ant[-1] == {"servico": "diária 6h", "turno": "manhã", "profissional": "Evelyn"}
    assert "SUGIRA o mais frequente" in json.dumps(cli.chamadas[1], ensure_ascii=False)


def test_foto_vai_para_o_modelo_e_analise_vai_so_para_a_equipe():
    d = decisao(["Pelas fotos, parece uns 70 m². A diária de 6h deve atender. Confirma o tamanho?"])
    d["analise_foto"] = "Apartamento ~70 m² (confiança média), sujeira leve; sugerir 6h."
    d2 = decisao(["Ótimo! Já estou passando para agendar."], destino="orcamento", servico="diária 6h")
    cli = ClienteFalso([d, d2])
    ag = AgenteAspa(cliente=cli, documento="doc")
    out1 = ag.processar(corpo("", tipo="image", attachment={"url": "https://exemplo/foto.jpg"}))
    enviado = json.dumps(cli.chamadas[0]["messages"], ensure_ascii=False)
    assert '"type": "image"' in enviado and "https://exemplo/foto.jpg" in enviado
    assert "~70 m²" not in json.dumps(out1["messages"], ensure_ascii=False)
    out2 = ag.processar(corpo("combinado", context=out1["context"]))
    assert "Análise da foto 1" in out2["summary"] and "~70 m²" in out2["summary"]


def test_mari_sem_assistente_virtual():
    from agente import INSTRUCOES, _menos_robo
    assert "Você é a Mari" in INSTRUCOES and "Aqui é a Mari, da Maria Brasileira" in INSTRUCOES
    assert _menos_robo(["Oi! Aqui é a Mari, assistente virtual da Maria Brasileira Contagem. Como posso te chamar?"], []) == [
        "Oi! Aqui é a Mari da Maria Brasileira Contagem. Como posso te chamar?"]
    assert _menos_robo(["Sou a Mari, sua atendente virtual."], []) == ["Sou a Mari."]


def test_fechamento_com_encaminhar_e_despedida_transfere():
    # caso Rafaelly (14/12): "Vou encaminhar o agendamento ... e confirmo aqui" + "Ótima tarde para você!" ficava sem transferir
    msgs = ["Pix então. Vou encaminhar o agendamento para terça, 15/12, e confirmo aqui.", "Ótima tarde para você!"]
    cli = ClienteFalso([decisao(msgs, servico="limpeza residencial")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("Pix"))
    assert out.get("variable") == "orcamento" and out.get("summary")
    d = decisao(["Ótima tarde para você!"], servico="limpeza residencial")
    out = AgenteAspa(cliente=ClienteFalso([d]), documento="doc").processar(corpo("obrigada"))
    assert out.get("variable") == "orcamento"
    d = decisao(["Qual dia fica melhor?"], servico="limpeza residencial")
    out = AgenteAspa(cliente=ClienteFalso([d]), documento="doc").processar(corpo("quero limpeza"))
    assert "variable" not in out


def test_encerrada_pelo_contexto_transfere_sem_frase_especial():
    d = {**decisao(["Prontinho, fica para terça."], servico="limpeza residencial"), "conversa_encerrada": True}
    out = AgenteAspa(cliente=ClienteFalso([d]), documento="doc").processar(corpo("ok"))
    assert out.get("variable") == "orcamento"
    d = {**decisao(["Qual o tamanho?"], servico="limpeza residencial"), "conversa_encerrada": True}
    out = AgenteAspa(cliente=ClienteFalso([d]), documento="doc").processar(corpo("ok"))
    assert "variable" not in out  # ainda perguntou algo: segue


def test_retomada_no_dia_seguinte_transfere_e_nao_recumprimenta():
    # caso Liniker (14/12): conversa parada desde ontem, cliente: "pode confirmar o agendamento"
    import time as _t
    import agente as _ag
    d1 = decisao(["Para terça, 6h, R$ 245. Posso confirmar?"], servico="limpeza residencial", data_desejada="terça")
    ag = AgenteAspa(cliente=ClienteFalso([d1]), documento="doc")
    out = ag.processar(corpo("quero limpeza terça"))
    ctx = out["context"]
    ctx["ultima_em"] = _t.time() - 20 * 3600  # parada ha 20 h (> 12 h: conversa nova)
    d2 = decisao(["Oi, Liniker! Tudo bem? Já estou encaminhando para confirmar o agendamento e te retorno por aqui."])
    out = AgenteAspa(cliente=ClienteFalso([d2]), documento="doc").processar(corpo("perfeito pode confirmar o agendamento", context=ctx))
    assert out.get("variable") == "orcamento"
    assert out["context"]["pedido"]["servico"] == "limpeza residencial"
    assert _ag.tem_pergunta(["Oi! Tudo bem por aí? Já encaminhei."]) is False
    assert _ag._menos_robo(["Oi, Liniker! Tudo bem por aí? Em que dia você quer?"], [{"de": "agente", "texto": "x"}]) == ["Em que dia você quer?"]


def test_mensagem_logo_apos_transferir_nao_zera_a_conversa(monkeypatch):
    monkeypatch.setenv("AGENTE_SILENCIO_APOS_TRANSFERENCIA", "0")
    # caso Liniker (14/12): Aspa nao encerrou o bot; "ok, pode confirmar" logo depois recomecava do zero
    d1 = decisao(["Estou encaminhando para confirmar o agendamento e te retorno por aqui."], servico="limpeza residencial",
                 data_desejada="quarta 16/12")
    out = AgenteAspa(cliente=ClienteFalso([d1]), documento="doc").processar(corpo("pode"))
    assert out.get("variable") == "orcamento"
    cli = ClienteFalso([decisao(["Já está com a equipe."])])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("ok, pode confirmar", context=out["context"]))
    ctx = out["context"]
    assert ctx["pedido"]["data_desejada"] == "quarta 16/12" and len(ctx["historico"]) >= 4
    assert "já foi encaminhada" in json.dumps(cli.chamadas[0], ensure_ascii=False)
    assert out.get("variable") == "orcamento"


def test_sem_conclusao_no_aspa_continua_a_mesma_conversa_sem_limite_de_tempo(monkeypatch):
    import agente as mod
    monkeypatch.setattr(mod, "_concluido_depois", lambda *a: False)
    d1 = decisao(["Estou encaminhando para confirmar o agendamento."], servico="limpeza residencial")
    out = AgenteAspa(cliente=ClienteFalso([d1]), documento="doc").processar(corpo("pode"))
    out["context"]["ultima_em"] -= 3 * 3600  # 3 h depois, sem o Aspa concluir
    out = AgenteAspa(cliente=ClienteFalso([decisao(["Já está com a equipe."])]), documento="doc").processar(
        corpo("ok", context=out["context"]))
    assert "anterior" not in out["context"] and out.get("variable") == "orcamento"


def test_fora_da_area_encerra_direto(monkeypatch):
    monkeypatch.delenv("AGENTE_VARIABLE_FORA_AREA", raising=False)
    cli = ClienteFalso([decisao(["Esse bairro é atendido pela unidade Prado: (31) 0000-0000."], destino="fora_area",
                                resumo="bairro de outra unidade")])
    out = AgenteAspa(cliente=cli, documento="doc").processar(corpo("moro no Padre Eustáquio"))
    assert out["variable"] == "encerrar" and out["context"]["transferido"] == "fora_area"
    assert "Fora da área" in out["summary"]


def test_depois_de_transferir_fica_em_silencio(monkeypatch):
    # caso 18/12: cliente fechou, Mari passou para a equipe e respondeu de novo ao "Combinado, fico aguardando"
    monkeypatch.delenv("AGENTE_SILENCIO_APOS_TRANSFERENCIA", raising=False)
    d1 = decisao(["Já estou passando para agendar."], destino="orcamento", servico="diária 6h")
    out = AgenteAspa(cliente=ClienteFalso([d1]), documento="doc").processar(corpo("pode agendar"))
    assert out["variable"] == "orcamento"
    cli = ClienteFalso([])
    out2 = AgenteAspa(cliente=cli, documento="doc").processar(corpo("Combinado, fico aguardando", context=out["context"]))
    assert len(out2["messages"]) == 1 and out2["variable"] == "orcamento" and not cli.chamadas
    assert {"de": "cliente", "texto": "Combinado, fico aguardando"} in out2["context"]["historico"]
    out3 = AgenteAspa(cliente=cli, documento="doc").processar(corpo("obrigada", context=out2["context"]))
    assert out3["messages"] == [] and out3["variable"] == "orcamento" and not cli.chamadas
