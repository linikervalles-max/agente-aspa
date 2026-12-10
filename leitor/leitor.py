"""Leitor do Conexao (servico separado no Railway).

Fase 1 (agora): MODO DESCOBERTA. Entra no Conexao, passa pelas telas de atendimentos,
profissionais (ficha + disponibilidade) e clientes (ficha + locais), e grava no Postgres
SO O FORMATO das respostas da API (chaves e tipos, sem valores) e as requisicoes que a
trava bloqueou. Com isso escrevemos a fase 2 (carga da madrugada e agenda a cada 10 min).

Variaveis: CONEXAO_USUARIO, CONEXAO_SENHA, DATABASE_URL. Opcional: CONEXAO_MODO
(descoberta | parado), CONEXAO_CHROME (caminho do Chrome, so para teste local).
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from conexao import Conexao, LoginFalhou, descobrir

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("leitor")

_CRIAR = """
CREATE TABLE IF NOT EXISTS conexao_descoberta (
    id        BIGSERIAL PRIMARY KEY,
    quando    TIMESTAMPTZ NOT NULL DEFAULT now(),
    ok        BOOLEAN NOT NULL,
    resultado JSONB NOT NULL
);
"""


def gravar(ok: bool, resultado: dict) -> None:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        log.info("sem DATABASE_URL; resultado so no log: %s", json.dumps(resultado, ensure_ascii=False)[:4000])
        return
    import psycopg

    with psycopg.connect(url, connect_timeout=10) as con:
        con.execute(_CRIAR)
        con.execute("INSERT INTO conexao_descoberta (ok, resultado) VALUES (%s, %s::jsonb)",
                    (ok, json.dumps(resultado, ensure_ascii=False, default=str)))


def rodar_descoberta() -> dict:
    from playwright.sync_api import sync_playwright

    inicio = time.monotonic()
    with sync_playwright() as pw:
        c = Conexao(pw)
        try:
            c.abrir()
            reg = descobrir(c)
            ok, erro = True, ""
        except LoginFalhou as e:
            reg, ok, erro = c.reg, False, f"login: {e}"
        except Exception as e:
            reg, ok, erro = c.reg, False, f"{type(e).__name__}: {str(e)[:200]}"
        finally:
            c.fechar()
    resultado = {"erro": erro, "segundos": round(time.monotonic() - inicio, 1), "eventos": reg.eventos,
                 "bloqueadas": reg.bloqueadas, "respostas": reg.respostas, "endpoints": reg.endpoints}
    gravar(ok, resultado)
    log.info("descoberta %s em %.0fs: %d respostas, %d bloqueadas, erro=%s",
             "ok" if ok else "FALHOU", resultado["segundos"], len(reg.respostas), len(reg.bloqueadas), erro or "-")
    return resultado


_ULTIMO: dict = {"estado": "ainda nao rodou"}


class _Pagina(BaseHTTPRequestHandler):
    """GET /descoberta (usuario qualquer + PAINEL_SENHA): mostra o ultimo resultado, so formatos."""

    def do_GET(self):  # noqa: N802
        senha = os.environ.get("PAINEL_SENHA", "")
        auth = self.headers.get("authorization", "")
        ok = False
        if senha and auth.lower().startswith("basic "):
            try:
                ok = hmac.compare_digest(base64.b64decode(auth[6:]).decode().partition(":")[2], senha)
            except Exception:
                ok = False
        if self.path.split("?")[0] == "/resumo":
            # sem senha: so nomes de telas, caminhos da API e nomes de campos (nenhum valor, nenhum dado pessoal)
            import html as _html
            linhas = [f"estado: {_ULTIMO.get('estado')}  erro: {_ULTIMO.get('erro') or '-'}", "", "EVENTOS"]
            linhas += [f"- {e}" for e in _ULTIMO.get("eventos") or []]
            linhas += ["", "BLOQUEADAS"] + [f"- {b.get('tela')} {b.get('metodo')} {b.get('caminho', '')[:80]}"
                                            for b in _ULTIMO.get("bloqueadas") or []]
            respostas = [r for r in _ULTIMO.get("respostas") or [] if "i18n" not in r.get("caminho", "")]
            respostas.sort(key=lambda r: r.get("tela") != "api-direta")  # amostras diretas primeiro
            vistos: set[str] = set()
            linhas += ["", "RESPOSTAS DA API (campos; [api-direta] primeiro)"]
            for r in respostas:
                chave = f"{r.get('metodo')} {r.get('caminho')}"
                if chave in vistos or r.get("forma") == "omitida":
                    continue
                vistos.add(chave)
                linhas.append(f"\n[{r.get('tela')}] {chave} -> {r.get('status')}")
                linhas.append(json.dumps(r.get("forma"), ensure_ascii=False, default=str))
            linhas += ["", "ENDPOINTS NO CODIGO DO SITE"] + list(_ULTIMO.get("endpoints") or [])
            corpo = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                     "<pre style='white-space:pre-wrap;font-size:12px'>" + _html.escape("\n".join(linhas)) + "</pre>").encode()
            self._enviar(200, corpo, "text/html; charset=utf-8")
        elif self.path.split("?")[0] in ("/saude", "/"):
            # sem senha: so o estado, o erro e contagens (nenhum formato, nenhum dado)
            resumo = {"estado": _ULTIMO.get("estado"), "erro": _ULTIMO.get("erro"), "segundos": _ULTIMO.get("segundos"),
                      "eventos": len(_ULTIMO.get("eventos") or []), "respostas": len(_ULTIMO.get("respostas") or []),
                      "bloqueadas": len(_ULTIMO.get("bloqueadas") or []), "painel_senha_configurada": bool(senha)}
            self._enviar(200, json.dumps(resumo, ensure_ascii=False).encode(), "text/plain; charset=utf-8")
        elif not ok:
            texto = ("Falta a variavel PAINEL_SENHA neste servico." if not senha
                     else "Digite qualquer usuario e a PAINEL_SENHA.")
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="leitor"')
            self.send_header("content-type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(texto.encode())
        else:
            import html as _html
            texto = json.dumps(_ULTIMO, ensure_ascii=False, indent=1, default=str)
            corpo = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                     "<title>descoberta</title><pre style='white-space:pre-wrap;font-size:12px'>"
                     + _html.escape(texto) + "</pre>").encode()
            self._enviar(200, corpo, "text/html; charset=utf-8")

    def _enviar(self, status: int, corpo: bytes, tipo: str) -> None:
        self.send_response(status)
        self.send_header("content-type", tipo)
        self.send_header("content-length", str(len(corpo)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def log_message(self, *a):
        pass


def _servir_pagina() -> None:
    porta = os.environ.get("PORT")
    if porta:
        srv = ThreadingHTTPServer(("0.0.0.0", int(porta)), _Pagina)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log.info("pagina /descoberta na porta %s", porta)


def main() -> None:
    _servir_pagina()
    modo = os.environ.get("CONEXAO_MODO", "descoberta")
    if modo == "descoberta":
        _ULTIMO.clear()
        _ULTIMO["estado"] = "rodando"
        _ULTIMO.update(rodar_descoberta())
        _ULTIMO["estado"] = "concluida"
    log.info("leitor em espera (modo %s). Para rodar de novo, faca Redeploy no Railway.", modo)
    while True:  # fica de pe para o Railway nao reiniciar em loop
        time.sleep(3600)


if __name__ == "__main__":
    main()
