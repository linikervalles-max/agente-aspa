from datetime import date, datetime, timedelta

import agente


class CxFalso:
    def __init__(self, livre_em):
        self.livre_em, self.chamadas = livre_em, []

    def vagas(self, data, turnos, perfil, profissional=""):
        self.chamadas.append((data, tuple(turnos)))
        if data == self.livre_em and turnos == ["tarde"]:
            return {"resultado": "ha_vaga", "profissional": "livre"}
        return {"resultado": "sem_vaga", "profissional": "indisponivel"}

    def descrever_vagas(self, *a):
        return "x"


def _proximo_util(d):
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def test_acha_o_primeiro_dia_livre(monkeypatch):
    monkeypatch.setattr(agente.expediente, "dia_util", lambda d, c="": d.weekday() < 5)
    hoje = datetime.now(agente.BRT).date()
    inicio = _proximo_util(hoje + timedelta(days=1))
    livre = _proximo_util(_proximo_util(inicio + timedelta(days=1)) + timedelta(days=1))
    ag = agente.AgenteAspa.__new__(agente.AgenteAspa)
    ag.conexao = CxFalso(livre.isoformat())
    ctx = {"pedido": {}, "area": {}}
    t = ag._consultar_vaga(ctx, None, {"data": inicio.isoformat(), "turnos": [], "profissional": "Regina",
                                       "proximo_livre": True}, {})
    assert f"{livre:%d/%m}" in t and "tarde" in t and "Nunca proponha dia por dia" in t
    assert f"{inicio:%d/%m}" in t  # dia cheio listado
    assert len({c[0] for c in ag.conexao.chamadas}) == 3  # parou no 1o livre


def test_sem_proximo_livre_consulta_so_o_dia(monkeypatch):
    hoje = datetime.now(agente.BRT).date()
    inicio = _proximo_util(hoje + timedelta(days=1))
    ag = agente.AgenteAspa.__new__(agente.AgenteAspa)
    ag.conexao = CxFalso("")
    ag._consultar_vaga({"pedido": {}}, None, {"data": inicio.isoformat(), "turnos": [], "profissional": "Regina",
                                               "proximo_livre": False}, {})
    assert {c[0] for c in ag.conexao.chamadas} == {inicio.isoformat()}


def test_uma_busca_por_conversa(monkeypatch):
    monkeypatch.setattr(agente.expediente, "dia_util", lambda d, c="": d.weekday() < 5)
    hoje = datetime.now(agente.BRT).date()
    inicio = _proximo_util(hoje + timedelta(days=1))
    ag = agente.AgenteAspa.__new__(agente.AgenteAspa)
    ag.conexao = CxFalso("")  # cheia em todos
    ctx = {"pedido": {}, "area": {}}
    ped = {"data": inicio.isoformat(), "turnos": [], "profissional": "Regina", "proximo_livre": True}
    ag._consultar_vaga(ctx, None, ped, {})
    assert len({c[0] for c in ag.conexao.chamadas}) == 5  # padrao 5 dias uteis
    ag.conexao.chamadas.clear()
    ag._consultar_vaga(ctx, None, ped, {})
    assert {c[0] for c in ag.conexao.chamadas} == {inicio.isoformat()}  # 2a vez: so o dia pedido
