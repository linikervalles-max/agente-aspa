"""CNPJ, feriados, vista do local e convite pos-servico (sem rede)."""

import json
import os
from datetime import date

from fastapi.testclient import TestClient

import cnpj
import feriados
import pos_servico_painel
import vista
from tests.test_agente import ClienteFalso, corpo, decisao  # noqa: F401

from agente import AgenteAspa, quadro_resumo

RECEITA = {"cnpj": "11222333000181", "razao_social": "PADARIA BOM PAO LTDA", "nome_fantasia": "BOM PAO",
           "descricao_situacao_cadastral": "ATIVA", "cnae_fiscal_descricao": "Padaria e confeitaria",
           "bairro": "ELDORADO", "municipio": "CONTAGEM", "uf": "MG", "logradouro": "RUA SECRETA",
           "numero": "99", "ddd_telefone_1": "3133334444", "email": "dono@x.com", "qsa": [{"nome_socio": "FULANO"}]}


def test_cnpj_resumo_sem_dado_sensivel():
    r = cnpj.consultar("11222333000181", buscar=lambda c: RECEITA)
    texto = json.dumps(r, ensure_ascii=False)
    assert r["razao_social"] == "Padaria Bom Pao Ltda" and r["cidade_da_sede"] == "Contagem/MG"
    for proibido in ("11222333", "SECRETA", "99", "3133", "dono@", "FULANO"):
        assert proibido not in texto
    assert "não encontrado" in cnpj.texto_para_o_modelo({})
    assert cnpj.texto_para_o_modelo(None) == ""


def test_agente_recebe_empresa_do_cnpj():
    cli = ClienteFalso([decisao(["Obrigado!"])])
    ag = AgenteAspa(cliente=cli, documento="doc", cnpj=lambda c: cnpj.resumo(RECEITA), feriados=lambda c: "")
    out = ag.processar(corpo("Nosso CNPJ é 11.222.333/0001-81"))
    enviado = json.dumps(cli.chamadas[0]["messages"], ensure_ascii=False)
    assert "Padaria Bom Pao" in enviado and "11222333000181" not in enviado
    assert out["context"]["empresa_cnpj"]["atividade"] == "Padaria e confeitaria"
    assert "Padaria Bom Pao" in quadro_resumo(out["context"], "orcamento", "5531999990000")


def test_feriados_municipais_e_pascoa():
    assert feriados.pascoa(2027) == date(2027, 3, 28)
    bh = feriados.do_periodo("Belo Horizonte", date(2027, 1, 1), 365, buscar=lambda a: [])
    ct = feriados.do_periodo("Contagem", date(2027, 1, 1), 365, buscar=lambda a: [])
    assert bh[date(2027, 8, 15)].startswith("Assunção") and date(2027, 8, 15) not in ct
    assert ct[date(2027, 3, 19)].startswith("Jubileu")
    assert bh[date(2027, 3, 26)] == "Sexta-feira Santa" and bh[date(2027, 5, 27)].startswith("Corpus")
    t = feriados.texto_para_o_modelo("Contagem", date(2026, 12, 11), buscar=lambda a: [])
    assert "SEM NENHUM ATENDIMENTO" in t and "25/12" in t and "25/12: Natal" not in t  # De: 24, 25, 31/12 e 01/01 fechados


