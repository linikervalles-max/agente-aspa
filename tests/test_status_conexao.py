import os, sys
from types import SimpleNamespace
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import servidor  # noqa: E402


def test_falta_variavel(monkeypatch):
    monkeypatch.delenv("LEITOR_URL", raising=False)
    monkeypatch.setenv("LEITOR_TOKEN", "x")
    nome, cor, txt, faz = servidor._status_conexao()
    assert cor == "erro" and "LEITOR_URL" in txt and "agente" in faz


def test_token_diferente_e_login(monkeypatch):
    import httpx
    monkeypatch.setenv("LEITOR_URL", "https://leitor.exemplo")
    monkeypatch.setenv("LEITOR_TOKEN", "x")

    def get(url, headers=None, timeout=None):
        if url.endswith("/saude"):
            return SimpleNamespace(status_code=200, json=lambda: {"login": "ok", "ultimas": [{"tipo": "dia", "ok": True, "fim": "2026-12-11T17:40:00"}]})
        return SimpleNamespace(status_code=401, json=lambda: {})
    monkeypatch.setattr(httpx, "get", get)
    nome, cor, txt, faz = servidor._status_conexao()
    assert cor == "erro" and "DIFERENTE" in txt and "login no Conexão: ok" in txt and "leitura de dia: ok" in txt
