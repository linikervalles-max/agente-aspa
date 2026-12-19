"""Instagram direto pela API oficial do Meta (pedido da De 18/12), para depender menos do Windsor.

Le, das contas da Maria Brasileira, so o que as rotinas usam:
- posts (legenda, tipo, link, data, curtidas, comentarios) e as metricas de cada post;
- comentarios com as respostas (para a rotina das 21h57 saber o que ja foi respondido);
- metricas da conta por dia (alcance, visualizacoes, seguidores) e o publico (cidade, idade, genero).

Tudo fica no Postgres (tabelas ig_*), entao o historico passa dos 30 dias do Windsor Trial.
Escritas: republicar() copia um post de Contagem para BH (uma vez por post); responder() publica UMA resposta a um comentario de 1o nivel (POST /instagram/responder,
com senha), com trava contra resposta dupla (tabela ig_respostas). Nada mais publica ou apaga.

Variaveis (Railway):
- IG_TOKEN_CONTAGEM, IG_TOKEN_BH: token de 60 dias gerado no app do Meta (Instagram > Configuracao da API).
  O servico renova sozinho e guarda o token renovado no banco (tabela ig_tokens); se a De colar um
  token novo na variavel, o novo passa a valer.
- IG_MIN_COLETA (padrao 60): de quanto em quanto tempo coleta, das 7h as 23h de Brasilia. 0 desliga a coleta automatica.
- IG_API_VERSAO (padrao v26.0).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

log = logging.getLogger("instagram")
BR = ZoneInfo("America/Sao_Paulo")
BASE = "https://graph.instagram.com"          # token do login do Instagram (IGAA...)
BASE_FB = "https://graph.facebook.com"         # token do login unificado / Facebook (EAA...)
# id das contas no Instagram (publicos; sobrescreviveis por IG_ID_CONTAGEM / IG_ID_BH)
IDS_PADRAO = {"contagem": "17841425060628296", "bh": "17841437877527307"}

CONTAS = {"contagem": "IG_TOKEN_CONTAGEM", "bh": "IG_TOKEN_BH"}
NOME_CONTA = {"contagem": "Contagem", "bh": "BH Centro-Sul"}

CAMPOS_POST = "id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count,thumbnail_url,media_url"
CAMPOS_COMENTARIO = "id,text,timestamp,username,like_count,replies{id,text,timestamp,username,like_count}"
# metricas por tipo de post (doc do Meta, v26): impressions saiu para posts novos
METRICAS_POST = {
    "FEED": "reach,views,likes,comments,saved,shares,total_interactions,profile_visits,follows",
    "REELS": "reach,views,likes,comments,saved,shares,total_interactions,ig_reels_avg_watch_time",
    "STORY": "reach,views,replies,shares,total_interactions,profile_visits,follows",
}
# metricas da conta somadas por dia (metric_type=total_value) e seguidores (serie diaria)
METRICAS_CONTA = ["reach", "views", "accounts_engaged", "total_interactions", "profile_links_taps", "follows_and_unfollows"]
PUBLICO = ["city", "age", "gender", "age,gender"]

Http = Callable[[str, dict], Any]   # (url, params) -> json; levanta ErroMeta se o Meta recusar

ESTADO: dict[str, Any] = {"ultima_coleta": None, "rodando": False, "contas": {}}
_trava = threading.Lock()


class ErroMeta(Exception):
    def __init__(self, status: int, corpo: Any, url: str = ""):
        err = (corpo or {}).get("error", {}) if isinstance(corpo, dict) else {}
        self.status, self.codigo = status, err.get("code")
        self.mensagem = str(err.get("message") or corpo)[:300]
        # so o caminho da chamada (sem host, sem parametros, nunca o token), para achar quem falhou
        self.caminho = _caminho(url)
        onde = f" em {self.caminho}" if self.caminho else ""
        super().__init__(f"HTTP {status} code={self.codigo}{onde}: {self.mensagem}")

    @property
    def token_invalido(self) -> bool:
        return self.codigo == 190 or self.status == 401


def _caminho(url: str) -> str:
    if not url:
        return ""
    from urllib.parse import urlsplit
    return urlsplit(url).path[:120]


def versao() -> str:
    return os.environ.get("IG_API_VERSAO", "v26.0")


def _http_padrao(url: str, params: dict) -> Any:
    import httpx
    r = httpx.get(url, params=params, timeout=20)
    try:
        corpo = r.json()
    except ValueError:
        corpo = {"error": {"message": r.text[:200]}}
    if r.status_code != 200 or (isinstance(corpo, dict) and "error" in corpo):
        raise ErroMeta(r.status_code, corpo, url)
    return corpo


def _http_post_padrao(url: str, params: dict) -> Any:
    import httpx
    r = httpx.post(url, data=params, timeout=20)
    try:
        corpo = r.json()
    except ValueError:
        corpo = {"error": {"message": r.text[:200]}}
    if r.status_code != 200 or (isinstance(corpo, dict) and "error" in corpo):
        raise ErroMeta(r.status_code, corpo, url)
    return corpo


# ------------------------------------------------------------------ leitura (sem banco)
class Cliente:
    """Le uma conta. Token IGAA (login do Instagram) usa graph.instagram.com e /me.
    Token EAA (login unificado do Meta, desde 2026) usa graph.facebook.com e o id da conta no lugar de /me;
    o mesmo token pode valer para as duas contas."""

    def __init__(self, token: str, http: Http | None = None, conta: str = ""):
        self.token = token
        self.http = http or _http_padrao
        self.unificado = token.startswith("EAA")
        self.base = BASE_FB if self.unificado else BASE
        self.eu = "me"
        if self.unificado:
            self.eu = os.environ.get(f"IG_ID_{conta.upper()}", "") or IDS_PADRAO.get(conta, "") or self._id_atribuido(conta)

    def _id_atribuido(self, conta: str) -> str:
        try:
            corpo = self.get("me/assigned_instagram_accounts", fields="id,username")
        except ErroMeta:
            return "me"
        alvo = {"contagem": "contagem", "bh": "centrosul"}.get(conta, conta)
        for c in corpo.get("data") or []:
            if alvo in (c.get("username") or ""):
                return c["id"]
        return "me"

    def get(self, caminho: str, **params) -> Any:
        if not caminho.startswith("http"):
            if caminho == "me" or caminho.startswith("me/"):
                caminho = self.eu + caminho[2:] if not caminho.startswith("me/assigned") else caminho
            params["access_token"] = self.token
            caminho = f"{self.base}/{versao()}/{caminho.lstrip('/')}"
        return self.http(caminho, params)

    def responder(self, comment_id: str, mensagem: str, http_post: Http | None = None) -> str:
        """Unica escrita: resposta publica a um comentario. Devolve o id da resposta."""
        url = f"{self.base}/{versao()}/{comment_id}/replies"
        corpo = (http_post or _http_post_padrao)(url, {"message": mensagem, "access_token": self.token})
        return str((corpo or {}).get("id") or "")

    def _post(self, caminho: str, http_post: Http | None, **params) -> Any:
        caminho = self.eu + caminho[2:] if caminho.startswith("me/") else caminho
        params["access_token"] = self.token
        return (http_post or _http_post_padrao)(f"{self.base}/{versao()}/{caminho}", params)

    def midia_para_copiar(self, post_id: str) -> dict:
        return self.get(post_id, fields="id,media_type,media_product_type,media_url,thumbnail_url,caption,permalink,"
                                         "children{media_type,media_url}")

    def _esperar_container(self, cid: str, espera: float, tentativas: int = 40) -> None:
        for _ in range(tentativas):
            corpo = self.get(cid, fields="status_code,status")
            st = corpo.get("status_code")
            if st in (None, "FINISHED", "PUBLISHED"):
                return
            if st in ("ERROR", "EXPIRED"):
                raise ErroMeta(400, {"error": {"message": f"Meta nao processou a midia ({st}: {corpo.get('status')})"}})
            time.sleep(espera)
        raise ErroMeta(408, {"error": {"message": "Meta demorou demais para processar o video"}})

    def publicar_copia(self, origem: dict, legenda: str, http_post: Http | None = None, espera: float = 5,
                       url_de: Callable[[str], str] | None = None) -> str:
        """Publica nesta conta uma copia do post 'origem' (dict de midia_para_copiar). Devolve o id novo.
        url_de troca a URL do CDN do Instagram por uma nossa (o Meta recusa buscar a propria CDN: erro 2207076)."""
        url_de = url_de or (lambda u: u)
        tipo = origem.get("media_type")
        if tipo == "CAROUSEL_ALBUM":
            filhos = []
            for f in (origem.get("children") or {}).get("data") or []:
                if f.get("media_type") == "VIDEO":
                    c = self._post("me/media", http_post, media_type="VIDEO", video_url=url_de(f["media_url"]), is_carousel_item="true")
                else:
                    c = self._post("me/media", http_post, image_url=url_de(f["media_url"]), is_carousel_item="true")
                self._esperar_container(c["id"], espera)
                filhos.append(c["id"])
            if not filhos:
                raise ErroMeta(400, {"error": {"message": "carrossel sem itens"}})
            cont = self._post("me/media", http_post, media_type="CAROUSEL", children=",".join(filhos[:10]), caption=legenda)
        elif tipo == "STORY":
            cont = self._post("me/media", http_post, media_type="STORIES", image_url=url_de(origem["media_url"]))
        elif tipo == "VIDEO":
            cont = self._post("me/media", http_post, media_type="REELS", video_url=url_de(origem["media_url"]), caption=legenda,
                              share_to_feed="true")
        else:
            cont = self._post("me/media", http_post, image_url=url_de(origem["media_url"]), caption=legenda)
        self._esperar_container(cont["id"], espera)
        pub = self._post("me/media_publish", http_post, creation_id=cont["id"])
        return str(pub.get("id") or "")

    def _paginas(self, caminho: str, limite: int, **params) -> list[dict]:
        out: list[dict] = []
        corpo = self.get(caminho, **params)
        while True:
            out += corpo.get("data") or []
            paging = corpo.get("paging") or {}
            depois = (paging.get("cursors") or {}).get("after")
            if len(out) >= limite or not paging.get("next") or not depois:
                return out[:limite]
            # pede a pagina seguinte pelo cursor, com a nossa versao e o nosso token: seguir o link "next"
            # do Meta (que vem com outra versao da API) da "(#200) Provide valid app ID" no login unificado
            corpo = self.get(caminho, **{**params, "after": depois})

    def perfil(self) -> dict:
        campos = "id,username,name,followers_count,follows_count,media_count" if self.unificado else \
            "user_id,username,name,followers_count,follows_count,media_count"
        return self.get("me", fields=campos)

    def posts(self, limite: int = 50) -> list[dict]:
        return self._paginas("me/media", limite, fields=CAMPOS_POST, limit=min(limite, 50))

    def comentarios(self, post_id: str, limite: int = 200) -> list[dict]:
        return self._paginas(f"{post_id}/comments", limite, fields=CAMPOS_COMENTARIO, limit=50)

    def metricas_post(self, post: dict) -> dict:
        tipo = "STORY" if post.get("media_product_type") == "STORY" else (
            "REELS" if post.get("media_product_type") == "REELS" else "FEED")
        try:
            corpo = self.get(f"{post['id']}/insights", metric=METRICAS_POST[tipo])
        except ErroMeta as e:
            if e.token_invalido:
                raise
            return {"_erro": e.mensagem[:120]}   # ex.: post antigo demais ou feito antes de virar conta profissional
        return {m["name"]: _valor(m) for m in corpo.get("data") or []}

    def metricas_dia(self, dia: datetime) -> dict:
        """Totais da conta em um dia (00h-24h de Brasilia). Cada metrica pode falhar sozinha."""
        ini = dia.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=BR)
        fim = ini + timedelta(days=1)
        out: dict[str, Any] = {}
        for m in METRICAS_CONTA:
            try:
                corpo = self.get("me/insights", metric=m, period="day", metric_type="total_value",
                                 since=int(ini.timestamp()), until=int(fim.timestamp()))
                for d in corpo.get("data") or []:
                    out[d["name"]] = _valor(d)
            except ErroMeta as e:
                if e.token_invalido:
                    raise
                out.setdefault("_erros", {})[m] = e.mensagem[:120]
        return out

    def seguidores_por_dia(self) -> dict[str, int]:
        """Novos seguidores por dia (ultimos 30 dias). O Meta so entrega para contas com 100+ seguidores."""
        try:
            corpo = self.get("me/insights", metric="follower_count", period="day",
                             since=int((datetime.now(BR) - timedelta(days=29)).timestamp()),
                             until=int(datetime.now(BR).timestamp()))
        except ErroMeta as e:
            if e.token_invalido:
                raise
            return {}
        out = {}
        for d in corpo.get("data") or []:
            for v in d.get("values") or []:
                dia = _dia_br(v.get("end_time"))
                if dia:
                    out[dia] = v.get("value") or 0
        return out

    def publico(self) -> dict:
        """Seguidores por cidade, idade e genero (so agregados)."""
        out: dict[str, Any] = {}
        for b in PUBLICO:
            try:
                corpo = self.get("me/insights", metric="follower_demographics", period="lifetime",
                                 metric_type="total_value", breakdown=b)
            except ErroMeta as e:
                if e.token_invalido:
                    raise
                out.setdefault("_erros", {})[b] = e.mensagem[:120]
                continue
            for d in corpo.get("data") or []:
                for br in ((d.get("total_value") or {}).get("breakdowns") or []):
                    out[b] = {"|".join(r.get("dimension_values") or []): r.get("value") for r in br.get("results") or []}
        return out

    def renovar(self) -> tuple[str, int]:
        """Troca o token de 60 dias por outro de 60 dias. O Meta so aceita token com mais de 24 h."""
        corpo = self.http(f"{BASE}/refresh_access_token", {"grant_type": "ig_refresh_token", "access_token": self.token})
        return corpo["access_token"], int(corpo.get("expires_in") or 0)


def _valor(m: dict) -> Any:
    if "total_value" in m:
        return (m["total_value"] or {}).get("value")
    vals = m.get("values") or []
    return vals[-1].get("value") if vals else None


def _dia_br(iso: str | None) -> str:
    """end_time do Meta marca o FIM do dia (meia-noite do Pacifico, ~08h UTC): o valor e do dia anterior."""
    if not iso:
        return ""
    try:
        t = datetime.fromisoformat(iso.replace("+0000", "+00:00"))
    except ValueError:
        return ""
    return (t.astimezone(timezone.utc).date() - timedelta(days=1)).isoformat()


def comentarios_planos(conta: str, post_id: str, brutos: list[dict], nosso_usuario: str) -> list[dict]:
    """Comentarios + respostas numa lista so, marcando os que sao da propria conta e se cada
    comentario de cliente ja tem resposta nossa."""
    out = []
    nosso = (nosso_usuario or "").lower()
    for c in brutos:
        respostas = (c.get("replies") or {}).get("data") or []
        respondido = any((r.get("username") or "").lower() == nosso for r in respostas)
        out.append(_com(conta, post_id, c, None, nosso, respondido))
        out += [_com(conta, post_id, r, c["id"], nosso, None) for r in respostas]
    return out


def _com(conta, post_id, c, pai, nosso, respondido) -> dict:
    return {"id": c["id"], "conta": conta, "post_id": post_id, "pai_id": pai, "usuario": c.get("username") or "",
            "texto": c.get("text") or "", "criado_em": c.get("timestamp"), "curtidas": c.get("like_count") or 0,
            "nosso": (c.get("username") or "").lower() == nosso and bool(nosso), "respondido": respondido}


# ------------------------------------------------------------------ banco
CRIAR = """
CREATE TABLE IF NOT EXISTS ig_tokens (conta TEXT PRIMARY KEY, token TEXT NOT NULL, origem TEXT NOT NULL,
    renovado_em TIMESTAMPTZ NOT NULL DEFAULT now(), expira_em TIMESTAMPTZ);
