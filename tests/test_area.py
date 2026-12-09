"""Testes da area de atendimento, com um mapa de exemplo (sem internet)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from area import achar_cep, classificar_endereco, ler_kml, verificar_cep  # noqa: E402
from test_agente import ClienteFalso, corpo, decisao  # noqa: E402
from agente import AgenteAspa  # noqa: E402

# Dois quadrados: um da nossa unidade, outro de outra unidade (lon, lat).
KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>Areas</name>
<Folder><name>Unidades BH</name>
<Placemark><name>BH Centro-Sul</name><Polygon><outerBoundaryIs><LinearRing><coordinates>
-43.96,-19.95,0 -43.92,-19.95,0 -43.92,-19.91,0 -43.96,-19.91,0 -43.96,-19.95,0
</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
<Placemark><name>BH Leste</name><Polygon><outerBoundaryIs><LinearRing><coordinates>
-43.92,-19.93,0 -43.88,-19.93,0 -43.88,-19.89,0 -43.92,-19.89,0 -43.92,-19.93,0
</coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
</Folder></Document></kml>"""
AREAS = tuple(ler_kml(KML))


def test_le_o_mapa():
    assert [a["nome"] for a in AREAS] == ["BH Centro-Sul", "BH Leste"]


def test_contagem_inteira_e_nossa():
    r = classificar_endereco("Contagem", "Eldorado", None, AREAS)
    assert (r["resultado"], r["unidade"]) == ("nossa", "Contagem")


def test_ponto_no_poligono():
    assert classificar_endereco("Belo Horizonte", "", (-43.94, -19.93), AREAS)["resultado"] == "nossa"
    assert classificar_endereco("Belo Horizonte", "", (-43.90, -19.91), AREAS)["resultado"] == "outra_unidade"
    assert classificar_endereco("Belo Horizonte", "", (-44.00, -19.85), AREAS)["resultado"] == "neutra"


def test_sem_coordenada_usa_bairros():
    assert classificar_endereco("Belo Horizonte", "Funcionários", None, AREAS)["resultado"] == "nossa"
    assert classificar_endereco("Belo Horizonte", "Santa Efigênia", None, AREAS)["resultado"] == "outra_unidade"
    assert classificar_endereco("Belo Horizonte", "Pampulha", None, AREAS)["resultado"] == "conferir"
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
