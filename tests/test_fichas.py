"""Ficha do cliente tirada das conversas antigas (sem chamar o Claude nem o banco)."""

import io
import json
import os
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

os.environ["AGENTE_CLIMA"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fichas  # noqa: E402
from agente import AgenteAspa  # noqa: E402


def test_chave_ignora_55_e_nono_digito():
    assert fichas.chave("5531987294333") == fichas.chave("553187294333") == fichas.chave("(31) 98729-4333") == "3187294333"
    assert fichas.chave("123") == ""


def test_limpar_tira_documentos_e_deixa_primeiro_nome():
    f = fichas.limpar({"e_cliente": True, "nome": "Marcelle Souza", "bairro": "Sion", "cidade": "",
                       "observacoes": "CPF 529.982.247-25, email x@y.com, nasc 01/02/1980, tem um cachorro",
                       "servicos": ["diária 6h", ""], "profissional_preferida": "Evelyn Silva"})
    assert f["nome"] == "Marcelle" and f["profissional_preferida"] == "Evelyn"
    assert "529" not in f["observacoes"] and "@" not in f["observacoes"] and "1980" not in f["observacoes"]
    assert "cachorro" in f["observacoes"] and "cidade" not in f and f["servicos"] == ["diária 6h"]


def test_montar_ficha_ordena_e_pula_quem_nao_e_cliente():
    vistos = []

    def extrair(texto):
        vistos.append(texto)
        return {"e_cliente": True, "nome": "Ana", "bairro": "Sion"}
    c1 = [{"content": "segunda conversa", "timestamp": 200, "author": "customer"}]
    c2 = [{"content": "primeira", "timestamp": 100, "author": "contact"}, {"content": "oi Ana", "timestamp": 101, "author": "account"}]
    assert fichas.montar_ficha([c1, c2], extrair) == {"nome": "Ana", "bairro": "Sion"}
    assert vistos[0].index("primeira") < vistos[0].index("segunda")
    assert fichas.montar_ficha([[{"content": "só a empresa falou aqui", "author": "account"}]], extrair) is None
    assert fichas.montar_ficha([c1], lambda t: {"e_cliente": False, "nome": "X"}) is None


def _zip():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("account-data.json", json.dumps({"channels": {
            "c1": {"type": "whatsapp", "public": "553195047500"}, "c2": {"type": "whatsapp", "public": "553183037721"}}}))
        z.writestr("Ana · 5531999990000 · u1/data.json", json.dumps(
            {"contact": {"phone": "5531999990000"}, "channel": "c1", "messages": [{"content": "quero diária", "author": "customer"}]}))
        z.writestr("Prof · 5531988880000 · u2/data.json", json.dumps(
            {"contact": {"phone": "5531988880000"}, "channel": "c2", "messages": [{"content": "minha escala", "author": "customer"}]}))
    return b.getvalue()


def test_backup_le_so_o_whatsapp_de_clientes():
    por_tel = fichas.conversas_do_backup(_zip())
    assert list(por_tel) == ["5531999990000"]


def test_processar_lote_grava_fichas(monkeypatch):
    monkeypatch.setattr(fichas, "conversas_do_banco", lambda t: [])
    gravadas = {}
    fichas.processar_lote(fichas.conversas_do_backup(_zip()), extrair=lambda t: {"e_cliente": True, "nome": "Ana"},
                          salvar_fn=lambda tel, f, n, u: gravadas.update({tel: f}))
    assert gravadas == {"5531999990000": {"nome": "Ana"}}
    assert fichas.PROGRESSO["fichas"] == 1 and not fichas.PROGRESSO["rodando"]


class Modelo:
    def __init__(self):
        self.chamadas = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.chamadas.append(kw)
        d = {"mensagens": ["Olá, Ana! A diária de 6h de novo?"], "destino": "continuar", "resumo_para_equipe": "",
             "pedido": {}, "consulta_mapa": {"tipo": "", "origem": "", "destino": ""},
             "consulta_cobranca": {"acao": "", "cpf_cnpj": "", "numero": 0, "forma": "", "envios": []}}
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(d))])


