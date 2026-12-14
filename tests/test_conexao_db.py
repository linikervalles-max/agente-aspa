"""Agente lendo a copia do Conexao: vagas, descricao para o modelo e fluxo no agente."""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

os.environ["AGENTE_CLIMA"] = "0"
os.environ.pop("GOOGLE_MAPS_KEY", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "leitor"))

import pytest  # noqa: E402

import conexao_db as cx  # noqa: E402
from agente import AgenteAspa  # noqa: E402

TURNOS = {"1": "Manhã", "2": "Tarde", "3": "Noite"}
QUINTA = date(2026, 12, 17)


def prof(id_, **kw):
    base = {"id": id_, "ativo": True, "preferencia": "Ambos", "fumante": False, "medo_animais": None,
            "habilidades": [], "disponibilidade": {"qui": [1, 2]}, "ausencias": []}
    return {**base, **kw}


def test_vaga_basica_e_ocupada():
    profs = [prof(7)]
    assert cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "empresa"}, profs, [], TURNOS)["livres"] == 1
    agenda = [{"turnos": ["Manhã"], "profissionais": [{"id": 7}]}]
    assert cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "empresa"}, profs, agenda, TURNOS)["livres"] == 0
    # ocupada de manha, livre a tarde
    assert cx.calcular_vagas(QUINTA, ["tarde"], {"tipo": "empresa"}, profs, agenda, TURNOS)["livres"] == 1
    # atendimento sem turno = dia todo ocupado
    agenda2 = [{"turnos": [], "profissionais": [{"id": 7}]}]
    assert cx.calcular_vagas(QUINTA, ["tarde"], {}, profs, agenda2, TURNOS)["livres"] == 0


def test_vaga_respeita_grade_folga_e_perfil():
    p = prof(7, disponibilidade={"qui": [1]})
    assert cx.calcular_vagas(QUINTA, ["manha", "tarde"], {}, [p], [], TURNOS)["livres"] == 0  # 8h precisa dos 2
    folga = prof(8, ausencias=[{"inicio": "2026-12-16", "fim": "2026-12-18", "turno": None}])
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, [folga], [], TURNOS)["livres"] == 0
    so_casa = prof(9, preferencia="Residencial")
    assert cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "empresa"}, [so_casa], [], TURNOS)["livres"] == 0
    comercial = prof(10, preferencia="Comercial")
    assert cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "empresa"}, [comercial], [], TURNOS)["livres"] == 1
    fumante = prof(11, fumante=True)
    assert cx.calcular_vagas(QUINTA, ["manha"], {"aceita_fumante": None}, [fumante], [], TURNOS)["livres"] == 0
    medo = prof(12, medo_animais="cachorro")
    assert cx.calcular_vagas(QUINTA, ["manha"], {"animais": "1 gato"}, [medo], [], TURNOS)["livres"] == 0
    assert cx.calcular_vagas(QUINTA, ["manha"], {"precisa_passar": True}, [prof(13)], [], TURNOS)["livres"] == 0
    assert cx.calcular_vagas(QUINTA, ["manha"], {"precisa_passar": True},
                             [prof(14, habilidades=["Passadeira"])], [], TURNOS)["livres"] == 1
    sem_pref = prof(15, preferencia=None)
    r = cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "empresa"}, [sem_pref], [], TURNOS)
    assert {k: r[k] for k in ("livres", "a_conferir")} == {"livres": 0, "a_conferir": 1}
    inativa = prof(16, ativo=False)
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, [inativa], [], TURNOS)["livres"] == 0


def test_tipo_cliente_e_preferencia():
    assert cx.tipo_cliente("Escritório") == "empresa" and cx.tipo_cliente("apartamento") == "residencial"
    assert cx.tipo_cliente("PJ") == "empresa" and cx.tipo_cliente("") == ""
    assert cx.preferencia("Comercial") == "empresa" and cx.preferencia("Ambos") == "ambos"
    assert cx.preferencia("Residencial") == "residencial" and cx.preferencia(None) == ""


