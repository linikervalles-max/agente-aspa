import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "leitor"))

import agente
import eoc

TEMPLATE = ("Olá, Ana! Tudo bem? Aqui é Paula, da Maria Brasileira. Estou entrando em contato para confirmar o "
            "atendimento do dia 17/12 com a profissional Jéssica, podemos confirmar?")


def _ctx(quando, texto=None, historico=None):
    texto = texto or _tpl(3)[0]
    return {"recentes": [{"de": "equipe", "quando": quando, "texto": texto}], "historico": historico or []}


def _hoje():
    return datetime.now(agente.BRT).strftime("%d/%m 10:00")


def _tpl(dias=3):
    d = datetime.now(agente.BRT).date() + timedelta(days=dias)
    return TEMPLATE.replace("17/12", d.strftime("%d/%m")), d


def test_vespera_sim_confirma():
    texto, d = _tpl(5)
    r = agente.confirmacao_da_vespera(_ctx(_hoje(), texto), "Sim, pode confirmar")
    assert r == {"data": d, "os": ""}
    assert agente.confirmacao_da_vespera(_ctx(_hoje(), texto), "ok")
    # mensagem enviada ha 6 dias, atendimento daqui a 1 dia
    antiga = (datetime.now(agente.BRT) - timedelta(days=6)).strftime("%d/%m 10:00")
    texto1, d1 = _tpl(1)
    assert agente.confirmacao_da_vespera(_ctx(antiga, texto1), "Sim")["data"] == d1
    # O.S. citada na mensagem
    assert agente.confirmacao_da_vespera(_ctx(_hoje(), texto + " O.S 79573"), "sim")["os"] == "79573"


def test_vespera_nao_dispara_fora_do_caso():
    assert not agente.confirmacao_da_vespera(_ctx(_hoje()), "Sim, mas posso mudar o horário?")
    assert not agente.confirmacao_da_vespera(_ctx(_hoje()), "Não vou poder")
    # mensagem da equipe que nao e a confirmacao da vespera (ex.: orcamento)
    assert not agente.confirmacao_da_vespera(_ctx(_hoje(), "O valor da diária de 4h é R$ 200. Podemos agendar?"), "Sim")
    # atendimento citado ja passou
    passado = (datetime.now(agente.BRT).date() - timedelta(days=3)).strftime("%d/%m")
    assert not agente.confirmacao_da_vespera(_ctx(_hoje(), TEMPLATE.replace("17/12", passado + "/2026")), "Sim")
    # agendamento feito com a Mari nesta conversa: nunca
    assert not agente.confirmacao_da_vespera(_ctx(_hoje(), historico=[{"de": "agente", "texto": "Podemos confirmar?"}]), "Sim")


def test_texto_confirmacao():
    t = agente.texto_confirmacao_eoc({"data": "2026-12-17", "hora": "13:00", "profissionais": ["Jéssica"]})
    linhas = t.split("\n")
    assert "Data: quinta-feira, 17/12" in linhas
    assert "Horário de início: 13:00" in linhas
    assert "Profissional: Jéssica" in linhas
    assert "equipe de relacionamento com o cliente" in t


def test_agente_marca_e_responde(monkeypatch):
    pedidos = []
    monkeypatch.setattr(agente.conexao_db, "atendimento_do_dia",
                        lambda phone, dia, os_="": {"os": "79573", "data": dia.isoformat(), "hora": "13:00",
                                            "turnos": [], "profissionais": ["Jéssica"], "cliente": "BRETAS KIDS 01"})
    monkeypatch.setattr(agente.conexao_db, "pedir_eoc", lambda os_, d, c: pedidos.append((os_, d)) or "marcando")
    ag = agente.AgenteAspa.__new__(agente.AgenteAspa)
    ctx = {**_ctx(_hoje()), "pedido": {}}
    r = ag._confirmar_eoc(ctx, "Sim", "Sim", "5531999998888")
    assert r and "Atendimento confirmado" in r["messages"][0]["text"]
    assert r["variable"] == "encerrar" and "79573" in r["summary"]
    assert pedidos and pedidos[0][0] == "79573"
    assert ag._confirmar_eoc(ctx, "Sim", "Sim", "5531999998888") is None  # 1 vez por conversa


def test_agente_falha_do_leitor_vai_para_equipe(monkeypatch):
    monkeypatch.setattr(agente.conexao_db, "atendimento_do_dia",
                        lambda phone, dia, os_="": {"os": "79573", "data": dia.isoformat(), "hora": "13:00",
                                            "turnos": [], "profissionais": [], "cliente": ""})
    monkeypatch.setattr(agente.conexao_db, "pedir_eoc", lambda *a: "erro: leitor respondeu 500")
    ag = agente.AgenteAspa.__new__(agente.AgenteAspa)
    r = ag._confirmar_eoc({**_ctx(_hoje()), "pedido": {}}, "Sim", "Sim", "5531999998888")
    assert r["variable"] == "humano" and "marcar à mão" in r["summary"]