def test_agente_usa_a_ficha_uma_vez_por_conversa():
    lidas = []

    class Fichas:
        def ficha_do_telefone(self, phone):
            lidas.append(phone)
            return {"nome": "Ana", "servicos": ["diária 6h"], "endereco": "Rua Pernambuco, 1000"}
    modelo = Modelo()
    ag = AgenteAspa(cliente=modelo, documento="doc", verificar_area=lambda c: {}, clima=None, mapas=lambda *a: "",
                    fichas=Fichas())
    r = ag.processar({"message": {"type": "text", "text": "oi"}, "phone": "5531999990000", "context": None})
    ag.processar({"message": {"type": "text", "text": "isso"}, "phone": "5531999990000", "context": r["context"]})
    assert lidas == ["5531999990000"]
    texto = json.dumps(modelo.chamadas[0]["messages"], ensure_ascii=False)
    assert "FICHA DE CONVERSAS ANTIGAS" in texto and "diária 6h" in texto


def test_prestadora_nao_usa_ficha():
    class Fichas:
        def ficha_do_telefone(self, phone):
            raise AssertionError("não devia ler")
    ag = AgenteAspa(cliente=Modelo(), documento="doc", verificar_area=lambda c: {}, clima=None, mapas=lambda *a: "",
                    fichas=Fichas())
    ag.processar({"message": {"type": "text", "text": "oi"}, "phone": "5531999990000", "context": None, "_publico": "prestadora"})


def test_ultimas_mensagens_pega_o_fim_da_conversa_mais_recente():
    agora = 1_800_000_000
    velha = [{"content": "antiga", "timestamp": (agora - 30 * 86400) * 1000, "author": "customer"}]
    nova = [{"content": "Olá, Priscila! A Daniela pode ir segunda às 12h?", "timestamp": (agora - 2 * 86400) * 1000, "author": "account"},
            {"content": "", "timestamp": (agora - 86400) * 1000, "author": "account"}]
    r = fichas.ultimas_mensagens([velha, nova], agora=agora)
    assert [m["de"] for m in r] == ["equipe"] and "Daniela" in r[0]["texto"] and r[0]["quando"]
    assert fichas.ultimas_mensagens([velha], agora=agora) == []


def test_cliente_respondendo_a_equipe_nao_recomeca_do_zero():
    class Fichas:
        def ficha_do_telefone(self, phone):
            return {}

        def recentes_do_telefone(self, phone):
            return [{"de": "equipe", "quando": "12/12 14:41", "texto": "A profissional Daniela pode ir segunda às 12h?"}]
    modelo = Modelo()
    ag = AgenteAspa(cliente=modelo, documento="doc", verificar_area=lambda c: {}, clima=None, mapas=lambda *a: "",
                    fichas=Fichas())
    r = ag.processar({"message": {"type": "text", "text": "Sim"}, "phone": "5531999990000", "context": None})
    texto = json.dumps(modelo.chamadas[0]["messages"], ensure_ascii=False)
    assert "MENSAGENS RECENTES" in texto and "Daniela" in texto and "RESPONDENDO" in texto
    from agente import quadro_resumo
    assert "Respondendo à nossa mensagem" in quadro_resumo(r["context"] if isinstance(r["context"], dict) else
                                                           __import__("agente").ler_contexto(r["context"], "5531999990000"),
                                                           "alteracao_data", "5531999990000")
    import agente
    ctx = {"recentes": [{"de": "equipe", "texto": "A Daniela pode ir segunda às 12h?"}],
           "historico": [{"de": "cliente", "texto": "Bom diaa"}, {"de": "cliente", "texto": "Sim"}]}
    assert agente.MARCA_CONFIRMOU_AGENDA in agente.quadro_resumo(ctx, "alteracao_data", "5531999990000")
    ctx["historico"] = [{"de": "cliente", "texto": "Não posso segunda"}]
    assert agente.MARCA_CONFIRMOU_AGENDA not in agente.quadro_resumo(ctx, "alteracao_data", "5531999990000")