def test_descrever_sem_numero_nem_profissional():
    dados = {"clientes": [{"nome": "Empresa X", "tipo": "PJ", "locais": [
        {"id": 70, "endereco": "Rua A", "numero": "10", "complemento": "sala 5", "bairro": "Sion",
         "cidade": "Belo Horizonte", "tipo": "Comercial", "tamanho_m2": 80}]}],
        "agendamentos": [{"data": date(2026, 12, 11), "hora": "08:00", "turnos": ["Manhã"], "aba": "pendentes",
                          "servico": "Diária 8h", "endereco_id": 70}],
        "agenda_em": datetime.now(timezone.utc), "agenda_fresca": True}
    t = cx.descrever(dados)
    assert "Rua A, Sion" not in t and "Rua ***, Sion" in t and "sexta 11/12 Manhã às 08:00" in t and "PAGAMENTO PENDENTE" in t
    assert "sala 5" not in t and ", 10" not in t and "desatualizada" not in t
    dados["agenda_fresca"] = False
    assert "desatualizada" in cx.descrever(dados)
    assert "cliente novo" in cx.descrever({"clientes": [], "agendamentos": [], "agenda_fresca": True})


# ---------------------------------------------------------------- no agente
PEDIDO = {"nome": "", "unidade": "", "servico": "", "tipo_espaco": "escritório", "bairro": "", "cidade": "",
          "tamanho": "", "data_desejada": "", "empresa": "", "fotos_recebidas": 0, "endereco": ""}


def dec(msgs, data=""):
    return {"mensagens": msgs, "destino": "continuar", "resumo_para_equipe": "", "pedido": PEDIDO,
            "consulta_mapa": {"tipo": "", "origem": "", "destino": ""},
            "consulta_cobranca": {"acao": "", "cpf_cnpj": "", "numero": 0, "forma": ""},
            "consulta_agenda": {"data": data, "turnos": ["manha", "tarde"] if data else [], "precisa_passar": False}}


class Modelo:
    def __init__(self, decisoes):
        self.decisoes, self.chamadas = list(decisoes), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.chamadas.append(kw)
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps(self.decisoes.pop(0)))])


class ConexaoFalsa:
    tipo_cliente = staticmethod(cx.tipo_cliente)

    def __init__(self, clientes=None, achar_no_leitor=False):
        self.clientes = clientes if clientes is not None else []
        self.achar = achar_no_leitor
        self.pedidos_leitor, self.vagas_pedidas = [], []

    def dados_do_telefone(self, phone):
        return {"clientes": self.clientes, "agendamentos": [], "agenda_fresca": True, "agenda_em": None}

    def consultar_leitor(self, phone):
        self.pedidos_leitor.append(phone)
        if self.achar:
            self.clientes = [{"nome": "Empresa X", "tipo": "PJ", "locais": []}]
        return self.achar

    def descrever(self, dados):
        return cx.descrever(dados)

    def vagas(self, data, turnos, perfil):
        self.vagas_pedidas.append((data, turnos, perfil))
        return {"resultado": "ha_vaga", "motivo": ""}

    def descrever_vagas(self, data, turnos, r):
        return cx.descrever_vagas(data, turnos, r)


def _estado(chamada):
    return chamada["messages"][-1]["content"][-1]["text"]


def test_agente_consulta_vaga_e_responde_de_novo():
    modelo = Modelo([dec(["..."], data="2026-12-17"), dec(["Quinta tem sim. Fecho pra você?"])])
    cxf = ConexaoFalsa(clientes=[{"nome": "Empresa X", "tipo": "PJ", "aceita_fumante": False,
                                  "locais": [{"id": 1, "endereco": "Rua A", "bairro": "Sion"}]}])
    ag = AgenteAspa(cliente=modelo, documento="doc", verificar_area=lambda c: {}, conexao=cxf)
    saida = ag.processar({"phone": "5531999990000", "message": {"type": "text", "text": "tem vaga quinta?"}})
    assert saida["messages"][0]["text"].startswith("Quinta tem sim")
    assert cxf.vagas_pedidas[0][0] == "2026-12-17"
    assert cxf.vagas_pedidas[0][2]["tipo"] == "empresa" and cxf.vagas_pedidas[0][2]["aceita_fumante"] is False
    assert "Rua ***, Sion" in _estado(modelo.chamadas[0]) and "Consulta de vagas LIGADA" in _estado(modelo.chamadas[0])
    assert "HÁ profissional" in _estado(modelo.chamadas[1])
    assert cxf.pedidos_leitor == []  # ja estava no cadastro


