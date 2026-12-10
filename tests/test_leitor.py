"""Testes do leitor do Conexao. A parte com navegador usa um Conexao FALSO local
(nenhum acesso ao sistema real) e so roda se houver Chrome/Chromium na maquina."""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "leitor"))

from forma import caminho_mascarado, forma, pode_passar  # noqa: E402


def test_caminho_mascara_ids_e_valores():
    assert caminho_mascarado("https://api.x/prestadores/216379/editar?id=216379&nome=Ana") == "/prestadores/{id}/editar?id&nome"
    assert caminho_mascarado("https://api.x/clientes") == "/clientes"


def test_forma_nao_guarda_valores():
    f = forma({"nome": "Maria", "cpf": "123", "itens": [{"dia": "2026-12-10", "ok": True}], "x": None})
    texto = json.dumps(f)
    assert "Maria" not in texto and "123" not in texto
    assert f["itens"][1] == {"dia": "data", "ok": "booleano"}


@pytest.mark.parametrize("metodo,url,login,esperado", [
    ("GET", "https://api/x", False, True),
    ("POST", "https://api/x/salvar", False, False),
    ("PUT", "https://api/prestadores/1", False, False),
    ("DELETE", "https://api/clientes/1", True, False),
    ("POST", "https://api/auth/login", True, True),
    ("POST", "https://api/auth/login", False, False),
    ("POST", "https://api/prestadores/1", True, False),
])
def test_trava_so_leitura(metodo, url, login, esperado):
    assert pode_passar(metodo, url, login) is esperado


# ---------------------------------------------------------------- Conexao falso
PAGINA = r"""<!doctype html><html><body><div id=app></div><script>
const api=(m,u,b)=>fetch(u,{method:m,headers:{'content-type':'application/json'},body:b?JSON.stringify(b):undefined}).then(r=>r.json()).catch(()=>null);
function tela(){const a=document.getElementById('app');const h=location.hash||'#/home';
 if(!localStorage.t){a.innerHTML='<div style=display:none><input type=text name=esqueci></div><form id=f><input type=text name=usuario><input type=password name=senha><button>Entrar</button></form>';
  document.getElementById('f').onsubmit=async e=>{e.preventDefault();const u=document.querySelector('[name=usuario]').value;const r=await api('POST','/api/auth/login',{u});if(u!=='usuario@teste'){return;}localStorage.t=r.token;location.hash='#/home';tela();};return;}
 if(h.startsWith('#/atendimentos')){api('GET','/api/atendimentos?inicio=1');a.innerHTML='<span>PENDENTES</span><span id=p>PROGRAMADOS</span><span>PREVISTOS</span>';
  [...a.querySelectorAll('span')].forEach(s=>s.onclick=()=>api('GET','/api/atendimentos?aba='+s.textContent));return;}
 if(/#\/prestadores\/\d+/.test(h)){api('GET','/api/prestadores/7');api('PUT','/api/prestadores/7/visto',{});
  a.innerHTML='<button id=d>DISPONIBILIDADE</button>';document.getElementById('d').onclick=()=>{api('GET','/api/prestadores/7/disponibilidade');
  a.innerHTML+='<div><button id=s>SALVAR</button></div>';document.getElementById('s').onclick=()=>api('POST','/api/prestadores/7/disponibilidade',{});};return;}
 if(h.startsWith('#/prestadores')){api('GET','/api/prestadores');a.innerHTML='<table><tbody><tr><td><a href="#/prestadores/7/editar">Ana</a></td></tr></tbody></table>';return;}
 if(/#\/clientes\/\d+/.test(h)){api('GET','/api/clientes/9');a.innerHTML='<span>DADOS DO CLIENTE</span><span id=l>LOCAIS DE ATENDIMENTO</span>';
  document.getElementById('l').onclick=()=>api('GET','/api/clientes/9/locais');return;}
 if(h.startsWith('#/clientes')){api('GET','/api/clientes');a.innerHTML='<table><tbody><tr><td><a href="#/clientes/9">Empresa X</a></td></tr></tbody></table>';return;}
 a.innerHTML='home';}
window.onhashchange=tela;tela();</script></body></html>"""

DADOS = {
    "/api/auth/login": {"token": "segredo-do-token"},
    "/api/atendimentos": {"itens": [{"data": "2026-12-11", "cliente": "Fulana de Tal", "horario": "08:00"}]},
    "/api/prestadores": [{"id": 7, "nome": "Ana Profissional"}],
    "/api/prestadores/7": {"nome": "Ana Profissional", "cpf": "00011122233", "preferencia": "Comercial"},
    "/api/prestadores/7/disponibilidade": {"segunda": {"manha": True, "tarde": False}},
    "/api/clientes": [{"id": 9, "nome": "Empresa X"}],
    "/api/clientes/9": {"nome": "Empresa X", "telefone": "31999990000"},
    "/api/clientes/9/locais": [{"endereco": "Rua Secreta 10", "area": "BH - Centro"}],
}


def _servidor():
    recebidas: list[tuple[str, str]] = []

    class H(BaseHTTPRequestHandler):
        def _responder(self):
            caminho = self.path.split("?")[0]
            recebidas.append((self.command, caminho))
            if caminho in ("/", "/index.html"):
                corpo, tipo = PAGINA.encode(), "text/html"
            else:
                corpo, tipo = json.dumps(DADOS.get(caminho, {})).encode(), "application/json"
            self.send_response(200)
            self.send_header("content-type", tipo)
            self.end_headers()
            self.wfile.write(corpo)

        do_GET = do_POST = do_PUT = do_DELETE = _responder

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, recebidas


CHROME = os.environ.get("CONEXAO_CHROME") or shutil.which("google-chrome") or shutil.which("chromium")


@pytest.mark.skipif(not CHROME, reason="sem Chrome para o teste com navegador")
def test_descoberta_no_conexao_falso_so_le(monkeypatch):
    pytest.importorskip("playwright")
    srv, recebidas = _servidor()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setenv("CONEXAO_USUARIO", "usuario@teste")
    monkeypatch.setenv("CONEXAO_SENHA", "senha-de-teste")
    import conexao

    monkeypatch.setattr(conexao, "SITE", base)
    monkeypatch.setattr(conexao, "API", __import__("re").compile(r"127\.0\.0\.1"))
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        c = conexao.Conexao(pw, executavel=CHROME)
        c.abrir()
        try:
            reg = conexao.descobrir(c)
            # um clique em SALVAR, mesmo que acontecesse, nao chegaria ao servidor
            c.ir("prestadores/7/editar", "teste")
            c.clicar_texto("DISPONIBILIDADE", "teste")
            c.pagina.locator("#s").click()
            c._calma()
        finally:
            c.fechar()

    escritas = [r for r in recebidas if r[0] != "GET"]
    assert escritas == [("POST", "/api/auth/login")]  # so o login escreveu
    assert {b["metodo"] for b in reg.bloqueadas} >= {"PUT", "POST"}
    caminhos = {r["caminho"] for r in reg.respostas}
    assert {"/api/atendimentos?aba", "/api/prestadores/{id}/disponibilidade", "/api/clientes/{id}/locais"} <= caminhos
    texto = json.dumps(reg.respostas) + json.dumps(reg.eventos)
    for segredo in ("segredo-do-token", "Fulana", "Rua Secreta", "00011122233", "senha-de-teste", "usuario@teste"):
        assert segredo not in texto
    with pytest.raises(ValueError):
        c.clicar_texto("SALVAR", "x")