CREATE TABLE IF NOT EXISTS ig_posts (id TEXT PRIMARY KEY, conta TEXT NOT NULL, legenda TEXT, tipo TEXT, formato TEXT,
    link TEXT, imagem TEXT, publicado_em TIMESTAMPTZ, curtidas INT, comentarios INT, metricas JSONB,
    visto_em TIMESTAMPTZ NOT NULL DEFAULT now(), atualizado_em TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS ig_comentarios (id TEXT PRIMARY KEY, conta TEXT NOT NULL, post_id TEXT NOT NULL, pai_id TEXT,
    usuario TEXT, texto TEXT, criado_em TIMESTAMPTZ, curtidas INT, nosso BOOLEAN, respondido BOOLEAN,
    visto_em TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS ig_dia (conta TEXT NOT NULL, dia DATE NOT NULL, metricas JSONB NOT NULL,
    atualizado_em TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (conta, dia));
CREATE TABLE IF NOT EXISTS ig_publico (conta TEXT NOT NULL, mes TEXT NOT NULL, dados JSONB NOT NULL,
    atualizado_em TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (conta, mes));
CREATE TABLE IF NOT EXISTS ig_respostas (comentario_id TEXT PRIMARY KEY, conta TEXT NOT NULL, resposta_id TEXT,
    mensagem TEXT NOT NULL, em TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS ig_republicados (origem_id TEXT NOT NULL, destino TEXT NOT NULL, novo_id TEXT,
    link TEXT, legenda TEXT, em TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (origem_id, destino));
CREATE TABLE IF NOT EXISTS ig_agendados (chave TEXT NOT NULL, conta TEXT NOT NULL, novo_id TEXT, link TEXT,
    legenda TEXT, em TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (chave, conta));
CREATE TABLE IF NOT EXISTS ig_agenda (chave TEXT NOT NULL, conta TEXT NOT NULL, dia DATE NOT NULL, legenda TEXT NOT NULL,
    titulo TEXT, criado_em TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (chave, conta));
CREATE TABLE IF NOT EXISTS ig_agenda_midia (chave TEXT NOT NULL, conta TEXT NOT NULL, pos INT NOT NULL, tipo TEXT NOT NULL,
    dados BYTEA NOT NULL, PRIMARY KEY (chave, conta, pos));
ALTER TABLE ig_agenda ADD COLUMN IF NOT EXISTS formato TEXT NOT NULL DEFAULT 'feed';
CREATE INDEX IF NOT EXISTS ig_comentarios_criado ON ig_comentarios (conta, criado_em);
CREATE INDEX IF NOT EXISTS ig_posts_publicado ON ig_posts (conta, publicado_em);
"""

_pronto = False


def ligado() -> bool:
    return bool(os.environ.get("DATABASE_URL")) and any(os.environ.get(v) for v in CONTAS.values())


def contas_configuradas() -> list[str]:
    return [c for c, v in CONTAS.items() if os.environ.get(v, "").strip()]


def _con():
    import psycopg
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5)


def _garantir(con) -> None:
    global _pronto
    if not _pronto:
        con.execute(CRIAR)
        con.commit()
        _pronto = True


def _hash(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()[:16]


def limpar_token(t: str) -> str:
    """Tira o que costuma vir junto ao copiar no celular: espacos, quebras, aspas, 'Bearer'."""
    t = "".join((t or "").split()).strip("\"'`“”‘’")
    return t[6:] if t.lower().startswith("bearer") else t


def formato_token(conta: str) -> str:
    """Descricao segura do token da variavel (nunca o token): tamanho, comeco e problemas."""
    bruto = os.environ.get(CONTAS[conta], "")
    if not bruto.strip():
        return "variável vazia"
    t = limpar_token(bruto)
    obs = []
    if t != bruto:
        obs.append("tinha espaço/aspas/quebra (limpo automaticamente)")
    if t.startswith("EAA"):
        obs.append("token do login unificado do Meta")
    elif not t.startswith("IG"):
        obs.append("não começa com IG nem EAA")
    if len(t) < 100:
        obs.append("curto demais: parece cortado")
    return f"{len(t)} caracteres, começa com {t[:4]}…" + (f" ({'; '.join(obs)})" if obs else "")


def token_da_conta(con, conta: str) -> str:
    """Token renovado do banco; se a variavel mudou (token novo colado pela De), vale a variavel."""
    da_var = limpar_token(os.environ.get(CONTAS[conta], ""))
    linha = con.execute("SELECT token, origem FROM ig_tokens WHERE conta = %s", (conta,)).fetchone()
    if linha and linha[1] == _hash(da_var):
        return linha[0]
    con.execute("""INSERT INTO ig_tokens (conta, token, origem, renovado_em, expira_em) VALUES (%s, %s, %s, now(), NULL)
                   ON CONFLICT (conta) DO UPDATE SET token = EXCLUDED.token, origem = EXCLUDED.origem,
                   renovado_em = now(), expira_em = NULL""", (conta, da_var, _hash(da_var)))
    return da_var


def renovar_se_preciso(con, conta: str, cli: Cliente) -> str:
    """Renova a cada 7 dias (o token dura 60). Falha na renovacao nao impede a coleta.
    Token do login unificado (EAA) nao se renova por aqui: a validade vem da configuracao do app."""
    if cli.unificado:
        return "login unificado (sem renovação)"
    linha = con.execute("SELECT renovado_em FROM ig_tokens WHERE conta = %s", (conta,)).fetchone()
    if linha and linha[0] and datetime.now(timezone.utc) - linha[0] < timedelta(days=7):
        return "em dia"
    try:
        novo, expira = cli.renovar()
    except ErroMeta as e:
        return f"falhou ({e.mensagem[:80]})"
    con.execute("UPDATE ig_tokens SET token = %s, renovado_em = now(), expira_em = now() + make_interval(secs => %s) "
                "WHERE conta = %s", (novo, expira, conta))
    cli.token = novo
    return "renovado"


def _gravar_posts(con, conta: str, posts: list[dict]) -> None:
    for p in posts:
        con.execute("""INSERT INTO ig_posts (id, conta, legenda, tipo, formato, link, imagem, publicado_em, curtidas, comentarios, metricas)
            VALUES (%(id)s, %(conta)s, %(legenda)s, %(tipo)s, %(formato)s, %(link)s, %(imagem)s, %(publicado_em)s, %(curtidas)s, %(comentarios)s, %(metricas)s)
            ON CONFLICT (id) DO UPDATE SET legenda = EXCLUDED.legenda, link = EXCLUDED.link, imagem = EXCLUDED.imagem,
              curtidas = EXCLUDED.curtidas, comentarios = EXCLUDED.comentarios,
              metricas = COALESCE(EXCLUDED.metricas, ig_posts.metricas), atualizado_em = now()""",
                    {"id": p["id"], "conta": conta, "legenda": p.get("caption") or "", "tipo": p.get("media_type"),
                     "formato": p.get("media_product_type"), "link": p.get("permalink"),
                     "imagem": p.get("thumbnail_url") or p.get("media_url"), "publicado_em": p.get("timestamp"),
                     "curtidas": p.get("like_count"), "comentarios": p.get("comments_count"),
                     "metricas": json.dumps(p["_metricas"], ensure_ascii=False) if p.get("_metricas") else None})


def _gravar_comentarios(con, comentarios: list[dict]) -> None:
    for c in comentarios:
        con.execute("""INSERT INTO ig_comentarios (id, conta, post_id, pai_id, usuario, texto, criado_em, curtidas, nosso, respondido)
            VALUES (%(id)s, %(conta)s, %(post_id)s, %(pai_id)s, %(usuario)s, %(texto)s, %(criado_em)s, %(curtidas)s, %(nosso)s, %(respondido)s)
            ON CONFLICT (id) DO UPDATE SET texto = EXCLUDED.texto, curtidas = EXCLUDED.curtidas,
              respondido = COALESCE(EXCLUDED.respondido, ig_comentarios.respondido)""", c)


def permissoes_do_token(cli: "Cliente") -> list[str]:
    """Permissoes concedidas ao token do login unificado (so os nomes; nada do token)."""
    try:
        corpo = cli.http(f"{BASE_FB}/{versao()}/me/permissions", {"access_token": cli.token})
    except ErroMeta as e:
        return [f"? {e.mensagem[:80]}"]
    return sorted(p.get("permission", "") for p in (corpo.get("data") or []) if p.get("status") == "granted")


_VARREDURA_COMPLETA: dict[str, float] = {}


def coletar_conta(con, conta: str, http: Http | None = None, agora: datetime | None = None,
                  dias_metricas_post: int = 30, posts_comentarios: int = 30) -> dict:
    """Uma rodada completa de uma conta. Devolve um resumo (sem token)."""
    agora = agora or datetime.now(BR)
    cli = Cliente(token_da_conta(con, conta), http, conta)
    res: dict[str, Any] = {"conta": conta}
    perfil = cli.perfil()
    res["usuario"] = perfil.get("username")
    res["seguidores"] = perfil.get("followers_count")
    res["midias"] = perfil.get("media_count")
    res["token"] = renovar_se_preciso(con, conta, cli)
    if cli.unificado:
        res["permissoes"] = permissoes_do_token(cli)

    # uma vez por dia (e na 1a coleta do processo) varre os posts dos ultimos 2 anos (IG_DIAS_COMENTARIOS)
    # atras de comentarios; nas outras coletas, so os 30 posts mais novos
    completa = time.time() - _VARREDURA_COMPLETA.get(conta, 0) > 86400
    dias_coment = int(os.environ.get("IG_DIAS_COMENTARIOS", "730") or 730)
    posts = cli.posts(limite=400 if completa else 50)
    limite_metricas = agora - timedelta(days=dias_metricas_post)
    limite_coment = agora - timedelta(days=dias_coment)
    comentarios: list[dict] = []
    for i, p in enumerate(posts):
        quando = _dt(p.get("timestamp"))
        if quando and quando >= limite_metricas:
            p["_metricas"] = cli.metricas_post(p)
        no_alcance = i < posts_comentarios or (completa and quando and quando >= limite_coment)
        if no_alcance and (p.get("comments_count") or 0) > 0:
            try:
                comentarios += comentarios_planos(conta, p["id"], cli.comentarios(p["id"]), res["usuario"])
            except ErroMeta as e:   # um post com problema nao derruba a coleta inteira
                if e.token_invalido:
                    raise
                log.warning("instagram %s: comentarios do post %s falharam: %s", conta, p["id"], e)
    _gravar_posts(con, conta, posts)
    _gravar_comentarios(con, comentarios)
    if completa:
        _VARREDURA_COMPLETA[conta] = time.time()
    res["posts"], res["comentarios"] = len(posts), len(comentarios)

    # metricas do dia de ontem e de hoje (parcial); seguidores dos ultimos 30 dias
    novos = cli.seguidores_por_dia()
    # ontem e hoje sempre; mais os ultimos 30 dias que ainda nao tem alcance (ex.: antes da permissao
    # de estatisticas), no maximo 10 por coleta para nao pesar
    faltando = [r[0] for r in con.execute(
        """SELECT d::date FROM generate_series(current_date - 30, current_date - 2, interval '1 day') d
           WHERE NOT EXISTS (SELECT 1 FROM ig_dia x WHERE x.conta = %s AND x.dia = d::date AND x.metricas ? 'reach')
           ORDER BY d DESC LIMIT 10""", (conta,)).fetchall()]
    dias = [agora - timedelta(days=1), agora] + [datetime(f.year, f.month, f.day, 12, tzinfo=BR) for f in faltando]
    for d in dias:
        m = cli.metricas_dia(d)
        dia = d.date().isoformat()
        m["seguidores_total"] = perfil.get("followers_count") if d is agora else None
        if dia in novos:
            m["novos_seguidores"] = novos[dia]
        _gravar_dia(con, conta, dia, m)
    for dia, n in novos.items():   # preenche dias antigos so com seguidores, sem apagar o resto
        con.execute("""INSERT INTO ig_dia (conta, dia, metricas) VALUES (%s, %s, %s)
                       ON CONFLICT (conta, dia) DO UPDATE SET metricas = ig_dia.metricas || EXCLUDED.metricas""",
                    (conta, dia, json.dumps({"novos_seguidores": n})))

    mes = agora.strftime("%Y-%m")
    if not con.execute("SELECT 1 FROM ig_publico WHERE conta = %s AND mes = %s AND atualizado_em > now() - interval '1 day' "
                       "AND NOT dados ? '_erros' AND dados ? 'age,gender'",
                       (conta, mes)).fetchone():
        pub = cli.publico()
        con.execute("""INSERT INTO ig_publico (conta, mes, dados) VALUES (%s, %s, %s)
                       ON CONFLICT (conta, mes) DO UPDATE SET dados = EXCLUDED.dados, atualizado_em = now()""",
                    (conta, mes, json.dumps(pub, ensure_ascii=False)))
    return res


def _gravar_dia(con, conta: str, dia: str, m: dict) -> None:
    m = {k: v for k, v in m.items() if v is not None}
    con.execute("""INSERT INTO ig_dia (conta, dia, metricas) VALUES (%s, %s, %s)
                   ON CONFLICT (conta, dia) DO UPDATE SET metricas = (ig_dia.metricas - '_erros') || EXCLUDED.metricas,
                   atualizado_em = now()""",
                (conta, dia, json.dumps(m, ensure_ascii=False)))


def _dt(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("+0000", "+00:00"))
    except ValueError:
        return None


def _logar_pendentes(con, conta: str) -> None:
    """Deixa no log os comentarios de 1o nivel ainda sem resposta nossa (30 dias), para conferir
    pelos logs do Railway sem abrir o painel. Comentario e publico; nada de token."""
    try:
        cur = con.cursor()
        cur.execute("""SELECT id, post_id, usuario, texto, criado_em FROM ig_comentarios
            WHERE conta = %s AND pai_id IS NULL AND NOT COALESCE(nosso, false)
              AND NOT COALESCE(respondido, false) AND criado_em > now() - interval '30 days'
              AND NOT EXISTS (SELECT 1 FROM ig_respostas r WHERE r.comentario_id = ig_comentarios.id)
            ORDER BY criado_em""", (conta,))
        linhas = cur.fetchall()
        log.info("instagram %s: %d comentario(s) sem resposta", conta, len(linhas))
        for i, post, usuario, texto, criado in linhas:
            log.info("instagram %s pendente: id=%s post=%s em=%s @%s: %s", conta, i, post,
                     criado.isoformat() if criado else "", usuario, (texto or "")[:200].replace("\n", " "))
    except Exception:  # noqa: BLE001
        con.rollback()
        log.exception("instagram %s: falha ao listar pendentes", conta)


def coletar(http: Http | None = None) -> dict:
    """Coleta todas as contas configuradas (uma falha nao derruba a outra)."""
    with _trava:
        if ESTADO["rodando"]:
            return ESTADO
        ESTADO["rodando"] = True
    try:
        with _con() as con:
            _garantir(con)
            for conta in contas_configuradas():
                try:
                    r = coletar_conta(con, conta, http)
                    r["ok"] = True
                except ErroMeta as e:
                    con.rollback()
                    r = {"conta": conta, "ok": False, "erro": e.mensagem, "token_invalido": e.token_invalido}
                    log.warning("instagram %s: %s | token: %s", conta, e, formato_token(conta))
                except Exception as e:  # noqa: BLE001
                    con.rollback()
                    r = {"conta": conta, "ok": False, "erro": type(e).__name__}
                    log.exception("instagram %s", conta)
                r["em"] = time.time()
                ESTADO["contas"][conta] = r
                con.commit()
                if r.get("ok"):
                    _logar_pendentes(con, conta)
        ESTADO["ultima_coleta"] = time.time()
    finally:
        ESTADO["rodando"] = False
    return ESTADO


# ------------------------------------------------------------------ leitura para as rotinas e o painel
def dados(dias: int = 30, conta: str = "") -> dict:
    """Tudo que as rotinas precisam, de uma vez. Sem token; com nomes de usuario so nos comentarios
    (a rotina de comentarios precisa saber a quem responde)."""
    filtro = " AND conta = %(conta)s" if conta else ""
    p = {"dias": dias, "conta": conta}
    with _con() as con:
        _garantir(con)
        cur = con.cursor()

        def linhas(sql: str) -> list[dict]:
            cur.execute(sql, p)
            nomes = [d.name for d in cur.description]
            return [_jsonavel(dict(zip(nomes, r))) for r in cur.fetchall()]

        return {
            "gerado_em": datetime.now(BR).isoformat(timespec="seconds"),
            "contas": {c: {**{k: v for k, v in ESTADO["contas"].get(c, {}).items() if k != "em"},
                           "nome": NOME_CONTA[c]} for c in contas_configuradas()},
            "posts": linhas("SELECT id, conta, publicado_em, formato, tipo, link, imagem, legenda, curtidas, comentarios, metricas "
                            "FROM ig_posts WHERE publicado_em > now() - make_interval(days => %(dias)s)" + filtro
                            + " ORDER BY publicado_em DESC"),
            "comentarios": linhas("SELECT id, conta, post_id, pai_id, usuario, texto, criado_em, curtidas, nosso, respondido "
                                  "FROM ig_comentarios WHERE criado_em > now() - make_interval(days => %(dias)s)" + filtro
                                  + " ORDER BY criado_em DESC"),
            "por_dia": linhas("SELECT conta, dia, metricas FROM ig_dia WHERE dia > current_date - %(dias)s" + filtro
                              + " ORDER BY dia DESC, conta"),
            "publico": linhas("SELECT DISTINCT ON (conta) conta, mes, dados FROM ig_publico WHERE true" + filtro
                              + " ORDER BY conta, mes DESC"),
        }


class RespostaRecusada(Exception):
    pass


def responder(conta: str, comentario_id: str, mensagem: str, http: Http | None = None,
              http_post: Http | None = None) -> dict:
    """Publica UMA resposta a um comentario de 1o nivel da conta. Recusa se o comentario nao e da conta,
    se ja tem resposta nossa (no Meta ou enviada por aqui) ou se a mensagem e vazia/longa demais."""
    mensagem = (mensagem or "").strip()
    if conta not in CONTAS:
        raise RespostaRecusada("conta desconhecida")
    if not mensagem or len(mensagem) > 2200:
        raise RespostaRecusada("mensagem vazia ou com mais de 2200 caracteres")
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("SELECT pai_id, nosso, respondido FROM ig_comentarios WHERE id = %s AND conta = %s",
                    (comentario_id, conta))
        linha = cur.fetchone()
        if not linha:
            raise RespostaRecusada("comentario nao encontrado nessa conta (rode a coleta antes)")
        pai_id, nosso, respondido = linha
        if pai_id or nosso:
            raise RespostaRecusada("so respondo comentario de primeiro nivel de outra pessoa")
        if respondido:
            raise RespostaRecusada("comentario ja tem resposta da conta")
        # trava contra resposta dupla (duas rodadas ao mesmo tempo): reserva antes de publicar
        cur.execute("INSERT INTO ig_respostas (comentario_id, conta, mensagem) VALUES (%s, %s, %s) "
                    "ON CONFLICT (comentario_id) DO NOTHING", (comentario_id, conta, mensagem))
        if cur.rowcount == 0:
            raise RespostaRecusada("ja foi respondido por aqui")
        con.commit()
        try:
            cli = Cliente(token_da_conta(con, conta), http, conta)
            resposta_id = cli.responder(comentario_id, mensagem, http_post)
        except Exception:
            con.execute("DELETE FROM ig_respostas WHERE comentario_id = %s", (comentario_id,))
            con.commit()
            raise
        con.execute("UPDATE ig_respostas SET resposta_id = %s WHERE comentario_id = %s", (resposta_id, comentario_id))
        con.execute("UPDATE ig_comentarios SET respondido = true WHERE id = %s", (comentario_id,))
        con.commit()
    log.info("instagram %s: respondido comentario %s (resposta %s)", conta, comentario_id, resposta_id)
    return {"ok": True, "conta": conta, "comentario_id": comentario_id, "resposta_id": resposta_id}


# copia temporaria das midias (1 h) servida em /ig-midia/<chave>, para o Meta baixar de um endereco nosso
MIDIA_TEMP: dict[str, tuple[bytes, str, float]] = {}


def guardar_midia(url: str, base_url: str) -> str:
    import secrets
    import httpx
    agora = time.time()
    for k in [k for k, v in MIDIA_TEMP.items() if v[2] < agora]:
        MIDIA_TEMP.pop(k, None)
    r = httpx.get(url, timeout=120, follow_redirects=True)
    r.raise_for_status()
    tipo = r.headers.get("content-type", "application/octet-stream").split(";")[0]
    ext = ".mp4" if "video" in tipo else ".jpg"
    chave = secrets.token_urlsafe(16) + ext
    MIDIA_TEMP[chave] = (r.content, tipo, agora + 3600)
    return f"{base_url.rstrip('/')}/ig-midia/{chave}"


def republicar(origem_id: str, destino: str, legenda: str, origem_conta: str = "contagem",
               http: Http | None = None, http_post: Http | None = None, espera: float = 5,
               base_url: str = "") -> dict:
    """Copia um post de uma conta (padrao Contagem) para outra (ex.: BH), com legenda propria.
    Uma vez so por post e destino (tabela ig_republicados)."""
    legenda = (legenda or "").strip()
    if destino not in CONTAS or origem_conta not in CONTAS or destino == origem_conta:
        raise RespostaRecusada("conta de origem/destino invalida")
    if len(legenda) > 2200:
        raise RespostaRecusada("legenda com mais de 2200 caracteres")
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("SELECT 1 FROM ig_posts WHERE id = %s AND conta = %s", (origem_id, origem_conta))
        if not cur.fetchone():
            raise RespostaRecusada("post de origem nao encontrado (rode a coleta antes)")
        cur.execute("INSERT INTO ig_republicados (origem_id, destino, legenda) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING", (origem_id, destino, legenda))
        if cur.rowcount == 0:
            raise RespostaRecusada("esse post ja foi publicado nessa conta")
        con.commit()
        try:
            src = Cliente(token_da_conta(con, origem_conta), http, origem_conta)
            dst = Cliente(token_da_conta(con, destino), http, destino)
            url_de = (lambda u: guardar_midia(u, base_url)) if base_url else None
            novo_id = dst.publicar_copia(src.midia_para_copiar(origem_id), legenda, http_post, espera, url_de)
            link = ""
            try:
                link = dst.get(novo_id, fields="permalink").get("permalink") or ""
            except ErroMeta:
                pass
        except Exception:
            con.execute("DELETE FROM ig_republicados WHERE origem_id = %s AND destino = %s", (origem_id, destino))
            con.commit()
            raise
        con.execute("UPDATE ig_republicados SET novo_id = %s, link = %s WHERE origem_id = %s AND destino = %s",
                    (novo_id, link, origem_id, destino))
        con.commit()
    log.info("instagram: post %s de %s publicado em %s (%s)", origem_id, origem_conta, destino, novo_id)
    return {"ok": True, "origem_id": origem_id, "destino": destino, "novo_id": novo_id, "link": link}


TIPOS_MIDIA = {"image/jpeg": "IMAGE", "video/mp4": "VIDEO"}


def guardar_bytes(conteudo: bytes, tipo: str, base_url: str) -> str:
    import secrets
    agora = time.time()
    for k in [k for k, v in MIDIA_TEMP.items() if v[2] < agora]:
        MIDIA_TEMP.pop(k, None)
    chave = secrets.token_urlsafe(16) + (".mp4" if tipo == "video/mp4" else ".jpg")
    MIDIA_TEMP[chave] = (conteudo, tipo, agora + 3600)
    return f"{base_url.rstrip('/')}/ig-midia/{chave}"


def publicar_novo(chave: str, conta: str, legenda: str, midias: list[dict], http: Http | None = None,
                  http_post: Http | None = None, espera: float = 5, base_url: str = "", formato: str = "feed") -> dict:
    """Publica um post NOVO (da agenda de Dé) a partir de imagens/videos enviados em base64.
    midias = [{"tipo": "image/jpeg"|"video/mp4", "base64": "..."}]; 2 a 10 viram carrossel.
    'chave' (ex.: "2026-12-20-natal") garante uma publicacao so por conta (tabela ig_agendados)."""
    import base64
    chave, legenda = (chave or "").strip()[:120], (legenda or "").strip()
    if conta not in CONTAS:
        raise RespostaRecusada("conta invalida (contagem ou bh)")
    if not chave:
        raise RespostaRecusada("falta a chave do post da agenda")
    if len(legenda) > 2200:
        raise RespostaRecusada("legenda com mais de 2200 caracteres")
    if not 1 <= len(midias or []) <= 10:
        raise RespostaRecusada("mande de 1 a 10 midias")
    if formato == "story" and (len(midias) != 1 or (midias[0].get("tipo") or "").lower() != "image/jpeg"):
        raise RespostaRecusada("story: 1 imagem image/jpeg por vez")
    arquivos = []
    for m in midias:
        tipo = str(m.get("tipo") or "").lower()
        if tipo not in TIPOS_MIDIA:
            raise RespostaRecusada("so image/jpeg ou video/mp4 (converta PNG/HEIC para JPEG antes)")
        try:
            arquivos.append((base64.b64decode(m.get("base64") or "", validate=True), tipo))
        except ValueError:
            raise RespostaRecusada("base64 invalido")
        if not arquivos[-1][0]:
            raise RespostaRecusada("midia vazia")
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("INSERT INTO ig_agendados (chave, conta, legenda) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                    (chave, conta, legenda))
        if cur.rowcount == 0:
            raise RespostaRecusada("esse post da agenda ja foi publicado nessa conta")
        con.commit()
        try:
            urls = [(guardar_bytes(b, t, base_url), TIPOS_MIDIA[t]) for b, t in arquivos]
            if formato == "story":
                origem = {"media_type": "STORY", "media_url": urls[0][0]}
            elif len(urls) > 1:
                origem = {"media_type": "CAROUSEL_ALBUM",
                          "children": {"data": [{"media_type": mt, "media_url": u} for u, mt in urls]}}
            else:
                origem = {"media_type": urls[0][1], "media_url": urls[0][0]}
            cli = Cliente(token_da_conta(con, conta), http, conta)
            novo_id = cli.publicar_copia(origem, legenda, http_post, espera)
            link = ""
            try:
                link = cli.get(novo_id, fields="permalink").get("permalink") or ""
            except ErroMeta:
                pass
        except Exception:
            con.execute("DELETE FROM ig_agendados WHERE chave = %s AND conta = %s", (chave, conta))
            con.commit()
            raise
        con.execute("UPDATE ig_agendados SET novo_id = %s, link = %s WHERE chave = %s AND conta = %s",
                    (novo_id, link, chave, conta))
        con.commit()
    log.info("instagram %s: post da agenda %s publicado (%s)", conta, chave, novo_id)
    return {"ok": True, "chave": chave, "conta": conta, "novo_id": novo_id, "link": link}


def agendados() -> list[dict]:
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("SELECT chave, conta, novo_id, link, em FROM ig_agendados ORDER BY em DESC")
        nomes = [d.name for d in cur.description]
        return [_jsonavel(dict(zip(nomes, r))) for r in cur.fetchall()]


def agenda_guardar(chave: str, conta: str, dia: str, legenda: str, midias: list[dict], titulo: str = "",
                   formato: str = "feed") -> dict:
    """Guarda um post na agenda (imagens no banco). Reenviar a mesma chave troca o conteudo, se ainda nao publicado."""
    import base64
    import datetime as _dt
    chave, legenda = (chave or "").strip()[:120], (legenda or "").strip()
    if conta not in CONTAS:
        raise RespostaRecusada("conta invalida (contagem ou bh)")
    if formato not in ("feed", "story"):
        raise RespostaRecusada("formato: feed ou story")
    if not chave or (not legenda and formato != "story"):
        raise RespostaRecusada("falta chave ou legenda")
    if len(legenda) > 2200:
        raise RespostaRecusada("legenda com mais de 2200 caracteres")
    if not 1 <= len(midias or []) <= 10:
        raise RespostaRecusada("mande de 1 a 10 midias")
    try:
        data = _dt.date.fromisoformat(dia)
    except ValueError:
        raise RespostaRecusada("dia invalido (AAAA-MM-DD)")
    arqs = []
    for m in midias:
        tipo = str(m.get("tipo") or "").lower()
        if tipo not in TIPOS_MIDIA:
            raise RespostaRecusada("so image/jpeg ou video/mp4")
        try:
            b = base64.b64decode(m.get("base64") or "", validate=True)
        except ValueError:
            raise RespostaRecusada("base64 invalido")
        if not b:
            raise RespostaRecusada("midia vazia")
        arqs.append((tipo, b))
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("SELECT 1 FROM ig_agendados WHERE chave = %s AND conta = %s AND novo_id IS NOT NULL", (chave, conta))
        if cur.fetchone():
            raise RespostaRecusada("esse post ja foi publicado")
        con.execute("DELETE FROM ig_agenda_midia WHERE chave = %s AND conta = %s", (chave, conta))
        con.execute("""INSERT INTO ig_agenda (chave, conta, dia, legenda, titulo, formato) VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (chave, conta) DO UPDATE SET dia = EXCLUDED.dia, legenda = EXCLUDED.legenda,
                       titulo = EXCLUDED.titulo, formato = EXCLUDED.formato""", (chave, conta, data, legenda, titulo, formato))
        for i, (tipo, b) in enumerate(arqs):
            con.execute("INSERT INTO ig_agenda_midia (chave, conta, pos, tipo, dados) VALUES (%s, %s, %s, %s, %s)",
                        (chave, conta, i, tipo, b))
        con.commit()
    return {"ok": True, "chave": chave, "conta": conta, "dia": dia, "midias": len(arqs)}


def agenda_listar() -> list[dict]:
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("""SELECT a.dia, a.chave, a.conta, a.formato, a.titulo, left(a.legenda, 80) AS legenda_inicio,
                       (SELECT count(*) FROM ig_agenda_midia m WHERE m.chave = a.chave AND m.conta = a.conta) AS midias,
                       g.link, g.novo_id
                       FROM ig_agenda a LEFT JOIN ig_agendados g ON g.chave = a.chave AND g.conta = a.conta
                       ORDER BY a.dia, a.chave""")
        nomes = [d.name for d in cur.description]
        return [_jsonavel(dict(zip(nomes, r))) for r in cur.fetchall()]


def agenda_executar(hoje: str = "", base_url: str = "", http: Http | None = None, http_post: Http | None = None,
                    espera: float = 5) -> dict:
    """Publica UM post da agenda (nas contas que tiverem esse post): o mais antigo com dia <= hoje que ainda nao saiu
    (dia perdido nao gera enxurrada). O post de Contagem fica marcado como ja republicado em BH, para a rotina da
    noite nao duplicar."""
    import base64
    import datetime as _dt
    dia = _dt.date.fromisoformat(hoje) if hoje else _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=-3))).date()
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        pend = """NOT EXISTS (SELECT 1 FROM ig_agendados g WHERE g.chave = a.chave AND g.conta = a.conta)"""
        cur.execute(f"SELECT min(a.dia) FROM ig_agenda a WHERE a.dia <= %s AND {pend}", (dia,))
        dia_exec = cur.fetchone()[0]
        if not dia_exec:
            return {"ok": True, "publicado": False, "motivo": "nada pendente para hoje", "dia": str(dia)}
        cur.execute(f"""SELECT a.chave, a.conta, a.legenda, a.formato FROM ig_agenda a WHERE a.dia = %s AND {pend}
                        ORDER BY (a.formato = 'story'), a.chave, a.conta""", (dia_exec,))
        pendentes = cur.fetchall()
        fila = []
        for chave, conta, legenda, formato in pendentes:
            cur.execute("SELECT tipo, dados FROM ig_agenda_midia WHERE chave = %s AND conta = %s ORDER BY pos", (chave, conta))
            fila.append((chave, conta, legenda, formato, [{"tipo": t, "base64": base64.b64encode(bytes(d)).decode()}
                                                          for t, d in cur.fetchall()]))
    resultados, erros = {}, {}
    for chave, conta, legenda, formato, midias in fila:
        rot = f"{chave}/{conta}"
        try:
            resultados[rot] = publicar_novo(chave, conta, legenda, midias, http, http_post, espera, base_url, formato)
        except (RespostaRecusada, ErroMeta) as e:
            erros[rot] = str(e)
    # o post de feed de Contagem ja sai tambem em BH: marca como republicado p/ a rotina da noite nao duplicar
    for rot, r in list(resultados.items()):
        chave, conta = rot.split("/")
        outro = resultados.get(f"{chave}/bh")
        if conta == "contagem" and outro and "-story" not in chave:
            with _con() as con:
                con.execute("""INSERT INTO ig_republicados (origem_id, destino, novo_id, link, legenda) VALUES (%s, 'bh', %s, %s, %s)
                               ON CONFLICT DO NOTHING""", (r["novo_id"], outro["novo_id"], outro["link"], "agenda direta"))
                con.commit()
    return {"ok": not erros, "publicado": bool(resultados), "dia": str(dia_exec), "resultados": resultados, "erros": erros}


def republicados(destino: str = "bh") -> list[dict]:
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("SELECT origem_id, destino, novo_id, link, em FROM ig_republicados WHERE destino = %s ORDER BY em DESC",
                    (destino,))
        nomes = [d.name for d in cur.description]
        return [_jsonavel(dict(zip(nomes, r))) for r in cur.fetchall()]


def pendentes(atualizar: bool = False, dias: int = 30) -> dict:
    """Comentarios de 1o nivel ainda sem resposta da propria conta, com o post. So dado publico
    (o que qualquer pessoa ve no Instagram): serve a rotina de comentarios sem senha.
    atualizar=True coleta antes, no maximo uma vez a cada 5 minutos."""
    ultima = ESTADO.get("ultima_coleta")
    if atualizar and (ultima is None or time.time() - ultima > 300):
        coletar()
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        cur.execute("""SELECT c.id, c.conta, c.usuario, c.texto, c.criado_em, c.post_id, p.link, p.legenda
            FROM ig_comentarios c LEFT JOIN ig_posts p ON p.id = c.post_id
            WHERE c.pai_id IS NULL AND NOT COALESCE(c.nosso, false) AND NOT COALESCE(c.respondido, false)
              AND NOT EXISTS (SELECT 1 FROM ig_respostas r WHERE r.comentario_id = c.id)
              AND c.criado_em > now() - make_interval(days => %s)
            ORDER BY c.criado_em""", (max(1, min(dias, 400)),))
        nomes = [d.name for d in cur.description]
        itens = [_jsonavel(dict(zip(nomes, r))) for r in cur.fetchall()]
    for i in itens:
        i["legenda"] = (i.get("legenda") or "")[:300]
        i["conta_nome"] = NOME_CONTA.get(i["conta"], i["conta"])
    ult = ESTADO.get("ultima_coleta")
    return {"gerado_em": datetime.now(BR).isoformat(timespec="seconds"),
            "ultima_coleta": datetime.fromtimestamp(ult, BR).isoformat(timespec="seconds") if ult else None,
            "contas_ok": {c: bool(ESTADO["contas"].get(c, {}).get("ok")) for c in contas_configuradas()},
            "total": len(itens), "pendentes": itens}


CONTA_PAINEL = {"contagem": "Maria Brasileira Contagem", "bh": "Maria Brasileira BH Centro-Sul"}


def painel(dias: int = 60) -> dict:
    """As 5 tabelas do Instagram do painel de inteligencia, com as mesmas colunas que o Windsor dava
    (ig_daily, ig_profile, ig_posts, ig_city, ig_demo). So numeros agregados e legendas dos nossos posts."""
    with _con() as con:
        _garantir(con)
        cur = con.cursor()
        daily, perfil, posts, cidades, demo = [], [], [], [], []
        cur.execute("SELECT conta, dia, metricas FROM ig_dia WHERE dia > current_date - %s AND dia < current_date "
                    "ORDER BY dia, conta", (dias,))
        for conta, dia, m in cur.fetchall():
            if conta not in CONTA_PAINEL or "reach" not in (m or {}):
                continue
            daily.append({"account_name": CONTA_PAINEL[conta], "date": dia.isoformat(),
                          "reach": m.get("reach"), "views": m.get("views"),
                          "follower_count_1d": m.get("novos_seguidores"),
                          "profile_links_taps": m.get("profile_links_taps"),
                          "total_interactions": m.get("total_interactions")})
        for conta in CONTA_PAINEL:
            seg = (ESTADO["contas"].get(conta) or {}).get("seguidores")
            if seg is None:
                r = con.execute("SELECT (metricas->>'seguidores_total')::int FROM ig_dia WHERE conta = %s "
                                "AND metricas ? 'seguidores_total' ORDER BY dia DESC LIMIT 1", (conta,)).fetchone()
                seg = r[0] if r else None
            n = (ESTADO["contas"].get(conta) or {}).get("midias")
            if n is None:
                n = con.execute("SELECT count(*) FROM ig_posts WHERE conta = %s AND coalesce(formato, '') <> 'STORY'",
                                (conta,)).fetchone()[0]
            perfil.append({"account_name": CONTA_PAINEL[conta], "followers_count": seg, "media_count": n})
        cur.execute("SELECT conta, publicado_em, tipo, formato, legenda, link, metricas FROM ig_posts "
                    "WHERE publicado_em > now() - interval '30 days' AND coalesce(formato, '') <> 'STORY' "
                    "ORDER BY publicado_em DESC")
        for conta, quando, tipo, formato, legenda, link, m in cur.fetchall():
            if conta not in CONTA_PAINEL:
                continue
            m = m or {}
            posts.append({"account_name": CONTA_PAINEL[conta], "date": quando.astimezone(BR).date().isoformat(),
                          "media_type": "REELS" if formato == "REELS" else tipo, "media_caption": legenda or "",
                          "media_permalink": link, "media_reach": m.get("reach"), "media_views": m.get("views"),
                          "media_engagement": m.get("total_interactions"), "media_shares": m.get("shares")})
        cur.execute("SELECT DISTINCT ON (conta) conta, dados FROM ig_publico ORDER BY conta, mes DESC")
        for conta, dados in cur.fetchall():
            if conta not in CONTA_PAINEL:
                continue
            for cidade, n in ((dados or {}).get("city") or {}).items():
                cidades.append({"account_name": CONTA_PAINEL[conta], "city": cidade, "audience_city_size": n})
            for chave, n in ((dados or {}).get("age,gender") or {}).items():
                idade, _, genero = chave.partition("|")
                demo.append({"account_name": CONTA_PAINEL[conta], "audience_gender_age_name": f"{genero or 'U'}.{idade}",
                             "audience_gender_age_size": n})
    return {"gerado_em": datetime.now(BR).isoformat(timespec="seconds"), "ig_daily": daily, "ig_profile": perfil,
            "ig_posts": posts, "ig_city": cidades, "ig_demo": demo}


def _jsonavel(d: dict) -> dict:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items()}


def resumo_status() -> tuple[str, str, str]:
    """(cor, situacao, o que fazer) para a linha do /status."""
    if not contas_configuradas():
        return ("desligado", "sem token do Instagram", "Opcional. Criar IG_TOKEN_CONTAGEM (e IG_TOKEN_BH) no Railway com o token do app do Meta.")
    if not os.environ.get("DATABASE_URL"):
        return ("erro", "tokens configurados, mas falta o banco", "DATABASE_URL no Railway.")
    contas = ESTADO["contas"]
    if not contas:
        return ("atencao", "aguardando a primeira coleta", "Normal logo após um deploy. Abrir /instagram e clicar em Coletar agora.")
    partes, cor, faz = [], "ok", ""
    for c in contas_configuradas():
        r = contas.get(c) or {}
        if r.get("ok"):
            partes.append(f"{NOME_CONTA[c]}: @{r.get('usuario')} · {r.get('posts')} posts · {r.get('comentarios')} comentários · token {r.get('token')}")
            if str(r.get("token", "")).startswith("falhou"):
                cor = "atencao"
        else:
            partes.append(f"{NOME_CONTA[c]}: erro ({r.get('erro', 'ainda não coletou')}) · token na variável: {formato_token(c)}")
            cor = "erro"
            if r.get("token_invalido"):
                faz = "Token vencido ou recusado: gerar um novo no app do Meta (Instagram > Configuração da API) e colar na variável."
    return (cor, "<br>".join(partes), faz)


# ------------------------------------------------------------------ coleta automatica
_iniciado = False


def iniciar_coleta_automatica() -> None:
    global _iniciado
    minutos = float(os.environ.get("IG_MIN_COLETA", "60") or 0)
    if _iniciado or not ligado() or minutos <= 0:
        return
    _iniciado = True

    def laco():
        time.sleep(20)   # deixa o servico subir
        while True:
            h = datetime.now(BR).hour
            if 7 <= h <= 23 or ESTADO["ultima_coleta"] is None:
                try:
                    coletar()
                except Exception:  # noqa: BLE001
                    log.exception("instagram: coleta falhou")
            time.sleep(minutos * 60)

    threading.Thread(target=laco, daemon=True, name="instagram").start()
