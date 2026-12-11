import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mapas  # noqa: E402


def test_rota_onibus_formata_linhas():
    resp = {"routes": [{"duration": "2700s", "legs": [{"steps": [
        {"travelMode": "WALK", "staticDuration": "300s"},
        {"travelMode": "TRANSIT", "transitDetails": {"transitLine": {"nameShort": "4103"}, "headsign": "Savassi",
         "stopDetails": {"departureStop": {"name": "Av. Amazonas 500"}, "arrivalStop": {"name": "Pça Diogo"}}}},
        {"travelMode": "WALK", "staticDuration": "240s"}]}]}]}
    t = mapas.rota_onibus("A", "B", post=lambda c, f: resp)
    assert "4103" in t and "Av. Amazonas 500" in t and "Pça Diogo" in t and "~45 min" in t


def test_transito_intenso():
    t = mapas.transito("Rua X, BH", post=lambda c, f: {"routes": [{"duration": "2400s", "staticDuration": "1200s"}]})
    assert "intenso" in t


def test_agente_consulta_mapa_e_responde_de_novo():
    from test_agente import ClienteFalso, corpo, decisao
    from agente import AgenteAspa
    d1 = decisao([""])
    d1["consulta_mapa"] = {"tipo": "transito", "origem": "", "destino": "Rua X, 10, Savassi, BH"}
    cli = ClienteFalso([d1, decisao(["O trânsito aí na região tá bem pesado agora, pode ser isso. Já tô vendo com ela."], "reclamacao")])
    pedidos = []
    ag = AgenteAspa(cliente=cli, documento="doc", mapas=lambda p, c: pedidos.append(p) or "trânsito intenso agora (40 min)")
    out = ag.processar(corpo("a moça ainda não chegou"))
    assert pedidos and pedidos[0]["tipo"] == "transito"
    assert "trânsito intenso" in json.dumps(cli.chamadas[1]["messages"], ensure_ascii=False)
    assert out["variable"] == "reclamacao"


def test_fluxo_da_prestadora_avisa_o_modelo():
    from test_agente import ClienteFalso, corpo, decisao
    from agente import AgenteAspa
    cli = ClienteFalso([decisao(["Me passa onde você tá agora?"])])
    AgenteAspa(cliente=cli, documento="doc").processar({**corpo("como chego no atendimento?"), "_publico": "prestadora"})
    assert "PROFISSIONAL DA NOSSA EQUIPE" in json.dumps(cli.chamadas[0]["messages"], ensure_ascii=False)


def test_resumo_rota_onibus_e_carro(monkeypatch):
    import mapas
    monkeypatch.setenv("GOOGLE_MAPS_KEY", "x")

    def post(corpo, campos):
        if corpo["travelMode"] == "TRANSIT":
            return {"routes": [{"duration": "2400s", "travelAdvisory": {"transitFare": {"units": "5", "nanos": 750000000}},
                                "legs": []}]}
        return {"routes": [{"duration": "1200s", "staticDuration": "900s", "distanceMeters": 8300}]}
    r = mapas.resumo_rota("A", "B", post=post)
    assert r["onibus_min"] == 40 and r["onibus_tarifa"] == "R$ 5,75"
    assert r["carro_min"] == 20 and r["distancia_km"] == 8.3 and r["carro_chegada"]


def test_ordenar_por_tempo(monkeypatch):
    import mapas
    monkeypatch.setenv("GOOGLE_MAPS_KEY", "x")
    itens = [{"originIndex": 0, "duration": "3000s", "condition": "ROUTE_EXISTS"},
             {"originIndex": 1, "duration": "900s", "condition": "ROUTE_EXISTS"},
             {"originIndex": 2, "condition": "ROUTE_NOT_FOUND"}]
    r = mapas.ordenar_por_tempo([("a", "x"), ("b", "y"), ("c", "z")], "cliente", post=lambda c: itens)
    assert [i["id"] for i in r] == ["b", "a"]
