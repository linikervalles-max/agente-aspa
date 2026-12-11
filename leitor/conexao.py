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

    # ------------------------------------------------------------------ trava
    def _rota(self, route: Any) -> None:
        req = route.request
        if API.search(req.url) and req.headers.get("authorization"):
            self._auth = req.headers["authorization"]  # so em memoria, nunca gravado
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
