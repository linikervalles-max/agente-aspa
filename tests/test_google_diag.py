import google_diag


def test_dicas_pelo_texto_do_google():
    assert "PROJETO DA CHAVE" in google_diag.dica("This API project is not authorized... API has not been used in project 1 before or it is disabled. not activated")
    assert "RESTRIÇÃO DE API" in google_diag.dica("This API key is not authorized to use this API.")
    assert "FATURAMENTO" in google_diag.dica("You must enable Billing on the Google Cloud Project")
    assert "SITES" in google_diag.dica("API keys with referer restrictions cannot be used with this API.")
    assert google_diag.dica("") == ""


def test_sem_chave_nao_testa(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_KEY", raising=False)
    assert google_diag.testar(forcar=True) == {}


def test_erro_esconde_chave(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_KEY", "SEGREDO123")
    monkeypatch.setattr(google_diag, "TESTES", {"Geo": lambda k: ("REQUEST_DENIED", f"key {k} not authorized to use this API")})
    g = google_diag.testar(forcar=True)
    r = g["apis"]["Geo"]
    assert "SEGREDO123" not in r["erro"] and r["status"] == "REQUEST_DENIED" and "RESTRIÇÃO" in r["dica"]
    google_diag._CACHE.clear()