def test_vista_assinatura_e_so_pedido_tecnico(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_KEY", "k")
    monkeypatch.setenv("AGENTE_TOKEN", "t")
    cod = vista.assinar("Rua A, 10, Centro, Contagem")
    assert vista.abrir(cod) == "Rua A, 10, Centro, Contagem" and vista.abrir(cod[:-1] + "x") is None
    tec = {"servico": "limpeza de fachada em ACM", "endereco": "Rua A, 10", "cidade": "Contagem"}
    assert "/vista/" in vista.link_para_equipe(tec, "https://ag")
    assert vista.link_para_equipe({"servico": "limpeza residencial", "endereco": "Rua A, 10"}, "https://ag") == ""
    monkeypatch.delenv("GOOGLE_MAPS_KEY")
    assert vista.link_para_equipe(tec, "https://ag") == ""


def test_botao_avaliar_responde_sem_ia(monkeypatch):
    monkeypatch.setenv("AGENTE_TOKEN", "tk")
    import servidor
    monkeypatch.setattr(servidor, "TOKEN", "tk")
    monkeypatch.setattr(pos_servico_painel, "unidade_do_telefone", lambda p: "BH Centro-Sul")
    c = TestClient(servidor.app)
    r = c.post("/aspa", json=corpo("Avaliar"), headers={"Authorization": "Bearer tk"})
    m = r.json()["messages"][0]
    assert "writereview" in m["text"] and "ChIJmwqcvAmDUogR1vF9RAO_v8s" in m["text"]
    assert pos_servico_painel.e_avaliar("avaliar") and not pos_servico_painel.e_avaliar("vou avaliar depois")


class HttpFalso:
    def __init__(self):
        self.chamadas = []

    def request(self, metodo, url, timeout=None, json=None, headers=None):
        from types import SimpleNamespace
        self.chamadas.append((metodo, url, json, headers))
        n = len(self.chamadas)
        corpo = {"data": {"id": f"id{n}", "attributes": {"status": "closed"}}}
        import json as j
        return SimpleNamespace(status_code=201, content=b"x", json=lambda: corpo, text=j.dumps(corpo))


def test_clicksign_monta_envelope_em_rascunho(monkeypatch):
    import clicksign
    monkeypatch.setenv("CLICKSIGN_TOKEN", "tok")
    monkeypatch.setenv("CLICKSIGN_AMBIENTE", "sandbox")
    h = HttpFalso()
    r = clicksign.criar_envelope("Contrato X", "uuid-modelo", {"nome": "Padaria"},
                                 [{"nome": "Ana Souza", "telefone": "(31) 99999-0000", "via": "whatsapp"}], "contrato", http=h)
    caminhos = [c[1].split("/api/v3")[1] for c in h.chamadas]
    assert caminhos == ["/envelopes", "/envelopes/id1/documents", "/envelopes/id1/signers",
                        "/envelopes/id1/requirements", "/envelopes/id1/requirements"]
    assert all(c[0] == "POST" for c in h.chamadas) and r["envelope_id"] == "id1" and r["documento_id"] == "id2"
    assert h.chamadas[0][3]["Authorization"] == "tok" and h.chamadas[0][1].startswith("https://sandbox.")
    assert h.chamadas[1][2]["data"]["attributes"]["filename"] == "contrato.docx"
    sig = h.chamadas[2][2]["data"]["attributes"]
    assert sig["phone_number"] == "31999990000" and sig["communicate_events"]["signature_request"] == "whatsapp"
    assert h.chamadas[4][2]["data"]["attributes"]["auth"] == "whatsapp"
    h2 = HttpFalso()
    clicksign.enviar("env9", http=h2)
    assert [c[0] for c in h2.chamadas] == ["PATCH", "POST"] and h2.chamadas[1][1].endswith("/envelopes/env9/notifications")
    assert clicksign.status("env9", http=HttpFalso()) == "closed"


def _docx(texto_xml: str) -> bytes:
    import io
    import zipfile
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("word/document.xml", texto_xml)
    return b.getvalue()


def test_clicksign_le_modelos_e_campos_da_conta(monkeypatch):
    import clicksign
    from types import SimpleNamespace
    monkeypatch.setenv("CLICKSIGN_TOKEN", "tok")
    monkeypatch.delenv("CLICKSIGN_MODELOS", raising=False)
    clicksign._CACHE_MODELOS.clear()
    xml = "<w:p><w:r><w:t>{{razao</w:t></w:r><w:r><w:t>_social}} CNPJ {{ cnpj }} {{razao_social}} {{~position_sign_1}}</w:t></w:r></w:p>"

    class H:
        def request(self, metodo, url, **kw):
            corpo = {"data": [{"id": "uuid-1", "attributes": {"name": "Proposta empresa.docx"},
                               "links": {"files": {"original": "https://arq/1"}}}]}
            return SimpleNamespace(status_code=200, content=b"x", json=lambda: corpo, text="")

        def get(self, url, timeout=None):
            return SimpleNamespace(content=_docx(xml))

    m = clicksign.modelos(http=H())
    assert m == {"Proposta empresa": {"key": "uuid-1", "campos": ["razao_social", "cnpj"]}}


def test_clicksign_pacote_varios_modelos_no_mesmo_envelope_modo_link(monkeypatch):
    import clicksign
    monkeypatch.setenv("CLICKSIGN_TOKEN", "tok")
    h = HttpFalso()
    r = clicksign.criar_envelope_pacote("Pacote", [{"key": "A", "dados": {"x": "1"}}, {"key": "B", "dados": {}}],
                                        [{"nome": "Ana Souza", "email": "ana@x.com", "via": "link"}], http=h)
    caminhos = [c[1].split("/api/v3")[1] for c in h.chamadas]
    assert caminhos.count("/envelopes/id1/documents") == 2 and caminhos.count("/envelopes/id1/requirements") == 4
    sig = h.chamadas[3][2]["data"]["attributes"]["communicate_events"]
    assert sig["signature_request"] == "none" and sig["signature_reminder"] == "none"
    assert r["documentos"] == ["id2", "id3"] and r["signatarios"] == ["id4"]
    h2 = HttpFalso()
    clicksign.enviar("env", http=h2, notificar=False)
    assert [c[0] for c in h2.chamadas] == ["PATCH"]


def test_cnpj_regime_tributario():
    import cnpj
    assert cnpj.regime({"opcao_pelo_mei": True, "opcao_pelo_simples": True}) == "MEI"
    assert cnpj.regime({"opcao_pelo_mei": False, "opcao_pelo_simples": True}) == "Simples Nacional"
    assert cnpj.regime({"opcao_pelo_simples": False, "regime_tributario": [
        {"ano": 2023, "forma_de_tributacao": "LUCRO REAL"}, {"ano": 2025, "forma_de_tributacao": "LUCRO PRESUMIDO"}]}) == "Lucro Presumido"
    assert cnpj.regime({"opcao_pelo_simples": False}) == "Outro (fora do Simples)"
    assert cnpj.regime({}) == ""
    r = cnpj.resumo({"razao_social": "PADARIA X LTDA", "opcao_pelo_simples": True})
    assert r["regime_tributario"] == "Simples Nacional" and "não comente" in cnpj.texto_para_o_modelo(r)
    import contrato_fluxo as cf
    assert cf.auto_preencher(["regime_tributario"], {"empresa_cnpj": r}, "") == {"regime_tributario": "Simples Nacional"}
