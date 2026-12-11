import os

# Os testes comparam textos exatos: o aviso de privacidade é testado à parte.
os.environ.setdefault("AGENTE_AVISO_PRIVACIDADE", "")

# Sem rede nos testes: feriados usam so a lista fixa, CNPJ nao consulta.
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _sem_rede_publica(monkeypatch):
    import cnpj
    import feriados
    monkeypatch.setattr(feriados, "_buscar", lambda ano: [])
    monkeypatch.setattr(cnpj, "_buscar", lambda c: {})