def test_cliente_novo_pede_ao_leitor_uma_vez():
    modelo = Modelo([dec(["Oi!"]), dec(["Certo"])])
    cxf = ConexaoFalsa(clientes=[], achar_no_leitor=True)
    ag = AgenteAspa(cliente=modelo, documento="doc", verificar_area=lambda c: {}, conexao=cxf)
    s1 = ag.processar({"phone": "5531999990000", "message": {"type": "text", "text": "oi"}})
    assert cxf.pedidos_leitor == ["5531999990000"] and "Empresa X" in _estado(modelo.chamadas[0])
    cxf.clientes, cxf.achar = [], False
    ag.processar({"phone": "5531999990000", "context": s1["context"], "message": {"type": "text", "text": "e aí"}})
    assert len(cxf.pedidos_leitor) == 1


def test_desligado_e_prestadora_nao_consultam(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    modelo = Modelo([dec(["Oi!"])])
    ag = AgenteAspa(cliente=modelo, documento="doc", verificar_area=lambda c: {})
    ag.processar({"phone": "5531999990000", "message": {"type": "text", "text": "oi"}})
    assert "Consulta de vagas DESLIGADA" in _estado(modelo.chamadas[0])
    modelo2 = Modelo([dec(["Oi!"])])
    cxf = ConexaoFalsa(clientes=[{"nome": "Empresa X", "locais": []}])
    AgenteAspa(cliente=modelo2, documento="doc", verificar_area=lambda c: {}, conexao=cxf).processar(
        {"phone": "5531999990000", "_publico": "prestadora", "message": {"type": "text", "text": "oi"}})
    assert "Empresa X" not in _estado(modelo2.chamadas[0])


# ---------------------------------------------------------------- com o Postgres de verdade
@pytest.fixture
def banco(monkeypatch):
    url = os.environ.get("LEITOR_PG_URL")
    if not url:
        pytest.skip("defina LEITOR_PG_URL para testar com Postgres")
    import psycopg
    import sincronizar as s
    with psycopg.connect(url) as con:
        con.execute("DROP TABLE IF EXISTS conexao_agenda, conexao_profissionais, conexao_clientes, "
                    "conexao_turnos, conexao_execucoes")
    monkeypatch.setenv("DATABASE_URL", url)
    cx._cache.clear()
    cx._tabelas_ok.clear()
    b = s.Banco(url)
    b.criar()
    return b


def test_ponta_a_ponta_no_postgres(banco):
    import sincronizar as s
    hoje = datetime.now(cx.BRT).date()
    dia = hoje + timedelta(days=3)
    chave = cx.DIAS_SEMANA[dia.weekday()]
    os_ = {"id": 1, "date_attendance": dia.isoformat(), "hour": "08:00", "status": 1,
           "shifts": [{"id": 1, "name": "Manhã"}], "client": {"id": 9, "name": "Empresa X", "phone1": "(31) 99999-0000"},
           "service": {"name": "Diária 4h"}, "address_id": 70,
           "providers": [{"provider_id": 7, "provider": {"id": 7, "name": "Ana"}}]}
    linha = s.linha_agenda(os_, 1)
    linha.pop("_turnos")
    banco.gravar_dia([linha], {1: "Manhã", 2: "Tarde"}, dia)
    base = {"status": "Ativo", "ativo": True, "cidade": None, "bairro": None, "preferencia_id": None,
            "fumante": False, "medo_animais": None, "habilidades": [], "contratacao": None, "observacoes": None,
            "consideracoes": None, "ausencias": []}
    banco.gravar_profissionais([{**base, "id": 7, "nome": "Ana", "preferencia": "Ambos",
                                 "disponibilidade": {chave: [1, 2]}}])
    banco.gravar_clientes([{"id": 9, "nome": "Empresa X", "tipo": "PJ", "razao_social": None,
                            "telefones": ["31999990000"], "aceita_fumante": False, "animais": None, "status": "Ativo",
                            "locais": [{"id": 70, "endereco": "Rua A", "bairro": "Sion"}]}], completo=True)
    banco.registrar("agenda", datetime.now(timezone.utc), True)
    banco.gravar_historico(9, {"atendimentos": 2, "turno": "Tarde", "profissional": "Ana"})
    d = cx.dados_do_telefone("5531999990000")
    assert d["clientes"][0]["historico"]["turno"] == "Tarde" and cx.precisa_historico(d) is False
    assert d["clientes"][0]["nome"] == "Empresa X" and d["agendamentos"][0]["servico"] == "Diária 4h"
    assert d["agenda_fresca"] is True and "Rua ***, Sion" in cx.descrever(d)
    # Ana ocupada de manha nesse dia, livre a tarde
    assert cx.vagas(dia.isoformat(), ["manha"], {"tipo": "empresa"})["resultado"] == "sem_vaga"
    assert cx.vagas(dia.isoformat(), ["tarde"], {"tipo": "empresa"})["resultado"] == "ha_vaga"
    assert cx.vagas(hoje.isoformat(), ["tarde"], {})["resultado"] == "equipe_confirma"
    assert cx.dados_do_telefone("5531988887777")["clientes"] == []


def test_rua_anonimizada():
    assert cx.rua_anonimizada("Rua Pernambuco") == "Rua Per***"
    assert cx.rua_anonimizada("Av. Afonso Pena, 1000") == "Av. Afo***"
    assert cx.rua_anonimizada("Alameda da Serra 50") == "Alameda da ***"
    assert cx.rua_anonimizada("") == "" and "123" not in cx.rua_anonimizada("Rua 123")


def test_agenda_fresca_de_dia_e_de_noite():
    def br(d, h, m=0):
        return datetime(2026, 12, d, h, m, tzinfo=cx.BRT)
    assert cx.agenda_fresca(br(10, 13), br(10, 14)) and not cx.agenda_fresca(br(10, 11), br(10, 14))
    # 23h: vale a das 19h; nao vale a das 15h
    assert cx.agenda_fresca(br(10, 19), br(10, 23)) and not cx.agenda_fresca(br(10, 15), br(10, 23))
    # 3h da manha e 7h20: ainda vale a das 19h da vespera
    assert cx.agenda_fresca(br(10, 19), br(11, 3)) and cx.agenda_fresca(br(10, 19), br(11, 7, 20))
    # 9h: precisa da leitura do dia
    assert not cx.agenda_fresca(br(10, 19), br(11, 9))


def test_profissional_pelo_nome():
    profs = [prof(7, nome="Francisca Silva"), prof(8, nome="Ana Souza", disponibilidade={"qui": [2]}),
             prof(9, nome="Maria A"), prof(10, nome="Maria B")]
    agenda = [{"turnos": ["Manhã"], "profissionais": [{"id": 7}]}]
    r = cx.calcular_vagas(QUINTA, ["manha"], {}, profs, agenda, TURNOS, alvo="francisca")
    assert r["alvo"] == "ocupada"
    assert cx.calcular_vagas(QUINTA, ["tarde"], {}, profs, agenda, TURNOS, alvo="Francisca")["alvo"] == "livre"
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, profs, [], TURNOS, alvo="Ana")["alvo"] == "nao_atende"
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, profs, [], TURNOS, alvo="Joana")["alvo"] == "nao_encontrada"
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, profs, [], TURNOS, alvo="Maria")["alvo"] == "livre"  # todas iguais
    ag_maria = [{"turnos": ["Manhã"], "profissionais": [{"id": 9}]}]
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, profs, ag_maria, TURNOS, alvo="Maria")["alvo"] == "mais_de_uma"
    profs2 = profs + [prof(11, nome="Evellyn Costa"), prof(12, nome="Maria C")]
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, profs2, [], TURNOS, alvo="Evelyn")["alvo"] == "livre"  # 1 letra
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, profs2, [], TURNOS, alvo="Maria B")["alvo"] == "livre"  # sobrenome desempata
    t = cx.descrever_vagas("2026-12-17", ["manha"], {"resultado": "ha_vaga", "profissional": "nao_encontrada"}, "Joana")
    assert "nome completo" in t
    t = cx.descrever_vagas("2026-12-17", ["manha"], {"resultado": "ha_vaga", "profissional": "indisponivel"}, "francisca")
    assert "Francisca) NÃO está disponível" in t and "sem motivo" in t


