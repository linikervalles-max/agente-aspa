"""Testes da area de atendimento, com um mapa de exemplo (sem internet)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from area import achar_cep, areas_do_mapa, classificar_endereco, ler_kml, verificar_cep  # noqa: E402
from test_agente import ClienteFalso, corpo, decisao  # noqa: E402
from agente import AgenteAspa  # noqa: E402

# Dois quadrados: um da nossa unidade, outro de outra unidade (lon, lat).
KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>Areas</name>
<Folder><name>Unidades BH</name>
<Placemark><name>Centro, Belo Horizonte, MG</name><Polygon><outerBoundaryIs><LinearRing><coordinates>
-43.96,-19.95,0 -43.92,-19.95,0 -43.92,-19.91,0 -43.96,-19.91,0 -43.96,-19.95,0
</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
<Placemark><name>Prado, Belo Horizonte, MG</name><Polygon><outerBoundaryIs><LinearRing><coordinates>
-43.92,-19.93,0 -43.88,-19.93,0 -43.88,-19.89,0 -43.92,-19.89,0 -43.92,-19.93,0
</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
</Folder></Document></kml>"""
AREAS = tuple(ler_kml(KML))


def test_le_o_mapa():
    assert [a["nome"] for a in AREAS] == ["Centro, Belo Horizonte, MG", "Prado, Belo Horizonte, MG"]


def test_contagem_inteira_e_nossa():
    r = classificar_endereco("Contagem", "Eldorado", None, AREAS)
    assert (r["resultado"], r["unidade"]) == ("nossa", "Contagem")


def test_ponto_no_poligono():
    assert classificar_endereco("Belo Horizonte", "", (-43.94, -19.93), AREAS)["resultado"] == "nossa"
    assert classificar_endereco("Belo Horizonte", "", (-43.90, -19.91), AREAS)["resultado"] == "outra_unidade"
    assert classificar_endereco("Belo Horizonte", "", (-44.00, -19.85), AREAS)["resultado"] == "neutra"


def test_sem_coordenada_usa_bairros():
    assert classificar_endereco("Belo Horizonte", "Funcionários", None, AREAS)["resultado"] == "nossa"
    assert classificar_endereco("Belo Horizonte", "Sion", None, AREAS)["resultado"] == "nossa"
    assert classificar_endereco("Belo Horizonte", "Santa Efigênia", None, AREAS)["resultado"] == "nossa"
    r = classificar_endereco("Belo Horizonte", "Gutierrez", None, AREAS)
    assert (r["resultado"], r["unidade"]) == ("outra_unidade", "Maria Brasileira Buritis")
    assert classificar_endereco("Belo Horizonte", "Barreiro", None, AREAS)["resultado"] == "neutra"
    assert classificar_endereco("Belo Horizonte", "Bairro Que Nao Existe", None, AREAS)["resultado"] == "conferir"
    assert classificar_endereco("Betim", "Centro", None, AREAS)["resultado"] == "conferir"


def test_acha_cep_no_texto():
    assert achar_cep("meu cep é 30.130-100, obrigado") == "30130100"
    assert achar_cep("32040-000") == "32040000"
    assert achar_cep("telefone 31999887766") is None


def test_cep_inexistente():
    assert verificar_cep("00000000", consultar=lambda c: None)["resultado"] == "conferir"


def test_agente_recebe_area_conferida():
    cli = ClienteFalso([decisao(["Obrigado!"])])
    vistos = []

    def falso(cep):
        vistos.append(cep)
        return {"cep": cep, "resultado": "outra_unidade", "unidade": "outra", "motivo": "teste"}

    out = AgenteAspa(cliente=cli, documento="doc", verificar_area=falso).processar(corpo("CEP 30150-000"))
    assert vistos == ["30150000"]
    assert out["context"]["area"]["resultado"] == "outra_unidade"
    enviado = json.dumps(cli.chamadas[0]["messages"], ensure_ascii=False)
    assert "Área conferida pelo CEP" in enviado and "outra_unidade" in enviado


def test_falha_no_cep_nao_derruba_o_atendimento():
    cli = ClienteFalso([decisao(["Certo!"])])

    def quebra(cep):
        raise RuntimeError("fora do ar")

    out = AgenteAspa(cliente=cli, documento="doc", verificar_area=quebra).processar(corpo("30150000"))
    assert out["messages"] == [{"text": "Certo!"}]
    assert out["context"]["area"]["resultado"] == "conferir"


# ---- mapa real da rede (areas.kml), com pontos aproximados de cada bairro
MAPA = tuple(ler_kml((Path(__file__).resolve().parents[1] / "areas.kml").read_bytes()))


def _bh(lon, lat):
    return classificar_endereco("Belo Horizonte", "", (lon, lat), MAPA)["resultado"]


def test_mapa_real_centro_sul_e_nosso():
    for lon, lat in [(-43.9378, -19.9191), (-43.9345, -19.9380), (-43.9445, -19.9300), (-43.9500, -19.9220)]:
        assert _bh(lon, lat) == "nossa"  # Praça Sete, Savassi, Lourdes, Barro Preto


def test_mapa_real_outras_unidades():
    assert _bh(-43.9620, -19.9230) == "outra_unidade"  # Prado
    assert _bh(-43.9700, -19.8530) == "outra_unidade"  # Pampulha
    assert _bh(-44.0280, -19.9760) == "neutra"  # Barreiro: sem demarcação


def test_mapa_real_belvedere_e_nosso():
    assert _bh(-43.9440, -19.9760) == "nossa"  # Belvedere
    assert _bh(-43.9330, -19.9530) == "nossa"  # Sion


def test_cep_usa_bairro_dos_correios(monkeypatch):
    import area
    monkeypatch.setattr(area, "_viacep", lambda c: {"cidade": "Belo Horizonte", "uf": "MG", "bairro": "Gutierrez", "rua": "Rua X"})
    monkeypatch.setattr(area, "_brasilapi", lambda c: None)
    monkeypatch.setattr(area, "geocodificar", lambda *a: None)
    r = area.verificar_cep("30441000")
    assert (r["bairro"], r["resultado"], r["unidade"]) == ("Gutierrez", "outra_unidade", "Maria Brasileira Buritis")


def test_bairro_de_regional_de_outra_unidade_nunca_vira_nosso():
    r = classificar_endereco("Belo Horizonte", "João Pinheiro", None, areas_do_mapa())
    assert r["resultado"] == "outra_unidade" and "Prado" in r["unidade"]
    r = classificar_endereco("Belo Horizonte", "João Pinheiro", (-43.993, -19.909), areas_do_mapa())
    assert r["resultado"] == "outra_unidade"


def test_distancia_ate_a_area():
    from area import distancia_km
    quadrado = {"nome": "x", "aneis": [[(0.0, 0.0), (0.01, 0.0), (0.01, 0.01), (0.0, 0.01)]]}
    assert distancia_km((0.005, 0.005), quadrado) == 0.0
    assert 1.0 < distancia_km((0.02, 0.005), quadrado) < 1.2  # ~1,1 km a leste
