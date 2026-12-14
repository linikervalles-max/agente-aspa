"""Leitor do Conexao (servico separado no Railway).

Modo padrao (CONEXAO_MODO=sincronizar): fase 2, copia agenda, profissionais e clientes para o
Postgres (ver sincronizar.py e rotina.py). O agente le SO essas tabelas.

Fase 1 (CONEXAO_MODO=descoberta): MODO DESCOBERTA. Entra no Conexao, passa pelas telas de atendimentos,
profissionais (ficha + disponibilidade) e clientes (ficha + locais), e grava no Postgres
SO O FORMATO das respostas da API (chaves e tipos, sem valores) e as requisicoes que a
trava bloqueou. Com isso escrevemos a fase 2 (carga da madrugada e agenda a cada 10 min).

Variaveis: CONEXAO_USUARIO, CONEXAO_SENHA, DATABASE_URL. Opcional: CONEXAO_MODO
(sincronizar | descoberta | parado), LEITOR_TOKEN (libera /cliente para o agente), CONEXAO_CHROME (caminho do Chrome, so para teste local).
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

from conexao import Conexao, LoginFalhou, api_get, descobrir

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
_ROTINA = None  # rotina.Rotina quando no modo sincronizar


def abrir_sessao():
    """Abre o navegador, entra e devolve (get, fechar). get so faz GET na API."""
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    c = Conexao(pw)
    try:
        c.abrir()
        c.entrar()
        c.ir("atendimentos", "atendimentos")  # a tela chama a API e o leitor pega a autorizacao
        for _ in range(30):
            if c._auth and c._api_base:
                break
            c.pagina.wait_for_timeout(500)
        if not c._auth:
            raise LoginFalhou("entrei, mas nao achei a autorizacao da API")
    except Exception:
        c.fechar()
        pw.stop()
        raise

    def fechar():
        c.fechar()
        pw.stop()

    return (lambda caminho, params: api_get(c, caminho, params)), fechar


def _pagina_evolucao() -> str:
    """Pagina simples para o celular, que se atualiza sozinha: passo atual e resultado (so contagens)."""
    import html as _h
    from datetime import timezone as _tz, timedelta as _td
    import sincronizar as _s

    def hora(iso: str) -> str:
        try:
            from datetime import datetime as _dt
            return _dt.fromisoformat(iso).astimezone(_tz(_td(hours=-3))).strftime("%d/%m %H:%M")
        except Exception:
            return iso

    sit = _situacao()
    linhas = []
    rodando = sit.get("rodando_agora")
    if rodando:
        p = dict(_s.PROGRESSO)
        etapa = p.get("etapa") or rodando
        conta = ""
        if p.get("feitos") is not None:
            conta = f"{p['feitos']}" + (f" de {p['total']}" if p.get("total") else "")
            if p.get("total"):
                pct = min(100, int(100 * p["feitos"] / max(1, p["total"])))
                conta += f" <div style='background:#ddd;border-radius:6px'><div style='width:{pct}%;background:#2e7d32;height:14px;border-radius:6px'></div></div>"
        decorrido = int(time.time() - p["desde"]) if p.get("desde") else 0
        linhas.append(f"<h2>⏳ Rodando: {_h.escape(str(etapa))}</h2><p>{conta}</p>"
                      + (f"<p>há {decorrido // 60} min {decorrido % 60} s</p>" if decorrido else ""))
    else:
        linhas.append("<h2>⏸️ Parado agora</h2>")
    linhas.append(f"<p><b>Login:</b> {_h.escape(str(sit.get('login') or 'ok'))}</p>")
    linhas.append("<p><b>No banco:</b> "
                  f"{sit.get('conexao_agenda', '?')} atendimentos, {sit.get('conexao_profissionais', '?')} profissionais, "
                  f"{sit.get('conexao_clientes', '?')} clientes</p>")
    linhas.append("<h3>Últimas rodadas</h3><ul>")
    for e in (sit.get("execucoes") or [])[:8]:
        cont = {k: v for k, v in (e.get("contagens") or {}).items() if k != "formatos"}
        texto = ", ".join(f"{k} {v}" for k, v in cont.items()) if e.get("ok") else _h.escape((e.get("erro") or "")[:140])
        linhas.append(f"<li>{'✅' if e.get('ok') else '❌'} {hora(e.get('fim', ''))} {e.get('tipo')}: {texto}</li>")
    linhas.append("</ul><p style='color:#888'>Atualiza sozinha a cada 5 segundos.</p>")
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<meta http-equiv=refresh content=5><title>Leitor do Conexão</title>"
            "<body style='font-family:sans-serif;font-size:17px;margin:16px'>" + "".join(linhas) + "</body>")


def _situacao() -> dict:
    if not _ROTINA:
        return {}
    try:
        return {"rodando_agora": _ROTINA.estado.get("rodando"), "login": _ROTINA.estado.get("login", "ok"),
                **_ROTINA.banco.situacao()}
    except Exception as e:
        return {"erro_banco": type(e).__name__}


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
            linhas = [f"estado: {_ULTIMO.get('estado')}  erro: {_ULTIMO.get('erro') or '-'}"]
            if _ROTINA:
                linhas += ["", "SINCRONIZACAO (so contagens)", json.dumps(_situacao(), ensure_ascii=False, indent=1, default=str)]
            linhas += ["", "EVENTOS"]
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
        elif self.path.split("?")[0] == "/cliente":
            # consulta pontual pelo telefone (so para o agente, com LEITOR_TOKEN). Responde so se achou;
            # os dados ficam na tabela conexao_clientes, que o agente le.
            from urllib.parse import parse_qs, urlsplit
            token = os.environ.get("LEITOR_TOKEN", "")
            enviado = self.headers.get("authorization", "")
            if not token or not _ROTINA:
                self._enviar(503, b'{"erro": "consulta desligada"}', "application/json")
            elif not hmac.compare_digest(enviado, f"Bearer {token}"):
                self._enviar(401, b'{"erro": "token"}', "application/json")
            else:
                tel = (parse_qs(urlsplit(self.path).query).get("telefone") or [""])[0]
                r = _ROTINA.pedir_cliente(tel)
                self._enviar(200, json.dumps(r).encode(), "application/json")
        elif self.path.split("?")[0] == "/fichas":
            # para o agente (LEITOR_TOKEN): le a ficha de ate 3 profissionais antes de sugerir/confirmar
            from urllib.parse import parse_qs, urlsplit
            token = os.environ.get("LEITOR_TOKEN", "")
            if not token or not _ROTINA:
                self._enviar(503, b'{"erro": "consulta desligada"}', "application/json")
            elif not hmac.compare_digest(self.headers.get("authorization", ""), f"Bearer {token}"):
                self._enviar(401, b'{"erro": "token"}', "application/json")
            else:
                bruto = (parse_qs(urlsplit(self.path).query).get("ids") or [""])[0]
                ids = [int(x) for x in bruto.split(",") if x.strip().isdigit()][:3]
                r = _ROTINA.pedir_fichas(ids, limite=10)
                self._enviar(200, json.dumps(r).encode(), "application/json")
        elif self.path.split("?")[0] in ("/marcar-eoc", "/eoc-recentes"):
            # para o agente (LEITOR_TOKEN): marca o E.O.C da O.S. de amanha (cliente confirmou) em 2o plano;
            # /eoc-recentes mostra os ultimos resultados (sem nomes). PAINEL_SENHA tambem ve os recentes.
            from urllib.parse import parse_qs, urlsplit
            import eoc
            token = os.environ.get("LEITOR_TOKEN", "")
            com_token = bool(token) and hmac.compare_digest(self.headers.get("authorization", ""), f"Bearer {token}")
            if self.path.split("?")[0] == "/eoc-recentes" and (com_token or ok):
                self._enviar(200, json.dumps(eoc.RECENTES, ensure_ascii=False, indent=1).encode(), "application/json")
            elif not token:
                self._enviar(503, b'{"erro": "LEITOR_TOKEN faltando"}', "application/json")
            elif not com_token:
                self._enviar(401, b'{"erro": "token"}', "application/json")
            else:
                q = parse_qs(urlsplit(self.path).query)
                r = eoc.pedir((q.get("os") or [""])[0], (q.get("data") or [""])[0], (q.get("cliente") or [""])[0])
                self._enviar(200, json.dumps(r, ensure_ascii=False).encode(), "application/json")
        elif self.path.split("?")[0] == "/conferir-token":
            # para o /status do agente: so diz se o LEITOR_TOKEN bate (nao toca no Conexao)
            token = os.environ.get("LEITOR_TOKEN", "")
            if not token:
                self._enviar(503, b'{"ok": false, "erro": "LEITOR_TOKEN faltando no leitor"}', "application/json")
            elif hmac.compare_digest(self.headers.get("authorization", ""), f"Bearer {token}"):
                self._enviar(200, b'{"ok": true}', "application/json")
            else:
                self._enviar(401, b'{"ok": false, "erro": "token diferente"}', "application/json")
        elif self.path.split("?")[0] == "/dia":
            # para o agente (LEITOR_TOKEN): le um dia sob demanda e grava em conexao_agenda; so devolve contagens
            from urllib.parse import parse_qs, urlsplit
            token = os.environ.get("LEITOR_TOKEN", "")
            if not token or not _ROTINA:
                self._enviar(503, b'{"erro": "consulta desligada"}', "application/json")
            elif not hmac.compare_digest(self.headers.get("authorization", ""), f"Bearer {token}"):
                self._enviar(401, b'{"erro": "token"}', "application/json")
            else:
                dia = (parse_qs(urlsplit(self.path).query).get("data") or [""])[0][:10]
                r = _ROTINA.pedir_dia(dia, limite=25)
                saida = {"ok": not r.get("erro"), "atendimentos": r.get("atendimentos"), "erro": (r.get("erro") or "")[:100]}
                self._enviar(200, json.dumps(saida).encode(), "application/json")
        elif self.path.split("?")[0] in ("/saude", "/"):
            # sem senha: so o estado, o erro e contagens (nenhum formato, nenhum dado)
            resumo = {"estado": _ULTIMO.get("estado"), "erro": _ULTIMO.get("erro"), "segundos": _ULTIMO.get("segundos"),
                      "eventos": len(_ULTIMO.get("eventos") or []), "respostas": len(_ULTIMO.get("respostas") or []),
                      "bloqueadas": len(_ULTIMO.get("bloqueadas") or []), "painel_senha_configurada": bool(senha)}
            if _ROTINA:
                sit = _situacao()
                resumo = {"modo": "sincronizar", "rodando_agora": sit.get("rodando_agora"), "login": sit.get("login"),
                          "agenda": sit.get("conexao_agenda"), "profissionais": sit.get("conexao_profissionais"),
                          "clientes": sit.get("conexao_clientes"), "ultimas": (sit.get("execucoes") or [])[:4],
                          "erro_banco": sit.get("erro_banco")}
            self._enviar(200, json.dumps(resumo, ensure_ascii=False).encode(), "text/plain; charset=utf-8")
        elif self.path.split("?")[0] == "/ip":
            # endereco de saida deste servidor (para a franqueadora liberar no Conexao, se for o caso)
            import urllib.request as _u
            try:
                ip = _u.urlopen("https://api.ipify.org", timeout=10).read().decode()[:60]
            except Exception as e:
                ip = f"nao consegui descobrir ({type(e).__name__})"
            self._enviar(200, f"IP de saida do leitor: {ip}".encode(), "text/plain; charset=utf-8")
        elif self.path.split("?")[0] == "/evolucao":
            self._enviar(200, _pagina_evolucao().encode(), "text/html; charset=utf-8")
        elif self.path.split("?")[0] == "/tentar-ficha" and ok and _ROTINA:
            # teste: le a ficha de UMA profissional e mostra os campos (sem dados sensiveis) e o que o leitor entendeu
            from urllib.parse import parse_qs, urlsplit
            bruto = (parse_qs(urlsplit(self.path).query).get("id") or [""])[0]
            if not bruto.isdigit():
                self._enviar(400, "use /tentar-ficha?id=NUMERO (o numero do endereco da ficha)".encode(), "text/plain; charset=utf-8")
            else:
                r = _ROTINA.pedir_fichas([int(bruto)], limite=60, mostrar=True)
                r.pop("mostrar", None)
                self._enviar(200, json.dumps(r, ensure_ascii=False, indent=1, default=str).encode(), "text/plain; charset=utf-8")
        elif self.path.split("?")[0] == "/tentar-dia" and ok and _ROTINA:
            # teste leve: atendimentos de UM dia (padrao amanha), com primeiros nomes (pagina com senha)
            from datetime import datetime as _dt, timedelta as _td
            from urllib.parse import parse_qs, urlsplit
            from zoneinfo import ZoneInfo
            dia = (parse_qs(urlsplit(self.path).query).get("data") or [""])[0] or \
                (_dt.now(ZoneInfo("America/Sao_Paulo")).date() + _td(days=1)).isoformat()
            r = _ROTINA.pedir_dia(dia)
            if r.get("erro"):
                texto = f"Dia {dia}: nao consegui ler.\n{r['erro']}"
            else:
                texto = f"Dia {dia}: {r['atendimentos']} atendimentos, {r['profissionais']} profissionais\n\n" + "\n".join(
                    f"- {a['turno']} {a['hora'] or ''} ({a.get('duracao') or '?'}h) | {a['servico'] or '?'} | cliente {a['cliente']} | "
                    f"{', '.join(a['profissionais']) or 'sem profissional'}" for a in r.get("lista") or [])
            self._enviar(200, texto.encode(), "text/plain; charset=utf-8")
        elif self.path.split("?")[0] == "/tentar-reativacao" and ok and _ROTINA:
            # teste leve da reativacao: le UM dia passado (padrao: 45 dias atras) e mostra so contagens
            from datetime import datetime as _dt, timedelta as _td
            from urllib.parse import parse_qs, urlsplit
            from zoneinfo import ZoneInfo
            dias = int(os.environ.get("REATIVACAO_DIAS", "45") or 45)
            dia = (parse_qs(urlsplit(self.path).query).get("data") or [""])[0][:10] or \
                (_dt.now(ZoneInfo("America/Sao_Paulo")).date() - _td(days=dias)).isoformat()
            r = _ROTINA.pedir_reativacao(dia)
            texto = (f"Reativacao, dia {dia}: nao consegui ler.\n{r['erro']}" if r.get("erro") else
                     f"Reativacao, dia {dia}: {r.get('clientes')} clientes atendidos, {r.get('candidatos')} sem nada depois "
                     f"(candidatos), {r.get('filtro_ignorado')} sem conferir (o Conexao nao filtrou pelo cliente).\n"
                     "A lista fica no painel /reativacao do agente.")
            self._enviar(200, texto.encode(), "text/plain; charset=utf-8")
        elif self.path.split("?")[0] == "/tentar-pos-servico" and ok and _ROTINA:
            # teste: le os atendimentos de UM dia (padrao: hoje) para a lista do convite de avaliacao
            from urllib.parse import parse_qs, urlsplit
            dia = (parse_qs(urlsplit(self.path).query).get("data") or [""])[0][:10]
            r = _ROTINA.pedir_pos_servico(dia)
            texto = (f"Pos-servico: nao consegui ler.\n{r['erro']}" if r.get("erro") else
                     f"Pos-servico, dia {r.get('data')}: {r.get('clientes')} clientes atendidos com telefone. "
                     "A lista fica no painel /pos-servico do agente.")
            self._enviar(200, texto.encode(), "text/plain; charset=utf-8")
        elif self.path.split("?")[0] == "/testar-eoc" and ok:
            # teste pedido por De (14/12): marca o check EOC de UM cliente em Previstos (?cliente=Nome&so_conferir=1)
            from urllib.parse import parse_qs, urlsplit
            from conexao import testar_eoc
            q = parse_qs(urlsplit(self.path).query)
            cliente = (q.get("cliente") or [""])[0].strip()
            if len(cliente) < 4:
                self._enviar(400, "Informe ?cliente=Nome do cliente".encode(), "text/plain; charset=utf-8")
            else:
                r = testar_eoc(cliente, clicar=not (q.get("so_conferir") or [""])[0],
                               os_codigo=(q.get("os") or [""])[0].strip(), data=(q.get("data") or [""])[0].strip())
                self._enviar(200, json.dumps(r, ensure_ascii=False, indent=1, default=str).encode(), "text/plain; charset=utf-8")
        elif self.path.split("?")[0] == "/tentar-login" and ok and _ROTINA:
            self._enviar(200, _ROTINA.liberar_login().encode(), "text/plain; charset=utf-8")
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
    global _ROTINA
    _servir_pagina()
    modo = os.environ.get("CONEXAO_MODO", "sincronizar")
    if modo == "sincronizar":
        import rotina
        import sincronizar

        url = os.environ.get("DATABASE_URL", "")
        if not url:
            _ULTIMO["estado"] = "sem DATABASE_URL"
            log.error("modo sincronizar precisa de DATABASE_URL")
        else:
            _ULTIMO["estado"] = "sincronizando"
            _ROTINA = rotina.Rotina(sincronizar.Banco(url), abrir_sessao)
            _ROTINA.laco()  # nao volta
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