def test_sem_turno_consulta_manha_e_tarde():
    d = dec(["..."], data="2026-12-14")
    d["consulta_agenda"]["turnos"] = []
    modelo = Modelo([d, dec(["Segunda tem sim."])])
    cxf = ConexaoFalsa(clientes=[{"nome": "Empresa X", "tipo": "PJ", "locais": []}])
    ag = AgenteAspa(cliente=modelo, documento="doc", verificar_area=lambda c: {}, conexao=cxf)
    ag.processar({"phone": "5531999990000", "message": {"type": "text", "text": "tem vaga segunda?"}})
    assert [v[1] for v in cxf.vagas_pedidas] == [["manha"], ["tarde"]]
    estado = _estado(modelo.chamadas[1])
    assert "consultei manhã e tarde" in estado and "14/12" in estado


def test_leitor_demorou_diz_que_esta_conferindo(monkeypatch):
    chamadas = []
    monkeypatch.setenv("LEITOR_URL", "http://leitor.invalido")
    monkeypatch.setenv("LEITOR_TOKEN", "x")
    monkeypatch.setattr(cx, "_TENTOU_DIA", {})
    monkeypatch.setattr(cx, "_DIA_ESTADO", {})
    monkeypatch.setattr(cx.urllib.request, "urlopen", lambda *a, **k: chamadas.append(1) or (_ for _ in ()).throw(TimeoutError()))
    d = date(2026, 12, 14)
    assert cx.ler_dia_no_leitor(d) == "lendo" and cx.ler_dia_no_leitor(d) == "lendo"
    assert len(chamadas) == 1  # a 2a consulta da mesma mensagem nao espera de novo
    # passou do tempo e o dia nao ficou pronto: para de dizer "conferindo"
    cx._DIA_ESTADO[d.isoformat()] = (cx.time.time() - 100, "lendo")
    assert cx.ler_dia_no_leitor(d).startswith("erro")
    # leitor recusa o token: erro na hora, sem "conferindo"
    import urllib.error
    monkeypatch.setattr(cx, "_TENTOU_DIA", {})
    monkeypatch.setattr(cx, "_DIA_ESTADO", {})
    monkeypatch.setattr(cx.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(urllib.error.HTTPError("u", 401, "x", {}, None)))
    assert "LEITOR_TOKEN" in cx.ler_dia_no_leitor(d)
    t = cx.descrever_vagas("2026-12-14", ["tarde"], {"resultado": "equipe_confirma", "motivo": "lendo", "lendo": True})
    assert "sendo lida" in t and "PRÓXIMA" in t


