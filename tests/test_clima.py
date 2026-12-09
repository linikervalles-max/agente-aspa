import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import clima  # noqa: E402


def test_formata_previsao_e_usa_cidade():
    dados = {"daily": {"time": ["2026-12-10", "2026-12-11"], "precipitation_probability_max": [80, 10],
                       "precipitation_sum": [12.3, 0]}}
    pedidos = []
    def buscar(lat, lon):
        pedidos.append((lat, lon))
        return dados
    clima._CACHE.clear()
    t = clima.previsao("Contagem", buscar=buscar)
    assert "qui 10/12: chuva forte" in t and "sex 11/12: seco" in t
    assert pedidos == [clima.CIDADES["contagem"]]


def test_falha_devolve_vazio():
    clima._CACHE.clear()
    def falha(lat, lon):
        raise RuntimeError("fora do ar")
    assert clima.previsao("BH", buscar=falha) == ""


def test_previsao_chega_ao_modelo():
    import json
    from test_agente import ClienteFalso, corpo, decisao
    from agente import AgenteAspa
    cli = ClienteFalso([decisao(["Pra quinta a previsão é de chuva. Que tal sexta?"])])
    AgenteAspa(cliente=cli, documento="doc", clima=lambda c: "qui 10/12: chuva forte (80%, 12 mm)").processar(corpo("fachada na quinta"))
    assert "chuva forte" in json.dumps(cli.chamadas[0]["messages"], ensure_ascii=False)
