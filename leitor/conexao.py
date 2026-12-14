"""Navegador automatico do Conexao, SO LEITURA.

Travas (todas ao mesmo tempo):
1. Toda requisicao que nao seja GET/HEAD/OPTIONS e cancelada antes de sair do navegador,
   exceto o POST do login enquanto o login acontece (forma.pode_passar).
2. Service workers bloqueados (nao escapam da trava 1).
3. So visita as telas listadas aqui; nunca clica em Salvar, Ganhei, Perdi, Excluir etc.
4. Login e senha vem de CONEXAO_USUARIO e CONEXAO_SENHA (variaveis do Railway). Nunca
   aparecem em log, banco ou resposta.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from forma import caminho_mascarado, forma, pode_passar

log = logging.getLogger("leitor.conexao")

SITE = os.environ.get("CONEXAO_SITE", "https://unidades.conexaomaria.com.br").rstrip("/")
API = re.compile(os.environ.get("CONEXAO_API_PADRAO", r"conexaomaria\.com\.br"), re.I)
PROIBIDO = re.compile(r"salvar|excluir|apagar|remover|ganhei|perdi|enviar|confirmar|cancelar atendimento|finalizar", re.I)


class LoginFalhou(RuntimeError):
    pass


@dataclass
class Registro:
    """O que a descoberta guarda: so formato, sem valores."""
    respostas: list[dict[str, Any]] = field(default_factory=list)
    bloqueadas: list[dict[str, Any]] = field(default_factory=list)
    eventos: list[str] = field(default_factory=list)
    endpoints: list[str] = field(default_factory=list)
    tela: str = ""


class Conexao:
    def __init__(self, pw: Any, executavel: str | None = None, canal: str | None = None):
        self.pw = pw
        self.executavel = executavel or os.environ.get("CONEXAO_CHROME") or None
        self.canal = canal
        self.em_login = False
        self._auth = ""
        self._api_base = ""
        self._ids: dict[str, Any] = {}
        self.login_rede: list[str] = []
        self.reg = Registro()
        self.browser = self.contexto = self.pagina = None
        # excecao UNICA a trava (De, 14/12): durante o clique no check EOC deixa sair 1 gravacao em order_service(s)
        self.liberar_eoc = False
        self.escritas: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ trava
    def _rota(self, route: Any) -> None:
        req = route.request
        if API.search(req.url) and req.headers.get("authorization"):
            self._auth = req.headers["authorization"]  # so em memoria, nunca gravado
        if (self.liberar_eoc and not self.escritas and API.search(req.url) and req.method.upper() in ("POST", "PUT", "PATCH")
                and "order_service" in req.url):
            corpo = None
            try:
                corpo = req.post_data_json
            except Exception:
                corpo = (req.post_data or "")[:0]
            self.escritas.append({"metodo": req.method, "caminho": caminho_mascarado(req.url), "corpo": forma(corpo),
                                  "corpo_bruto_chaves": _chaves_e_bool(corpo)})
            route.continue_()
            return
        if pode_passar(req.method, req.url, self.em_login):
            route.continue_()
            return
        self.reg.bloqueadas.append({"tela": self.reg.tela, "metodo": req.method, "caminho": caminho_mascarado(req.url)})
        log.warning("BLOQUEADA %s %s", req.method, caminho_mascarado(req.url))
        route.abort("blockedbyclient")

    def _login_rede(self, tipo: str, req: Any, detalhe: Any = "") -> None:
        """Durante o login: anota pedidos que nao sejam GET para a API, e falhas de rede (sem valores)."""
        if self.em_login and API.search(req.url) and req.method != "GET":
            self.login_rede.append(f"{tipo} {req.method} {caminho_mascarado(req.url)[:50]} {detalhe}".strip())

    def _resposta(self, resp: Any) -> None:
        try:
            self._login_rede("resposta", resp.request, resp.status)
            if not API.search(resp.url) or "json" not in (resp.headers.get("content-type") or ""):
                return
            if "/business_unit/" in resp.url and not self._api_base:
                from urllib.parse import urlsplit as _u
                partes = _u(resp.url)
                self._api_base = f"{partes.scheme}://{partes.netloc}"
            if self.em_login:  # resposta do login pode trazer token: nao guarda nem o formato
                self.reg.respostas.append({"tela": "login", "metodo": resp.request.method,
                                           "caminho": caminho_mascarado(resp.url), "status": resp.status, "forma": "omitida"})
                return
            if "order_services?" in resp.url:
                from urllib.parse import parse_qs as _pq, urlsplit as _us
                q = _pq(_us(resp.url).query)
                self.reg.eventos.append(f"aba {self.reg.tela}: filter[status]={q.get('filter[status]')} "
                                        f"sort={q.get('sort')} page[size]={q.get('page[size]')}")
            corpo = resp.json()
            if "order_services" in resp.url and isinstance(corpo, dict):
                for os_ in (corpo.get("order_services") or [])[:1]:  # so ids, em memoria, para as amostras
                    self._ids.setdefault("cliente", (os_.get("client") or {}).get("id"))
                    self._ids.setdefault("endereco", os_.get("address_id"))
                    for p in os_.get("providers") or []:
                        self._ids.setdefault("profissional", p.get("provider_id"))
            self.reg.respostas.append({"tela": self.reg.tela, "metodo": resp.request.method,
                                       "caminho": caminho_mascarado(resp.url), "status": resp.status, "forma": forma(corpo)})
        except Exception as e:  # corpo nao-JSON, resposta ja descartada etc.
            log.debug("resposta ignorada: %s", e)

    # ------------------------------------------------------------------ ciclo
    def abrir(self) -> None:
        opcoes: dict[str, Any] = {"headless": True}
        if self.executavel:
            opcoes["executable_path"] = self.executavel
        if self.canal:
            opcoes["channel"] = self.canal
        self.browser = self.pw.chromium.launch(**opcoes)
        self.contexto = self.browser.new_context(service_workers="block", locale="pt-BR",
                                                 timezone_id="America/Sao_Paulo", viewport={"width": 1366, "height": 900})
        self.contexto.route("**/*", self._rota)
        self.pagina = self.contexto.new_page()
        self.pagina.on("response", self._resposta)
        self.pagina.on("request", lambda r: self._login_rede("enviado", r))
        self.pagina.on("requestfailed", lambda r: self._login_rede("FALHOU", r, (r.failure or "")[:60]))
        self.pagina.on("dialog", lambda d: d.dismiss())  # nunca confirma nada

    def fechar(self) -> None:
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass

    def entrar(self) -> None:
        usuario = os.environ.get("CONEXAO_USUARIO", "").strip()
        senha = os.environ.get("CONEXAO_SENHA", "").strip("\r\n")
        if not usuario or not senha:
            raise LoginFalhou("faltam CONEXAO_USUARIO/CONEXAO_SENHA")
        p = self.pagina
        self.reg.tela = "login"
        p.goto(SITE + "/", wait_until="domcontentloaded", timeout=45000)
        campo_senha = p.locator("input[type=password]").first
        campo_senha.wait_for(state="visible", timeout=30000)
        if p.locator("iframe[src*=captcha], iframe[src*=recaptcha], .g-recaptcha, .h-captcha").count():
            raise LoginFalhou("captcha na tela de login")
        # campo de usuario: o input VISIVEL (nao senha) do mesmo formulario da senha. A tela tem
        # tambem o campo escondido de "esqueci a senha", que nao pode ser o escolhido.
        visiveis = "input:visible:not([type=password]):not([type=hidden]):not([type=checkbox]):not([type=radio])"
        form = p.locator("form", has=p.locator("input[type=password]")).first
        campo_usuario = form.locator(visiveis).first if form.count() and form.locator(visiveis).count() \
            else p.locator(visiveis).first
        try:  # so atributos do campo (nunca o valor), para saber se acertamos o campo de usuario
            attrs = campo_usuario.evaluate("e => ({type: e.type, name: e.name, id: e.id, placeholder: e.placeholder})")
            self.reg.eventos.append(f"campo de usuario: {attrs}; campos visiveis: "
                                    f"{p.locator('input:visible').count()}")
        except Exception:
            pass
        self.em_login = True
        try:
            campo_usuario.fill(usuario)
            campo_senha.fill(senha)
            campo_senha.press("Enter")
            try:  # se o Enter nao enviou nada, clica no botao ENTRAR (e so o botao do login)
                p.wait_for_timeout(3000)
                if not self.login_rede and p.locator("input[type=password]").count():
                    botao = p.get_by_role("button", name=re.compile(r"^\s*entrar\s*$", re.I)).first
                    if botao.count():
                        botao.click(timeout=5000)
                        self.reg.eventos.append("login: cliquei em ENTRAR")
            except Exception:
                pass
            # espera o campo de senha sumir (entrou) ou dar erro
            try:
                campo_senha.wait_for(state="detached", timeout=30000)
            except Exception:
                if p.locator("input[type=password]").count():
                    aviso = ""
                    try:  # mensagem de erro que a tela mostrou (ex.: "usuario ou senha invalidos")
                        aviso = p.locator(".toast, .alert, .error, .mat-error, mat-error, .swal2-html-container, "
                                          "[role=alert], .invalid-feedback, .snackbar, simple-snack-bar").first.inner_text(timeout=2000)
                    except Exception:
                        pass
                    status = [f"{r.get('metodo')} {r.get('caminho')} {r.get('status')}" for r in self.reg.respostas
                              if r.get("tela") == "login" and r.get("metodo") != "GET"][-2:]
                    captcha = p.locator("iframe[src*=captcha], iframe[src*=recaptcha], .g-recaptcha, .h-captcha").count()
                    raise LoginFalhou("o login nao passou (usuario/senha ou codigo)"
                                      + (f"; a tela disse: {aviso[:150]}" if aviso else "")
                                      + (f"; resposta: {', '.join(status)}" if status else "; sem resposta do login")
                                      + ("; apareceu captcha" if captcha else "")
                                      + self._pistas_login())
            p.wait_for_load_state("networkidle", timeout=30000)
        finally:
            self.em_login = False
        self.reg.eventos.append("login ok")

    def _pistas_login(self) -> str:
        """O que ajuda a entender a falha, sem dados: requisicoes barradas pela trava e o texto da tela."""
        pistas = ""
        try:  # so o formato do que foi digitado (nunca o valor): tamanho e se tem @
            v = self.pagina.locator("input:visible:not([type=password])").first.input_value(timeout=1000)
            pistas += f"; campo usuario: {len(v)} caracteres, {'com' if '@' in v else 'sem'} @"
            pistas += f", variavel: {len(os.environ.get('CONEXAO_USUARIO', '').strip())} caracteres"
            bruta = os.environ.get("CONEXAO_SENHA", "")
            avisos = [t for t, c in (("espaco nas pontas", bruta != bruta.strip()),
                                     ("referencia ${{ nao resolvida", "${{" in bruta or "${{" in os.environ.get("CONEXAO_USUARIO", "")),
                                     ("aspas nas pontas", bruta.strip()[:1] in "\"'" and bruta.strip()[-1:] in "\"'"),
                                     ("caractere fora do teclado comum", any(ord(ch) > 126 for ch in bruta))) if c]
            pistas += "; senha: " + (", ".join(avisos) if avisos else "sem espaco, aspas ou caractere estranho")
        except Exception:
            pass
        pistas += "; rede: " + (" | ".join(self.login_rede[-4:]) or "nenhum pedido de login saiu")
        barradas = [f"{b['metodo']} {b['caminho'][:60]}" for b in self.reg.bloqueadas if b.get("tela") == "login"][-3:]
        if barradas:
            pistas += "; barradas: " + ", ".join(barradas)
        try:
            texto = " ".join(self.pagina.locator("body").inner_text(timeout=2000).split())
            pistas += f"; tela: {texto[:160]}"
        except Exception:
            pass
        return pistas

    # ------------------------------------------------------------------ navegacao segura
    def ir(self, rota: str, tela: str) -> None:
        self.reg.tela = tela
        self.pagina.goto(f"{SITE}/#/{rota.lstrip('/')}", wait_until="domcontentloaded", timeout=45000)
        self._calma()

    def clicar_texto(self, texto: str, tela: str) -> bool:
        """Clica em aba/botao pelo texto exato. Recusa qualquer texto de acao."""
        if PROIBIDO.search(texto):
            raise ValueError(f"texto de acao proibido: {texto}")
        self.reg.tela = tela
        alvo = self.pagina.get_by_text(re.compile(r"^\s*" + re.escape(texto) + r"\s*$", re.I)).first
        if not alvo.count():
            self.reg.eventos.append(f"nao achei '{texto}' em {tela}")
            return False
        alvo.click(timeout=15000)
        self._calma()
        return True

    def abrir_primeira_linha(self, tela: str) -> bool:
        """Abre o primeiro item de uma lista (para ver a ficha). Clica no nome, nunca em botao."""
        self.reg.tela = tela
        p = self.pagina
        try:
            p.locator("tbody tr td, [role=row] [role=cell], mat-row").first.wait_for(state="visible", timeout=20000)
        except Exception:
            pass
        linhas = p.locator("table tbody tr")
        if not linhas.count():
            linhas = p.locator("[role=row]:not(:has([role=columnheader]))")
        if not linhas.count():
            self.reg.eventos.append(f"lista vazia em {tela}")
            return False
        linha = linhas.first
        alvo = linha.locator("a").first if linha.locator("a").count() else linha.locator("td, [role=cell]").nth(1)
        alvo.click(timeout=15000)
        self._calma()
        return True

    def fechar_modal(self) -> None:
        self.pagina.keyboard.press("Escape")
        time.sleep(1)

    def _calma(self) -> None:
        try:
            self.pagina.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            pass
        time.sleep(1.5)


_ENDPOINT = re.compile(r"""["'`]/?((?:api|auth_api)/business_unit/[A-Za-z0-9_\-/${}.:]+)""")