def test_sugere_profissional_livre_pelo_primeiro_nome():
    profs = [prof(7, nome="Francisca Silva"), prof(8, nome="Ana Souza"), prof(9, nome="Rita Lima", preferencia=None)]
    agenda = [{"turnos": ["Manhã"], "profissionais": [{"id": 7}]}]
    r = cx.calcular_vagas(QUINTA, ["manha"], {}, profs, agenda, TURNOS)
    nomes = [n for n, _ in r["sugestoes"]]
    assert "Francisca" not in nomes and nomes[0] == "Ana" and "Rita" in nomes  # perfil ok antes de "a conferir"
    t = cx.descrever_vagas("2026-12-17", ["manha"], {"resultado": "ha_vaga", "sugestoes": ["Ana", "Rita"]})
    assert "Ana, Rita" in t and "primeiro nome" in t and "Souza" not in t


def test_historico_no_cadastro():
    h = {"atendimentos": 5, "ultimo": "2026-12-01", "turno": "Tarde", "dia_semana": "terça", "duracao_h": "6",
         "servico": "Limpeza residencial", "profissional": "Ana"}
    dados = {"clientes": [{"nome": "Cliente X", "tipo": "PF", "locais": [], "historico": h,
                           "historico_em": datetime.now(timezone.utc)}], "agendamentos": [], "agenda_fresca": True}
    t = cx.descrever(dados)
    assert "5 no último ano" in t and "diária de 6h" in t and "turno Tarde" in t and "às terças" in t and "Ana" in t
    assert cx.precisa_historico(dados) is False
    dados["clientes"][0]["historico_em"] = datetime.now(timezone.utc) - timedelta(days=9)
    assert cx.precisa_historico(dados) is True
    assert cx.precisa_historico({"clientes": []}) is True


