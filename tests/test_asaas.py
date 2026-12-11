"""Reenvio de boleto/Pix pelo Asaas, sem chamar o Claude nem o Asaas."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ["AGENTE_CLIMA"] = "0"
os.environ.pop("GOOGLE_MAPS_KEY", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

import asaas  # noqa: E402
from agente import AgenteAspa, MENSAGEM_COBRANCA_FALHA  # noqa: E402

CPF = "529.982.247-25"  # CPF de exemplo valido (gerador)
WHATS = "5531999990000"
PIX = "00020101021226820014br.gov.bcb.pix2560qrpix.exemplo"
LINHA = "23793.38128 60000.000003 00000.000400 1 84340000024500"
PEDIDO = {"nome": "", "unidade": "", "servico": "", "tipo_espaco": "", "bairro": "", "cidade": "",
          "tamanho": "", "data_desejada": "", "empresa": "", "fotos_recebidas": 0, "endereco": ""}


@pytest.fixture(autouse=True)
def chave(monkeypatch):
    monkeypatch.setenv("ASAAS_API_KEY", "$aact_hmlg_teste")
    monkeypatch.setenv("ASAAS_AMBIENTE", "sandbox")


class Modelo:
    def __init__(self, decisoes):
        self.decisoes, self.chamadas = list(decisoes), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.chamadas.append(kw)
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps(self.decisoes.pop(0)))])


FICHA_PIX = "💰 Segue o Pix (o código copia e cola vem logo abaixo):\n\nEmissor: MB Contagem Conservação e Cuidados Ltda\nNúmero: 4521\nVencimento: 15/12/2026\nValor: R$ 245,00\nLink: https://sandbox.asaas.com/i/1"


def dec(msgs, acao="", cpf="", numero=0, forma="", destino="continuar"):
    return {"mensagens": msgs, "destino": destino, "resumo_para_equipe": "", "pedido": PEDIDO,
            "consulta_mapa": {"tipo": "", "origem": "", "destino": ""},
            "consulta_cobranca": {"acao": acao, "cpf_cnpj": cpf, "numero": numero, "forma": forma}}


class AsaasFalso:
    def __init__(self, resultado=None, pix=PIX, linha=LINHA):
        self.resultado = resultado or {"resultado": "ok", "cobrancas": [{
            "id": "pay_1", "valor": 245.0, "numero": "4521", "vencimento": "2026-12-15", "descricao": "Diária 6h",
            "vencida": False, "forma": "BOLETO", "link_boleto": "https://sandbox.asaas.com/b/pdf/1",
            "link_fatura": "https://sandbox.asaas.com/i/1"}],
            "notas": [{"numero_nf": "123", "valor": 245.0, "emissao": "2026-12-05", "descricao": "Diária",
                       "link_pdf": "https://sandbox.asaas.com/nf/123.pdf"}]}
        self.pix, self.linha, self.buscas = pix, linha, []

    def buscar_cobrancas(self, doc, phone):
        self.buscas.append((doc, phone))
        return self.resultado

    def pix_copia_e_cola(self, _id):
        if isinstance(self.pix, Exception):
            raise self.pix
        return self.pix

    def linha_digitavel(self, _id):
        return self.linha


def corpo(texto, context=None):
    return {"message": {"type": "text", "text": texto}, "phone": WHATS, "context": context}


def agente(decisoes, falso=None):
    return AgenteAspa(cliente=Modelo(decisoes), documento="doc", verificar_area=lambda c: {},
                      clima=None, mapas=lambda *a: "", cobrancas=falso or AsaasFalso())


# --- funcoes do modulo ---

def test_documentos():
    assert asaas.cpf_valido(CPF)
    assert not asaas.cpf_valido("111.111.111-11")
    assert not asaas.cpf_valido("31999990000")  # telefone nao passa como CPF
    assert asaas.cnpj_valido("11.222.333/0001-81")
    assert asaas.mascarar_documentos(f"meu cpf {CPF}") == "meu cpf 529.***.***-25"
    assert asaas.mascarar_documentos("cep 30140071 tel 31999990000") == "cep 30140071 tel 31999990000"


def test_telefone_confere():
    assert asaas.telefone_confere(WHATS, "(31) 99999-0000")
    assert asaas.telefone_confere("553199990000", "31999990000")  # sem o 9 extra
    assert not asaas.telefone_confere(WHATS, "31988887777", None)
    assert not asaas.telefone_confere(WHATS)


def test_chave_de_outro_ambiente_desliga(monkeypatch):
    assert asaas.ligado()
    monkeypatch.setenv("ASAAS_API_KEY", "$aact_prod_x")
    assert not asaas.ligado()
    monkeypatch.setenv("ASAAS_AMBIENTE", "producao")
    assert asaas.ligado()


def test_buscar_exige_telefone_do_cadastro(monkeypatch):
    chamadas = []

    def get(caminho, params=None):
        chamadas.append((caminho, params))
        if caminho == "/customers":
            return {"data": [{"id": "cus_1", "mobilePhone": "31988887777", "phone": None}]}
        raise AssertionError("nao deveria listar cobrancas")
    monkeypatch.setattr(asaas, "_get", get)
    assert asaas.buscar_cobrancas(CPF, WHATS) == {"resultado": "nao_confere"}
    assert chamadas[0][1]["cpfCnpj"] == "52998224725"


def test_buscar_lista_pendentes_e_vencidas(monkeypatch):
    def get(caminho, params=None):
        if caminho == "/customers":
            return {"data": [{"id": "cus_1", "mobilePhone": "31999990000"}]}
        if caminho == "/invoices":
            assert params == {"customer": "cus_1", "status": "AUTHORIZED", "limit": 20}
            return {"data": [{"number": "1", "effectiveDate": "2026-11-01", "value": 200, "pdfUrl": "https://n1"},
                             {"number": "2", "effectiveDate": "2026-12-01", "value": 245, "pdfUrl": "https://n2"},
                             {"number": "3", "effectiveDate": "2026-12-02", "value": 245, "pdfUrl": None}]}
        if params["status"] == "OVERDUE":
            return {"data": [{"id": "pay_old", "value": 200, "dueDate": "2026-11-30", "status": "OVERDUE",
                              "billingType": "PIX"}]}
        return {"data": [{"id": "pay_new", "value": 245, "dueDate": "2026-12-15", "status": "PENDING",
                          "billingType": "BOLETO", "bankSlipUrl": "https://b"}]}
    monkeypatch.setattr(asaas, "_get", get)
    r = asaas.buscar_cobrancas(CPF, WHATS)
    assert r["resultado"] == "ok"
    assert [c["id"] for c in r["cobrancas"]] == ["pay_old", "pay_new"]
    assert r["cobrancas"][0]["vencida"] is True
    assert [n["link_pdf"] for n in r["notas"]] == ["https://n2", "https://n1"]  # recente primeiro, sem PDF fica fora


def test_sem_permissao_de_notas_mantem_cobrancas(monkeypatch):
    def get(caminho, params=None):
        if caminho == "/customers":
            return {"data": [{"id": "cus_1", "mobilePhone": "31999990000"}]}
        if caminho == "/invoices":
            raise RuntimeError("403")
        return {"data": [{"id": "pay_1", "value": 245, "dueDate": "2026-12-15", "status": params["status"]}]}
    monkeypatch.setattr(asaas, "_get", get)
    r = asaas.buscar_cobrancas(CPF, WHATS)
    assert r["resultado"] == "ok" and r["notas"] is None and len(r["cobrancas"]) == 2


def test_buscar_cpf_invalido_nem_consulta(monkeypatch):
    monkeypatch.setattr(asaas, "_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    assert asaas.buscar_cobrancas("123", WHATS) == {"resultado": "nao_confere"}


# --- fluxo no agente ---

def test_reenvia_pix_sozinho_e_mascara_cpf():
    falso = AsaasFalso()
    ag = agente([dec([], acao="buscar", cpf=CPF),
                 dec(["Segue o Pix da de 15/12, R$ 245,00:", "outra"], acao="enviar", numero=1, forma="pix")], falso)
    saida = ag.processar(corpo(f"{CPF} quero o pix"))
    assert [m["text"] for m in saida["messages"]] == [FICHA_PIX, PIX]
    assert "variable" not in saida
    assert falso.buscas == [("52998224725", WHATS)]
    estado = ag.cliente.chamadas[1]["messages"][-1]["content"][-1]["text"]
    assert "15/12/2026, R$ 245,00" in estado and "pay_1" not in estado
    hist = json.dumps(saida["context"]["historico"], ensure_ascii=False)
    assert "529.***.***-25" in hist and "52998224725" not in hist and "982.247" not in hist


def test_boleto_vai_com_link_e_linha_separada():
    ag = agente([dec([], acao="buscar", cpf=CPF),
                 dec(["Aqui está:"], acao="enviar", numero=1, forma="boleto")])
    textos = [m["text"] for m in ag.processar(corpo(CPF))["messages"]]
    assert textos == ["💰 Segue o boleto (a linha digitável vem logo abaixo):\n\nEmissor: MB Contagem Conservação e Cuidados Ltda\nNúmero: 4521\nVencimento: 15/12/2026\nValor: R$ 245,00\nLink: https://sandbox.asaas.com/b/pdf/1", LINHA]


def test_enviar_em_outra_mensagem_usa_lista_guardada():
    ag = agente([dec(["Prefere boleto ou Pix?"], acao="buscar", cpf=CPF)])
    ag.cliente.decisoes.insert(0, dec([], acao="buscar", cpf=CPF))
    ctx = ag.processar(corpo(CPF))["context"]
    ag.cliente.decisoes.append(dec(["Segue:"], acao="enviar", numero=1, forma="pix"))
    saida = ag.processar(corpo("pix", ctx))
    assert [m["text"] for m in saida["messages"]] == [FICHA_PIX, PIX]


def test_falha_no_codigo_vai_para_financeiro():
    ag = agente([dec([], acao="buscar", cpf=CPF), dec(["Segue:"], acao="enviar", numero=1, forma="pix")],
                AsaasFalso(pix=RuntimeError("asaas fora")))
    saida = ag.processar(corpo(CPF))
    assert [m["text"] for m in saida["messages"]] == [MENSAGEM_COBRANCA_FALHA]
    assert saida["variable"] == "financeiro"


def test_numero_fora_da_lista_nao_envia():
    ag = agente([dec([], acao="buscar", cpf=CPF), dec(["Segue:"], acao="enviar", numero=3, forma="pix")])
    saida = ag.processar(corpo(CPF))
    assert saida["variable"] == "financeiro" and PIX not in json.dumps(saida)


def test_nao_confere_nao_guarda_lista():
    falso = AsaasFalso(resultado={"resultado": "nao_confere"})
    ag = agente([dec([], acao="buscar", cpf=CPF),
                 dec(["Já deixei anotado pro financeiro te mandar aqui."], destino="financeiro")], falso)
    saida = ag.processar(corpo(CPF))
    estado = ag.cliente.chamadas[1]["messages"][-1]["content"][-1]["text"]
    assert "resultado nao_confere" in estado
    assert saida["variable"] == "financeiro" and "lista" not in saida["context"]["cobranca"]


def test_limite_de_documentos_por_conversa():
    outro1, outro2 = "11144477735", "39053344705"
    falso = AsaasFalso(resultado={"resultado": "nao_confere"})
    ag = agente([dec([], acao="buscar", cpf=CPF), dec(["?"]),
                 dec([], acao="buscar", cpf=outro1), dec(["?"]),
                 dec([], acao="buscar", cpf=outro2), dec(["?"])], falso)
    ctx = ag.processar(corpo(CPF))["context"]
    ctx = ag.processar(corpo(outro1, ctx))["context"]
    ag.processar(corpo(outro2, ctx))
    assert len(falso.buscas) == 2


def test_desligado_sem_chave(monkeypatch):
    monkeypatch.delenv("ASAAS_API_KEY")
    falso = AsaasFalso()
    ag = agente([dec(["Anotado pro financeiro."], acao="buscar", cpf=CPF, destino="financeiro")], falso)
    saida = ag.processar(corpo(CPF))
    assert falso.buscas == [] and saida["variable"] == "financeiro"
    assert "DESLIGADO" in ag.cliente.chamadas[0]["messages"][-1]["content"][-1]["text"]


def test_reenvia_nota_fiscal():
    ag = agente([dec([], acao="buscar", cpf=CPF), dec(["Segue a nota de 05/12:"], acao="enviar", numero=1, forma="nota")])
    saida = ag.processar(corpo(f"{CPF} me manda a nota"))
    assert [m["text"] for m in saida["messages"]] == ["💰 Segue a nota fiscal:\n\nEmissor: MB Contagem Conservação e Cuidados Ltda\nNúmero: 123\nEmissão: 05/12/2026\nValor: R$ 245,00\nLink: https://sandbox.asaas.com/nf/123.pdf"]
    estado = ag.cliente.chamadas[1]["messages"][-1]["content"][-1]["text"]
    assert "N1) nº 123, emitida 05/12/2026, R$ 245,00" in estado and "nf/123" not in estado


def test_nota_indisponivel_vai_para_financeiro():
    falso = AsaasFalso()
    falso.resultado = {**falso.resultado, "notas": None}
    ag = agente([dec([], acao="buscar", cpf=CPF), dec(["Segue:"], acao="enviar", numero=1, forma="nota")], falso)
    saida = ag.processar(corpo(CPF))
    assert "indisponível" in ag.cliente.chamadas[1]["messages"][-1]["content"][-1]["text"]
    assert saida["variable"] == "financeiro"


def test_diagnostico_sem_dados_pessoais(monkeypatch):
    def get(caminho, params=None):
        if caminho == "/customers" and params.get("cpfCnpj"):
            return {"data": [{"id": "cus_1", "mobilePhone": "(31) 99999-0000"}]}
        if caminho == "/customers":
            return {"totalCount": 3}
        if caminho == "/invoices":
            return {"totalCount": 0}
        return {"data": [{"status": "RECEIVED"}, {"status": "PENDING"}]}
    monkeypatch.setattr(asaas, "_get", get)
    d = asaas.diagnostico(CPF)
    assert d["ligado"] and d["clientes_na_conta"] == 3
    assert d["cadastros"] == [{"removido": False, "celular_final": "0000", "telefone_final": "",
                               "cobrancas_por_status": {"RECEIVED": 1, "PENDING": 1}, "notas_fiscais": 0}]
    assert "cus_1" not in json.dumps(d)


def test_diagnostico_chave_de_outro_ambiente(monkeypatch):
    monkeypatch.setenv("ASAAS_API_KEY", "$aact_prod_x")
    d = asaas.diagnostico()
    assert d["chave_configurada"] and not d["chave_e_do_ambiente"] and not d["ligado"]


def test_rotas_de_diagnostico(monkeypatch):
    import servidor
    from fastapi.testclient import TestClient
    monkeypatch.setattr(servidor, "PAINEL_SENHA", "s3")
    monkeypatch.setattr(asaas, "_get", lambda c, p=None: {"totalCount": 1, "data": []})
    cli = TestClient(servidor.app)
    assert cli.get("/diagnostico").json()["asaas"]["ligado"] is True
    assert cli.get("/teste-asaas").status_code == 401
    assert cli.get("/teste-asaas?cpf=" + CPF, auth=("x", "s3")).json()["cadastros"] == []


def test_cpf_em_mensagem_anterior_vale_mesmo_mascarado():
    falso = AsaasFalso()
    ag = agente([dec(["Anotado! E o que precisa?"]),
                 dec([], acao="buscar", cpf="529.***.***-25"),
                 dec(["Segue:"], acao="enviar", numero=1, forma="pix")], falso)
    ctx = ag.processar(corpo(f"meu cpf é {CPF}"))["context"]
    assert "52998224725" not in json.dumps(ctx["historico"])
    saida = ag.processar(corpo("me manda o pix do boleto", ctx))
    assert falso.buscas == [("52998224725", WHATS)]
    assert [m["text"] for m in saida["messages"]] == [FICHA_PIX, PIX]


def test_telefone_vem_do_contact():
    import servidor
    assert servidor._telefone_do_corpo({"phone": "5531999994033"}) == ("5531999994033", "phone")
    assert servidor._telefone_do_corpo({"contact": {"name": "Dé", "phone": "+55 (31) 99999-4033"}}) == (
        "5531999994033", "contact.phone")
    assert servidor._telefone_do_corpo({"contact": {"nome": "Dé", "numeroWhats": "553199994033"}}) == (
        "553199994033", "contact.numeroWhats")
    assert servidor._telefone_do_corpo({"contact": '{"number": "5531999994033"}'}) == ("5531999994033", "contact.number")
    assert servidor._telefone_do_corpo({"contact": "5531999994033"}) == ("5531999994033", "contact")
    assert servidor._telefone_do_corpo({"contact": {"name": "x"}}) == ("", "nao encontrado")


def test_aspa_usa_telefone_do_contact(monkeypatch):
    import servidor
    from fastapi.testclient import TestClient
    monkeypatch.setattr(servidor, "TOKEN", "t")
    monkeypatch.setattr(servidor, "MODO", "ia")
    vistos = []

    class Ag:
        def processar(self, corpo):
            vistos.append(corpo["phone"])
            return {"context": {}, "messages": [{"text": "ok"}]}
    monkeypatch.setattr(servidor, "agente", lambda: Ag())
    r = TestClient(servidor.app).post("/aspa", headers={"Authorization": "Bearer t"},
                                     json={"contact": {"phone": "5531999994033"}, "message": {"type": "text", "text": "oi"},
                                           "context": None})
    assert r.status_code == 200 and vistos == ["5531999994033"]
    assert servidor._ULTIMAS[-1]["telefone_veio_de"] == "contact.phone"


def test_fila_manda_os_dois_boletos_e_a_nota():
    falso = AsaasFalso()
    c2 = dict(falso.resultado["cobrancas"][0], id="pay_2", numero="4522", vencimento="2026-12-31")
    falso.resultado["cobrancas"].append(c2)
    d = dec(["Segue:"], acao="enviar", numero=1, forma="boleto")
    d["consulta_cobranca"]["envios"] = [{"numero": 1, "forma": "boleto"}, {"numero": 2, "forma": "boleto"},
                                        {"numero": 1, "forma": "nota"}]
    ag = agente([dec([], acao="buscar", cpf=CPF), d], falso)
    textos = [m["text"] for m in ag.processar(corpo(f"{CPF} quero os dois boletos e a nota"))["messages"]]
    assert len(textos) == 5
    assert "4521" in textos[0] and "4522" in textos[2] and "nota fiscal" in textos[4]


def test_fila_completa_boletos_pedidos_antes_quando_modelo_manda_so_a_nota():
    """Dé 11/12: pediu os boletos ("ambas") e a nota; o modelo pôs só a nota na fila."""
    falso = AsaasFalso()
    c2 = dict(falso.resultado["cobrancas"][0], id="pay_2", numero="4522", vencimento="2026-12-31")
    falso.resultado["cobrancas"].append(c2)
    ag = agente([dec([], acao="buscar", cpf=CPF), dec(["Qual?"]), dec(["Segue:"], acao="enviar", numero=1, forma="nota")], falso)
    r1 = ag.processar(corpo(f"{CPF} preciso dos boletos e da nota"))
    textos = [m["text"] for m in ag.processar(corpo("ambas", context=r1["context"]))["messages"]]
    assert len(textos) == 5
    tudo = " ".join(textos)
    assert "4521" in tudo and "4522" in tudo and "nota fiscal" in tudo


def test_fila_nao_reenvia_o_que_ja_foi_e_nao_adivinha_no_singular():
    from agente import _completar_fila
    import time as _t
    ctx = {"cobranca": {"lista": [{"id": "a"}, {"id": "b"}], "notas": [{"link_pdf": "x"}], "em": _t.time(),
                        "enviados": [["boleto", 1], ["boleto", 2]]},
           "historico": [{"de": "cliente", "texto": "manda os boletos"}], "_ultimo_cliente": "agora a nota"}
    assert _completar_fila(ctx, [{"numero": 1, "forma": "nota"}]) == [{"numero": 1, "forma": "nota"}]
    ctx["cobranca"]["enviados"] = []
    ctx["historico"] = [{"de": "cliente", "texto": "manda o boleto"}]
    ctx["_ultimo_cliente"] = "e a nota"
    assert _completar_fila(ctx, [{"numero": 1, "forma": "nota"}]) == [{"numero": 1, "forma": "nota"}]
    ctx["_ultimo_cliente"] = "já paguei os boletos, manda a nota"
    assert _completar_fila(ctx, []) == [{"numero": 1, "forma": "nota"}]


def test_responde_pergunta_feita_junto_com_o_pedido_de_nota():
    """Dé 11/12 15h28: "tenho algum pagamento em aberto? E me envia a última NF" -> só veio a NF."""
    falso = AsaasFalso()
    d = dec(["Você tem 1 boleto em aberto: 15/12, R$ 245,00. Quer que eu envie?"], acao="enviar", numero=1, forma="nota")
    ag = agente([dec([], acao="buscar", cpf=CPF), d], falso)
    textos = [m["text"] for m in ag.processar(corpo(f"{CPF} tenho pagamento em aberto? e me envia a última NF"))["messages"]]
    assert "em aberto" in textos[0] and "nota fiscal" in textos[1]
    d2 = dec(["Segue a nota:"], acao="enviar", numero=1, forma="nota")
    ag2 = agente([dec([], acao="buscar", cpf=CPF), d2], AsaasFalso())
    textos2 = [m["text"] for m in ag2.processar(corpo(f"{CPF} me manda a NF"))["messages"]]
    assert "nota fiscal" in textos2[0] and len(textos2) == 1