def endpoints_do_site(c: "Conexao") -> list[str]:
    """Le o codigo JavaScript do site (arquivos publicos, GET) e lista os caminhos da API que ele usa."""
    srcs = c.pagina.evaluate("() => [...document.scripts].map(s => s.src).filter(Boolean)")
    achados: set[str] = set()
    for src in srcs:
        try:
            texto = c.contexto.request.get(src, timeout=30000).text()
        except Exception:
            continue
        achados.update(m.group(1).rstrip("/") for m in _ENDPOINT.finditer(texto))
    return sorted(achados)


def api_get(c: "Conexao", caminho: str, params: dict | None = None) -> Any:
    """GET direto na API com a sessao do navegador. So GET, por construcao."""
    base = (c._api_base or os.environ.get("CONEXAO_API", "https://api.conexaomaria.com.br")).rstrip("/")
    headers = {"authorization": c._auth, "accept": "application/json"} if c._auth else {"accept": "application/json"}
    r = c.contexto.request.get(f"{base}/{caminho.lstrip('/')}", params=params or {}, headers=headers, timeout=30000)
    return r.status, (r.json() if "json" in (r.headers.get("content-type") or "") else None)


def descobrir(conexao: Conexao) -> Registro:
    """Passa pelas telas que o leitor vai usar e anota o formato das respostas da API."""
    c = conexao
    c.entrar()
    passos = [
        ("ir", "atendimentos", "atendimentos"),
        ("clicar", "PROGRAMADOS", "atendimentos/programados"),
        ("clicar", "PREVISTOS", "atendimentos/previstos"),
        ("clicar", "PENDENTES", "atendimentos/pendentes"),
        ("ir", "prestadores", "profissionais"),
        ("linha", "", "profissional/ficha"),
        ("clicar", "DISPONIBILIDADE", "profissional/disponibilidade"),
        ("esc", "", ""),
        ("ir", "clientes", "clientes"),
        ("linha", "", "cliente/ficha"),
        ("clicar", "LOCAIS DE ATENDIMENTO", "cliente/locais"),
    ]
    for tipo, alvo, tela in passos:
        try:
            if tipo == "ir":
                c.ir(alvo, tela)
            elif tipo == "clicar":
                c.clicar_texto(alvo, tela)
            elif tipo == "linha":
                c.abrir_primeira_linha(tela)
            elif tipo == "esc":
                c.fechar_modal()
            c.reg.eventos.append(f"ok: {tela or tipo} (url {caminho_mascarado(c.pagina.url.replace('#/', ''))})")
        except Exception as e:
            c.reg.eventos.append(f"falhou: {tela or tipo}: {type(e).__name__}")
            log.warning("passo %s falhou: %s", tela, e)
    try:
        eps = endpoints_do_site(c)
        c.reg.endpoints = eps
        c.reg.eventos.append(f"endpoints no codigo do site: {len(eps)}")
    except Exception as e:
        c.reg.eventos.append(f"falhou: endpoints: {type(e).__name__}")
        eps = []
    # amostras pequenas (5 itens) direto da API, so formato
    from datetime import date, timedelta
    hoje = date.today()
    amostras = [("api/business_unit/order_services", {"filter[start_date]": hoje.isoformat(),
                 "filter[end_date]": (hoje + timedelta(days=14)).isoformat(), "page[size]": "5", "page[number]": "1"})]
    for ep in eps:
        if "{" in ep or "$" in ep or ":" in ep:
            continue
        if re.search(r"/(providers|clients|provider_absence|weekly_schedule|schedules|zones)$", ep):
            amostras.append((ep, {"page[size]": "5", "page[number]": "1"}))
    ids = {k: v for k, v in c._ids.items() if v}
    if ids.get("profissional"):
        pid = ids["profissional"]
        amostras += [(f"api/business_unit/providers/{pid}", {}), (f"api/business_unit/providers/availabilities/{pid}", {})]
    if ids.get("cliente"):
        cid = ids["cliente"]
        amostras += [(f"api/business_unit/clients/{cid}", {}), (f"api/business_unit/clients/{cid}/addresses", {}),
                     ("api/business_unit/clients", {"filter[phone]": "0", "page[size]": "1"})]
    for caminho, params in amostras[:16]:
        c.reg.tela = "api-direta"
        try:
            status, corpo = api_get(c, caminho, params)
            c.reg.respostas.append({"tela": "api-direta", "metodo": "GET",
                                    "caminho": caminho_mascarado("https://x/" + caminho) + ("?" + "&".join(sorted(params)) if params else ""),
                                    "status": status, "forma": forma(corpo)})
        except Exception as e:
            c.reg.eventos.append(f"falhou: api {caminho}: {type(e).__name__}")
    return c.reg


