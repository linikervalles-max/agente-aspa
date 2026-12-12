"""Reativacao de clientes: leitura leve do Conexao (API falsa) e o painel/opt-out do agente."""

from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "leitor"))
os.environ.setdefault("CONEXAO_INTERVALO_S", "0")

import reativacao as r  # noqa: E402  (o do leitor)
import reativacao_painel as rp  # noqa: E402

HOJE = date(2026, 12, 11)


def _os(id_, cliente, data, tel="(31) 99876-5432", zona=3):
    return {"id": id_, "date_attendance": data, "status": 4, "zone_id": zona,
            "client": {"id": cliente, "name": f"MARIA SILVA {cliente}", "phone1": tel},
            "service": {"name": "Diária 4h"}, "providers": [], "shifts": []}


class Api:
    def __init__(self, dia, depois, ignora_filtro=False):
        self.dia, self.depois, self.ignora = dia, depois, ignora_filtro
        self.chamadas = []

    def __call__(self, caminho, params):
        self.chamadas.append((caminho, dict(params)))
        if caminho.endswith("zones"):
            return 200, {"data": [{"id": 3, "name": "Contagem"}, {"id": 4, "name": "BH - Centro"}]}
        if "filter[client_id]" in params:
            cid = int(params["filter[client_id]"])
            if self.ignora:
                return 200, {"order_services": [_os(1, 999, "2026-12-01")]}
            return 200, {"order_services": [_os(50, cid, "2026-12-20")] if cid in self.depois else []}
        return 200, {"order_services": self.dia, "meta": {"page": {"count": len(self.dia), "last": 1}}}


def test_dias_alvo_pega_o_dia_e_volta_sem_repetir():
    alvo = date(2026, 10, 27)  # 45 dias antes de 11/12
    assert r.dias_alvo(HOJE, set(), 45, 180, 2) == [alvo, date(2026, 10, 26), date(2026, 10, 25)]
    assert r.dias_alvo(HOJE, {alvo, date(2026, 10, 26)}, 45, 180, 2) == [date(2026, 10, 25), date(2026, 10, 24), date(2026, 10, 23)]
    assert len(r.dias_alvo(HOJE, set(), 45, 46, 5)) == 2  # respeita a janela


def test_varrer_so_quem_nao_tem_nada_depois():
    dia = [_os(1, 10, "2026-10-27"), _os(2, 11, "2026-10-27", zona=4), _os(3, 12, "2026-10-27", tel=""),
           _os(4, 10, "2026-10-27")]
    api = Api(dia, depois={10})
    cands, resumo = r.varrer(api, HOJE, [date(2026, 10, 27)])
    assert [c["cliente_id"] for c in cands] == [11]
    assert cands[0]["unidade"] == "BH Centro-Sul" and cands[0]["ultimo"] == date(2026, 10, 27)
    assert resumo[0] == {"data": date(2026, 10, 27), "clientes": 2, "candidatos": 1, "filtro_ignorado": 0}
    # poucos pedidos: areas + 1 pagina do dia + 1 por cliente com telefone
    assert len(api.chamadas) <= 5


def test_filtro_ignorado_nao_vira_candidato():
    api = Api([_os(1, 10, "2026-10-27")], depois=set(), ignora_filtro=True)
    cands, resumo = r.varrer(api, HOJE, [date(2026, 10, 27)])
    assert cands == [] and resumo[0]["filtro_ignorado"] == 1


def test_optout_so_com_o_texto_do_botao():
    assert rp.e_optout("Não quero receber")
    assert rp.e_optout("nao quero receber!")
    assert not rp.e_optout("não quero")
    assert not rp.e_optout("Agendar atendimento")


def test_texto_e_csv():
    c = {"cliente_id": 1, "nome": "LINIKER VALLES", "telefone": "31998765432", "ultimo": date(2026, 10, 27),
         "unidade": "Contagem"}
    t = rp.texto_da_mensagem(c)
    assert "Olá, Liniker," in t and "27/10/2026" in t and "Maria Brasileira Contagem" in t
    linhas = rp.csv_aprovados([c]).lstrip("﻿").splitlines()
    assert linhas[1] == "5531998765432;Liniker;27/10/2026;Contagem"


def test_servidor_responde_optout_sem_ia(monkeypatch):
    monkeypatch.setenv("AGENTE_TOKEN", "segredo")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    import importlib
    import servidor
    importlib.reload(servidor)
    from fastapi.testclient import TestClient
    servidor._agente = None  # se chamasse a IA, quebraria
    c = TestClient(servidor.app)
    corpo = {"message": {"type": "text", "text": "Não quero receber"}, "phone": "5531998765432", "context": {}}
    r_ = c.post("/aspa", json=corpo, headers={"Authorization": "Bearer segredo"}).json()
    assert r_["messages"] == [{"text": rp.RESPOSTA_OPTOUT}] and "variable" not in r_


def test_lista_pela_planilha_sem_conexao():
    from datetime import date
    import reativacao_painel as rp
    linhas = [("3198887777", {"nome": "Ana", "ultimo_atendimento": "01/10/2026", "locais": ["Residencial, Casa, Rua X, 1, Eldorado, Contagem - MG"]}),
              ("3133334444", {"nome": "Fixo", "ultimo_atendimento": "01/10/2026"}),
              ("3197776666", {"nome": "Recente", "ultimo_atendimento": "01/12/2026"}),
              ("3196665555", {"nome": "Antigo", "ultimo_atendimento": "01/01/2025"})]
    cand, cont = rp.candidatos_da_planilha(linhas, date(2026, 12, 12))
    assert [c["nome"] for c in cand] == ["Ana"] and cont["sem_celular"] == 1
    assert cand[0]["telefone"] == "5531998887777" and cand[0]["unidade"] == "Contagem"