def test_agente_sem_os_segue_normal(monkeypatch):
    monkeypatch.setattr(agente.conexao_db, "atendimento_do_dia", lambda phone, dia, os_="": None)
    ag = agente.AgenteAspa.__new__(agente.AgenteAspa)
    assert ag._confirmar_eoc({**_ctx(_hoje()), "pedido": {}}, "Sim", "Sim", "5531999998888") is None


def test_leitor_janela_de_datas(monkeypatch):
    monkeypatch.delenv("EOC_QUALQUER_DIA", raising=False)
    eoc._PEDIDOS.clear()
    hoje = datetime.now(eoc.BRT).date()
    assert "janela" in eoc.validar("79573", (hoje + timedelta(days=15)).isoformat())
    assert "janela" in eoc.validar("79573", (hoje - timedelta(days=1)).isoformat())
    assert eoc.validar("79574", (hoje + timedelta(days=7)).isoformat()) == ""
    assert eoc.validar("79573", (hoje + timedelta(days=1)).isoformat()) == ""
    assert eoc.validar("abc", (hoje + timedelta(days=1)).isoformat()) == "O.S. invalida"


def test_leitor_marca_em_2o_plano(monkeypatch):
    eoc._PEDIDOS.clear()
    eoc.RECENTES.clear()
    amanha = (datetime.now(eoc.BRT).date() + timedelta(days=1)).isoformat()
    chamadas = []

    def falso(cliente, clicar, os_, data):
        chamadas.append((cliente, os_, data))
        return {"resultado": "marcado"}
    r = eoc.pedir("79573", amanha, "BRETAS KIDS 01", marcar=falso)
    assert r == {"ok": True, "estado": "marcando"}
    for _ in range(50):
        if eoc.RECENTES and eoc.RECENTES[0]["estado"] != "marcando":
            break
        time.sleep(0.05)
    assert eoc.RECENTES[0]["estado"] == "marcado"
    assert chamadas[0][1] == "79573"
    assert eoc.pedir("79573", amanha, "x", marcar=falso)["estado"].startswith("ja pedido")


def test_feriados_dias_fechados():
    import feriados
    t = feriados.texto_para_o_modelo("Belo Horizonte", hoje=date(2026, 12, 15), buscar=lambda ano: [])
    fechados, _, resto = t.partition("\n")
    assert "SEM NENHUM ATENDIMENTO" in fechados and "25/12" in fechados and "24/12" in fechados and "01/01" in fechados
    assert "25/12" not in resto  # Natal nao aparece como atendimento especial


def test_radar_cliente_pergunta_greve():
    import radar
    assert radar.PERGUNTA_RADAR.search("Amanhã não teremos greve de ônibus?")
    nada = radar.texto_consulta("Belo Horizonte", hoje=date(2026, 12, 15), eventos=[], em=time.time())
    assert "NENHUM aviso" in nada and "não tenho essa informação" in nada  # instrui a nao dizer so isso
    ev = [{"tipo": "greve", "cidades": ["belo horizonte"], "de": "2026-12-16", "ate": "2026-12-16", "titulo": "Rodoviários anunciam greve"}]
    sim = radar.texto_consulta("Belo Horizonte", hoje=date(2026, 12, 15), eventos=ev, em=time.time())
    assert "greve de transporte 16/12" in sim


def test_data_minima_fim_de_semana_e_sexta_a_noite():
    from datetime import datetime, date
    import expediente
    BRT = expediente.BRT
    sem = lambda *a, **k: []  # sem feriados extras
    # sabado 19/12/2026 -> terca 22/12
    assert expediente.data_minima(datetime(2026, 12, 19, 13, tzinfo=BRT), buscar=sem) == date(2026, 12, 22)
    # sexta 18/12 19h -> terca 22/12; sexta 10h -> nada
    assert expediente.data_minima(datetime(2026, 12, 18, 19, tzinfo=BRT), buscar=sem) == date(2026, 12, 22)
    assert expediente.data_minima(datetime(2026, 12, 18, 10, tzinfo=BRT), buscar=sem) is None
    # quarta 16/12 20h (dia util depois do expediente, nao e sexta) -> nada
    assert expediente.data_minima(datetime(2026, 12, 16, 20, tzinfo=BRT), buscar=sem) is None