def resumo_json(reg: Registro) -> str:
    return json.dumps({"eventos": reg.eventos, "bloqueadas": reg.bloqueadas, "respostas": reg.respostas},
                      ensure_ascii=False, default=str)


def _chaves_e_bool(v: Any, nivel: int = 0) -> Any:
    """Corpo da gravacao sem dados pessoais: chaves, e o valor so quando e booleano/numero/curto sem letras."""
    if nivel > 5:
        return "..."
    if isinstance(v, dict):
        return {k: _chaves_e_bool(x, nivel + 1) for k, x in list(v.items())[:30]}
    if isinstance(v, list):
        return [_chaves_e_bool(x, nivel + 1) for x in v[:3]]
    if isinstance(v, (bool, int, float)) or v is None:
        return v
    if isinstance(v, str) and len(v) <= 12 and not re.search(r"[A-Za-zÀ-ú]{4,}", v):
        return v
    return f"texto({len(v)})" if isinstance(v, str) else type(v).__name__


_CHECK = "input[type=checkbox], mat-checkbox, [role=checkbox], .mat-checkbox, .mat-mdc-checkbox, .checkbox"


def _marcado(el: Any) -> Any:
    try:
        return el.evaluate("""e => { const i = e.matches('input') ? e : e.querySelector('input[type=checkbox]');
            if (i) return i.checked; const a = e.getAttribute('aria-checked'); if (a) return a === 'true';
            const t = (e.innerText || '').trim(); if (t === 'check_box') return true; if (t === 'check_box_outline_blank') return false;
            return /checked/.test(e.className || '') }""")
    except Exception:
        return None