def test_consideracoes_da_ficha():
    r = cx.restricoes("Somente empresa, atende até as 14 h")
    assert r["tipo"] == "empresa" and r["limite_hora"] == 14 and not r["desconhecido"]
    # termina ate 14h: manha 4h (12h) e 6h (14h) cabem; 8h (8+8+1 almoco = 17h) e tarde nao
    assert cx.termino_previsto(["manha"], 4) == 12 and cx.termino_previsto(["manha", "tarde"], 6) == 14
    assert cx.termino_previsto(["manha", "tarde"], 8) == 17 and cx.termino_previsto(["tarde"], 4) == 17
    assert cx.restricoes("Só residência. Não passa roupa")["sem_passar"] is True
    assert cx.restricoes("Gosta de ouvir música")["desconhecido"] is True
    assert cx.restricoes("")["desconhecido"] is False
    profs = [prof(7, nome="Ana Mendes", consideracoes="Somente empresa, atende até as 14 h"),
             prof(8, nome="Rita Lima", consideracoes="Prefere clientes perto do metrô")]
    # tarde: Ana nao atende; casa: Ana fora do perfil
    assert cx.calcular_vagas(QUINTA, ["tarde"], {"tipo": "empresa"}, profs, [], TURNOS, alvo="Ana")["alvo"] == "nao_atende"
    assert cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "residencial"}, profs, [], TURNOS, alvo="Ana")["alvo"] == "perfil"
    assert cx.calcular_vagas(QUINTA, ["manha", "tarde"], {"tipo": "empresa", "duracao_h": 6}, profs, [], TURNOS, alvo="Ana")["alvo"] == "livre"
    assert cx.calcular_vagas(QUINTA, ["manha", "tarde"], {"tipo": "empresa", "duracao_h": 8}, profs, [], TURNOS, alvo="Ana")["alvo"] == "nao_atende"
    r = cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "empresa"}, profs, [], TURNOS)
    assert r["livres"] == 2 and "Rita" in r["com_observacao"] and "Ana" not in r["com_observacao"]
    t = cx.descrever_vagas("2026-12-17", ["manha"], {"resultado": "ha_vaga", "sugestoes": ["Ana", "Rita"],
                                                    "com_observacao": ["Rita"]})
    assert "NUNCA fale dessa observação" in t and "metrô" not in t


def test_observacoes_entram_na_vaga(banco):
    from datetime import date as _d
    hoje = datetime.now(cx.BRT).date()
    dia = hoje + timedelta(days=(3 - hoje.weekday()) % 7 or 7)  # proxima quinta
    base = {"status": "Ativo", "ativo": True, "cidade": None, "bairro": None, "preferencia_id": None,
            "fumante": False, "medo_animais": None, "habilidades": [], "contratacao": None,
            "consideracoes": None, "ausencias": []}
    banco.gravar_profissionais([{**base, "id": 7, "nome": "Ana", "preferencia": "Ambos",
                                 "disponibilidade": {"qui": [1, 2]}, "observacoes": "Só manhã"}])
    banco.gravar_turnos({"1": "Manhã", "2": "Tarde"}) if hasattr(banco, "gravar_turnos") else None
    banco.gravar_dia([], {"1": "Manhã", "2": "Tarde"}, dia)
    assert cx.vagas(dia.isoformat(), ["tarde"], {}, profissional="Ana").get("profissional") == "indisponivel"
    assert cx.vagas(dia.isoformat(), ["manha"], {}, profissional="Ana").get("profissional") == "livre"


def test_tipo_desconhecido_nao_confirma():
    profs = [prof(7, nome="Vanusa Cunha", preferencia="Comercial", consideracoes="faz somente empresa, atende ate as 14 h")]
    assert cx.calcular_vagas(QUINTA, ["manha"], {}, profs, [], TURNOS, alvo="Vanusa")["alvo"] == "tipo_desconhecido"
    assert cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "residencial"}, profs, [], TURNOS, alvo="Vanusa")["alvo"] == "perfil"
    assert cx.calcular_vagas(QUINTA, ["manha"], {"tipo": "empresa"}, profs, [], TURNOS, alvo="Vanusa")["alvo"] == "livre"
    t = cx.descrever_vagas("2026-12-17", ["manha"], {"resultado": "ha_vaga", "profissional": "perguntar_tipo"}, "Vanusa")
    assert "casa ou em empresa" in t
