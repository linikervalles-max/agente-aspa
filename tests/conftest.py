import os

# Os testes comparam textos exatos: o aviso de privacidade é testado à parte.
os.environ.setdefault("AGENTE_AVISO_PRIVACIDADE", "")
# a data minima de fim de semana depende do dia em que os testes rodam: testada a parte (test_eoc)
os.environ.setdefault("AGENTE_DATA_MINIMA", "0")

# Sem rede nos testes: feriados usam so a lista fixa, CNPJ nao consulta.
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _sem_rede_publica(monkeypatch):
    import cnpj
    import feriados
    monkeypatch.setattr(feriados, "_buscar", lambda ano: [])
    monkeypatch.setattr(cnpj, "_buscar", lambda c: {})


@pytest.fixture(autouse=True)
def _dentro_do_expediente(monkeypatch):
    # os testes nao dependem do horario em que rodam; o aviso fora do expediente e testado a parte
    import expediente
    monkeypatch.setattr(expediente, "proximo_horario", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _radar_sem_rede(monkeypatch):
    import radar
    monkeypatch.setattr(radar, "estado", lambda esperar=False: {"em": 0, "eventos": [], "erros": {}})