def _clicar_check(check: Any, p: Any) -> str:
    """O check do Conexao e um input escondido (uex-input-checkbox) com um label visivel ao lado.
    Tenta, nesta ordem: o label/caixa visivel, o proprio input forcado, e um clique por JS.
    Para assim que o check aparece marcado (nunca clica duas vezes depois de marcar)."""
    tentativas = []
    caixa = check.locator("xpath=ancestor-or-self::uex-input-checkbox[1]")
    rotulo = caixa.locator("label, .media-left") if caixa.count() else check.locator("xpath=following-sibling::label")
    if rotulo.count():
        try:
            rotulo.first.click(timeout=5000)
            tentativas.append("label")
            p.wait_for_timeout(800)
            if _marcado(check) is True:
                return "label"
        except Exception as e:
            tentativas.append(f"label falhou ({type(e).__name__})")
    try:
        check.click(timeout=5000, force=True)
        tentativas.append("forcado")
        p.wait_for_timeout(800)
        if _marcado(check) is True:
            return "forcado"
    except Exception as e:
        tentativas.append(f"forcado falhou ({type(e).__name__})")
    try:
        check.evaluate("e => e.click()")
        tentativas.append("js")
        p.wait_for_timeout(800)
        if _marcado(check) is True:
            return "js"
    except Exception as e:
        tentativas.append(f"js falhou ({type(e).__name__})")
    return "; ".join(tentativas)


def _confirmar_orientacoes(p: Any) -> str:
    """Depois do clique no E.O.C o Conexao abre o modal "Atencao - Tem certeza que foi realizado o envio de
    orientacoes ao cliente?" (SIM / NAO). So clica SIM se ESSE texto estiver na tela."""
    try:
        aviso = p.get_by_text(re.compile(r"envio de orienta", re.I)).first
        aviso.wait_for(state="visible", timeout=6000)
    except Exception:
        return "modal de orientacoes nao apareceu"
    try:
        sim = p.get_by_role("button", name=re.compile(r"^\s*sim\s*$", re.I))
        if not sim.count():
            sim = p.locator("button, a.btn").filter(has_text=re.compile(r"^\s*sim\s*$", re.I))
        sim.first.click(timeout=5000)
        return "SIM clicado no modal de orientacoes"
    except Exception as e:
        return f"modal apareceu, mas nao consegui clicar SIM ({type(e).__name__})"


def testar_eoc(cliente: str, clicar: bool = True, os_codigo: str = "", data: str = "") -> dict[str, Any]:
    """Teste pedido por De (14/12): em PREVISTOS acha a linha do cliente e marca o check EOC.
    Deixa sair so a 1a gravacao em order_service e anota metodo, caminho e formato do corpo."""
    from playwright.sync_api import sync_playwright

    out: dict[str, Any] = {"cliente_procurado": cliente, "os": os_codigo, "data": data, "passos": []}
    pw = sync_playwright().start()
    c = Conexao(pw)
    try:
        c.abrir()
        c.entrar()
        out["passos"].append("login ok")
        c.ir("atendimentos", "atendimentos")
        c.clicar_texto("PREVISTOS", "previstos")
        p = c.pagina
        try:
            p.locator("table tbody tr, [role=row]").first.wait_for(state="visible", timeout=20000)
        except Exception:
            pass
        modo: dict[str, bool] = {}

        def achar():
            # cada palavra do nome em qualquer ordem, sem diferenciar maiusculas
            ls = p.locator("table tbody tr")
            if not ls.count():
                ls = p.locator("[role=row], mat-row")
            for palavra in ([] if modo.get("sem_nome") else cliente.split()):
                ls = ls.filter(has_text=re.compile(re.escape(palavra), re.I))
            if os_codigo:  # numero da O.S (coluna O.S) separa atendimentos do mesmo cliente
                ls = ls.filter(has_text=re.compile(r"(^|\D)" + re.escape(os_codigo) + r"(\D|$)"))
            if data:  # dd/mm/aaaa
                ls = ls.filter(has_text=data)
            return ls

        try:  # campo "Busca" do topo de Atendimentos: filtra pelo nome do cliente
            busca = p.get_by_label(re.compile(r"^\s*Busca\s*$", re.I)).first
            if not busca.count():
                busca = p.locator("input[placeholder*='Busca' i], input[name*='search' i], input[formcontrolname*='search' i]").first
            if busca.count():
                busca.fill(cliente)
                busca.press("Enter")
                c._calma()
                out["busca"] = "nome digitado no campo Busca"
        except Exception as e:  # noqa: BLE001
            out["busca"] = f"nao consegui usar a Busca: {type(e).__name__}"
        try:  # mostra 150 por pagina (select do rodape), antes de paginar
            sel = p.locator("select.form-control").filter(has=p.locator("option", has_text=re.compile(r"^\s*150\s*$"))).last
            if sel.count():
                sel.select_option("150")
                c._calma()
                out["por_pagina"] = 150
        except Exception as e:  # noqa: BLE001
            out["por_pagina"] = f"nao consegui trocar: {type(e).__name__}"
        linhas = achar()
        paginas = 1
        while not linhas.count() and paginas < 10:  # Previstos vem em paginas de 50: passa para a proxima
            antes = p.locator("table tbody tr").count()
            try:  # lista que carrega mais ao rolar
                p.mouse.wheel(0, 20000)
                p.evaluate("() => { window.scrollTo(0, document.body.scrollHeight); "
                           "document.querySelectorAll('*').forEach(e => { if (e.scrollHeight > e.clientHeight + 50) e.scrollTop = e.scrollHeight; }); }")
                p.wait_for_timeout(2500)
            except Exception:
                pass
            if p.locator("table tbody tr").count() > antes:
                paginas += 1
                linhas = achar()
                continue
            prox = p.locator("button[aria-label*='próxima' i], button[aria-label*='proxima' i], button[aria-label*='next' i], "
                             ".mat-paginator-navigation-next, .mat-mdc-paginator-navigation-next, li.pagination-next a, "
                             "a[aria-label*='next' i], a[aria-label*='próxima' i], [title*='próxima' i], [title*='next' i]").first
            if not prox.count():
                prox = p.get_by_role("button", name=re.compile(r"pr[óo]xima p[áa]gina", re.I)).first
            if not prox.count():
                prox = p.get_by_text(re.compile(r"^\s*(›|»|>|próxima|proxima|próximo|proximo|carregar mais|ver mais|mostrar mais)\s*$", re.I)).first
            if not prox.count():
                prox = p.get_by_text(re.compile(rf"^\s*{paginas + 1}\s*$")).last  # numero da proxima pagina
            if not prox.count():
                out["paginacao"] = "nao achei o botao de proxima pagina"
                try:  # so rotulos curtos de botoes/links da tela (sem dados de clientes) para ajustar
                    out["controles_na_tela"] = p.evaluate(
                        "() => [...document.querySelectorAll('button, a, [role=button], li, select')].map(e => "
                        "(e.tagName.toLowerCase() + ' ' + (e.getAttribute('aria-label') || e.getAttribute('title') || "
                        "(e.innerText || '').trim()).slice(0, 25) + ' .' + String(e.className || '').split(' ')[0]))"
                        ".filter(t => t.length < 60).slice(-40)")
                except Exception:
                    pass
                break
            try:
                if prox.is_disabled() or "disabled" in (prox.get_attribute("class") or ""):
                    break
                prox.click(timeout=10000)
            except Exception as e:  # noqa: BLE001
                out["paginacao"] = f"falhou ao trocar de pagina: {type(e).__name__}"
                break
            c._calma()
            paginas += 1
            linhas = achar()
        out["paginas_lidas"] = paginas
        if not linhas.count() and os_codigo:
            # nao achou pelo nome (nome diferente no Conexao): procura so pelo numero da O.S.
            try:
                busca = p.get_by_label(re.compile(r"^\s*Busca\s*$", re.I)).first
                if not busca.count():
                    busca = p.locator("input[placeholder*='Busca' i], input[name*='search' i], input[formcontrolname*='search' i]").first
                modo["sem_nome"] = True
                if busca.count():
                    busca.fill(os_codigo)
                    busca.press("Enter")
                    c._calma()
                linhas = achar()
                out["busca"] = "nome nao achado; procurei pelo numero da O.S."
            except Exception as e:  # noqa: BLE001
                out["busca_os"] = f"falhou: {type(e).__name__}"
        out["linhas_com_o_nome"] = linhas.count()
        out["linhas_na_tela"] = p.locator("table tbody tr").count()
        if linhas.count() != 1:
            out["resultado"] = "nao achei exatamente 1 linha com esse nome em Previstos; nada foi marcado"
            return out
        linha = linhas.first
        checks = linha.locator(_CHECK)
        try:  # coluna "EOC" pelo cabecalho da tabela; o check e um link com icone (check_box / check_box_outline_blank)
            cab = p.locator("table thead th").all_inner_texts()
            out["colunas"] = [" ".join(t.split())[:20] for t in cab]
            # cabecalho real: "E.O.C" (ha tambem "E.O.P", que nao e este)
            idx = next((i for i, t in enumerate(cab) if re.sub(r"[\s.]", "", t).upper() == "EOC"), None)
            if idx is not None:
                celula = linha.locator("td").nth(idx)
                alvo = celula.locator("a, button, input[type=checkbox], mat-checkbox, [role=checkbox]")
                if alvo.count():
                    checks = alvo
                    out["coluna_eoc"] = idx
        except Exception:
            pass
        out["checks_na_linha"] = checks.count()
        try:  # estrutura da linha (tags e classes, sem texto) para ajustar se precisar
            out["estrutura_da_linha"] = linha.evaluate(
                "r => [...r.children].map((td, i) => i + ':' + [...td.querySelectorAll('*')].slice(0, 6)"
                ".map(e => e.tagName.toLowerCase() + (e.type ? '[' + e.type + ']' : '') + "
                "(e.className && typeof e.className === 'string' ? '.' + e.className.split(' ').slice(0, 2).join('.') : '')).join(' '))")
        except Exception:
            pass
        if checks.count() < 1:
            out["resultado"] = "nao achei o check na linha; nada foi marcado"
            return out
        check = checks.first
        out["antes_marcado"] = _marcado(check)
        if out["antes_marcado"] is True:
            out["resultado"] = "o check ja estava marcado; nada foi feito"
            return out
        if not clicar:
            out["resultado"] = "achei a linha e o check (modo so conferir); nada foi marcado"
            return out
        antes_barradas = len(c.reg.bloqueadas)
        pedidos: list[str] = []

        def _anota(req: Any) -> None:
            try:
                if req.resource_type in ("xhr", "fetch"):
                    pedidos.append(f"{req.method} {urlsplit(req.url).path[:90]}")
            except Exception:
                pass

        p.on("request", _anota)
        dialogos: list[str] = []

        def _dialogo(d: Any) -> None:  # confirm()/alert() do Conexao: anota e aceita so durante o clique do EOC
            dialogos.append(f"{d.type}: {' '.join((d.message or '').split())[:150]}")
            try:
                d.accept() if c.liberar_eoc else d.dismiss()
            except Exception:
                pass

        p.on("dialog", _dialogo)
        c.liberar_eoc = True
        try:
            out["clique"] = _clicar_check(check, p)
            out["confirmacao"] = _confirmar_orientacoes(p)
            p.wait_for_timeout(5000)
        finally:
            c.liberar_eoc = False
            try:
                p.remove_listener("request", _anota)
            except Exception:
                pass
        out["pedidos_no_clique"] = pedidos[:20]
        out["dialogos"] = dialogos
        out["barradas_no_clique"] = [f"{b['metodo']} {b['caminho'][:90]}" for b in c.reg.bloqueadas[antes_barradas:]][:15]
        try:  # botoes visiveis que pedem confirmacao (salvar/confirmar/ok/sim), sem clicar
            bt = p.locator("button:visible, a.btn:visible").all_inner_texts()
            out["botoes_de_confirmar_na_tela"] = sorted({" ".join(t.split())[:30] for t in bt
                                                         if re.search(r"salvar|confirm|^ok$|^sim$|gravar|aplicar", t.strip(), re.I)})
        except Exception:
            pass
        out["depois_marcado"] = _marcado(check)
        out["gravacao"] = c.escritas
        resp = [r for r in c.reg.respostas if r.get("metodo") in ("POST", "PUT", "PATCH")][-2:]
        out["resposta_da_gravacao"] = [{"caminho": r.get("caminho"), "status": r.get("status"), "forma": r.get("forma")} for r in resp]
        try:
            aviso = p.locator(".toast, .alert, .swal2-popup, [role=alert], [role=dialog], simple-snack-bar, .snackbar").first
            out["aviso_na_tela"] = " ".join(aviso.inner_text(timeout=1500).split())[:200] if aviso.count() else ""
        except Exception:
            pass
        out["resultado"] = ("marcado" if out["depois_marcado"] is True and c.escritas else
                            "cliquei, mas nao confirmei a gravacao (ver campos)")
        return out
    except Exception as e:
        out["resultado"] = f"erro: {type(e).__name__}: {str(e)[:300]}"
        return out
    finally:
        c.fechar()
        pw.stop()
