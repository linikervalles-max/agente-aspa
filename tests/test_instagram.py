import json
import os
from datetime import datetime

import pytest

import instagram as ig


class MetaFalso:
    """Responde como o graph.instagram.com, guardando as chamadas."""

    def __init__(self, recusar_token=False):
        self.chamadas = []
        self.recusar_token = recusar_token

    def __call__(self, url, params):
        self.chamadas.append((url, dict(params)))
        if "?" in url:
            from urllib.parse import parse_qsl
            url, q = url.split("?", 1)
            params = {**params, **dict(parse_qsl(q))}
        if self.recusar_token:
            raise ig.ErroMeta(400, {"error": {"code": 190, "message": "Error validating access token"}})
        if url.endswith("/refresh_access_token"):
            return {"access_token": "token-novo", "token_type": "bearer", "expires_in": 5184000}
        if url.endswith("/me"):
            return {"user_id": "1", "username": "mariabrasileira.contagem", "followers_count": 812, "media_count": 2}
        if url.endswith("/me/media"):
            if "after" in params:
                return {"data": [{"id": "p2", "caption": "Vidros", "media_product_type": "FEED", "media_type": "IMAGE",
                                  "timestamp": "2026-11-01T12:00:00+0000", "comments_count": 0, "like_count": 3}]}
            return {"data": [{"id": "p1", "caption": "Limpeza de fachada", "media_product_type": "REELS", "media_type": "VIDEO",
                              "permalink": "https://www.instagram.com/reel/x/", "timestamp": "2026-12-17T15:00:00+0000",
                              "comments_count": 2, "like_count": 40}],
                    "paging": {"cursors": {"after": "abc"}, "next": "https://graph.instagram.com/v27.0/me/media?after=abc"}}
        if url.endswith("/p1/comments"):
            return {"data": [
                {"id": "c1", "text": "Que trabalho lindo!", "username": "cliente1", "timestamp": "2026-12-17T16:00:00+0000",
                 "replies": {"data": [{"id": "r1", "text": "Obrigada!", "username": "mariabrasileira.contagem",
                                       "timestamp": "2026-12-17T17:00:00+0000"}]}},
                {"id": "c2", "text": "Quanto custa?", "username": "cliente2", "timestamp": "2026-12-17T18:00:00+0000"}]}
        if url.endswith("/p1/insights"):
            assert "ig_reels_avg_watch_time" in params["metric"] and "impressions" not in params["metric"]
            return {"data": [{"name": "reach", "values": [{"value": 900}]}, {"name": "views", "values": [{"value": 1500}]}]}
        if url.endswith("/me/insights"):
            m = params["metric"]
            if m == "follower_count":
                return {"data": [{"name": "follower_count", "values": [
                    {"value": 4, "end_time": "2026-12-17T08:00:00+0000"}, {"value": 2, "end_time": "2026-12-18T08:00:00+0000"}]}]}
            if m == "follower_demographics":
                return {"data": [{"name": m, "total_value": {"breakdowns": [{"dimension_keys": [params["breakdown"]], "results": [
                    {"dimension_values": ["Contagem, Minas Gerais"], "value": 300}]}]}}]}
            if m == "follows_and_unfollows":
                raise ig.ErroMeta(400, {"error": {"code": 100, "message": "metric not available"}})
            return {"data": [{"name": m, "total_value": {"value": 10}}]}
        raise AssertionError(url)


def test_posts_seguem_paginas_e_param_no_limite():
    meta = MetaFalso()
    posts = ig.Cliente("t", meta).posts(limite=50)
    assert [p["id"] for p in posts] == ["p1", "p2"]
    # a 2a pagina vai pelo cursor, com a nossa versao e o nosso token (o link "next" do Meta da erro #200)
    assert meta.chamadas[1][0].endswith("/me/media") and meta.chamadas[1][1]["after"] == "abc"
    assert meta.chamadas[1][1]["access_token"] == "t"


def test_comentarios_marcam_respondido_e_nosso():
    cli = ig.Cliente("t", MetaFalso())
    planos = ig.comentarios_planos("contagem", "p1", cli.comentarios("p1"), "MariaBrasileira.Contagem")
    por_id = {c["id"]: c for c in planos}
    assert por_id["c1"]["respondido"] is True and por_id["c1"]["nosso"] is False
    assert por_id["c2"]["respondido"] is False
    assert por_id["r1"]["nosso"] is True and por_id["r1"]["pai_id"] == "c1"


def test_metricas_do_dia_toleram_metrica_indisponivel():
    m = ig.Cliente("t", MetaFalso()).metricas_dia(datetime(2026, 12, 17))
    assert m["reach"] == 10 and "follows_and_unfollows" in m["_erros"]


def test_seguidores_por_dia_em_horario_de_brasilia():
    assert ig.Cliente("t", MetaFalso()).seguidores_por_dia() == {"2026-12-16": 4, "2026-12-17": 2}


def test_publico_so_agregado():
    pub = ig.Cliente("t", MetaFalso()).publico()
    assert pub["city"] == {"Contagem, Minas Gerais": 300}


def test_token_recusado_sobe_como_token_invalido():
    with pytest.raises(ig.ErroMeta) as e:
        ig.Cliente("t", MetaFalso(recusar_token=True)).metricas_dia(datetime(2026, 12, 17))
    assert e.value.token_invalido


def test_status_sem_token(monkeypatch):
    monkeypatch.delenv("IG_TOKEN_CONTAGEM", raising=False)
    monkeypatch.delenv("IG_TOKEN_BH", raising=False)
    assert ig.resumo_status()[0] == "desligado"
    assert not ig.ligado()


# ------------------------------------------------------------------ com Postgres de verdade
@pytest.fixture
def banco(monkeypatch):
    url = os.environ.get("IG_PG_URL") or os.environ.get("LEITOR_PG_URL")
    if not url:
        pytest.skip("defina IG_PG_URL para testar com Postgres")
    import psycopg
    with psycopg.connect(url, autocommit=True) as con:
        for t in ("ig_tokens", "ig_posts", "ig_comentarios", "ig_dia", "ig_publico", "ig_respostas", "ig_republicados", "ig_agendados", "ig_agenda", "ig_agenda_midia"):
            con.execute(f"DROP TABLE IF EXISTS {t}")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("IG_TOKEN_CONTAGEM", "token-da-variavel")
    monkeypatch.delenv("IG_TOKEN_BH", raising=False)
    monkeypatch.setattr(ig, "_pronto", False)
    ig.ESTADO["contas"].clear()
    return url


def test_coleta_grava_e_entrega_para_as_rotinas(banco):
    meta = MetaFalso()
    est = ig.coletar(meta)
    r = est["contas"]["contagem"]
    assert r["ok"] and r["posts"] == 2 and r["comentarios"] == 3 and r["token"] == "em dia"
    # 8 dias depois o servico renova; o token renovado passa a ser o usado e a variavel nao muda
    import psycopg
    with psycopg.connect(banco) as con:
        con.execute("UPDATE ig_tokens SET renovado_em = now() - interval '8 days'")
    assert ig.coletar(MetaFalso())["contas"]["contagem"]["token"] == "renovado"
    with psycopg.connect(banco) as con:
        assert ig.token_da_conta(con, "contagem") == "token-novo"
    d = ig.dados(dias=400)
    assert {p["id"] for p in d["posts"]} == {"p1", "p2"}
    assert next(p for p in d["posts"] if p["id"] == "p1")["metricas"]["views"] == 1500
    pend = [c for c in d["comentarios"] if not c["pai_id"] and not c["nosso"] and not c["respondido"]]
    assert [c["id"] for c in pend] == ["c2"]
    assert d["publico"][0]["dados"]["city"] == {"Contagem, Minas Gerais": 300}
    assert any(x["metricas"].get("novos_seguidores") == 4 for x in d["por_dia"])
    assert "token-novo" not in json.dumps(d) and "token-da-variavel" not in json.dumps(d)

    # coleta seguinte: nao renova de novo (menos de 7 dias) e nao duplica
    est = ig.coletar(MetaFalso())
    assert est["contas"]["contagem"]["token"] == "em dia"
    assert len(ig.dados(dias=400)["posts"]) == 2


def test_token_novo_na_variavel_passa_a_valer(banco, monkeypatch):
    ig.coletar(MetaFalso())
    monkeypatch.setenv("IG_TOKEN_CONTAGEM", "colado-de-novo")
    import psycopg
    with psycopg.connect(banco) as con:
        assert ig.token_da_conta(con, "contagem") == "colado-de-novo"


def test_token_vencido_aparece_no_status(banco):
    ig.coletar(MetaFalso(recusar_token=True))
    cor, sit, faz = ig.resumo_status()
    assert cor == "erro" and "gerar um novo" in faz


def test_formato_e_limpeza_do_token(monkeypatch):
    assert ig.limpar_token(' "IGAAxyz\n" ') == "IGAAxyz"
    monkeypatch.setenv("IG_TOKEN_CONTAGEM", "EAAB" + "x" * 200)
    assert "unificado" in ig.formato_token("contagem")
    monkeypatch.setenv("IG_TOKEN_CONTAGEM", " IGAA123 ")
    f = ig.formato_token("contagem")
    assert "cortado" in f and "limpo" in f and "123" not in f


def test_token_unificado_usa_graph_facebook_e_id_da_conta():
    chamadas = []

    def http(url, params):
        chamadas.append(url)
        if url.endswith("/17841437877527307"):
            return {"id": "17841437877527307", "username": "mariabrasileira.bh.centrosul", "followers_count": 10}
        if url.endswith("/17841437877527307/media"):
            return {"data": []}
        raise AssertionError(url)

    cli = ig.Cliente("EAAtoken", http, "bh")
    assert cli.perfil()["username"] == "mariabrasileira.bh.centrosul"
    assert cli.posts() == []
    assert all(u.startswith("https://graph.facebook.com/") for u in chamadas)


def test_pendentes_traz_so_o_sem_resposta_com_o_post(banco):
    ig.coletar(MetaFalso())
    r = ig.pendentes()
    assert r["total"] == 1 and r["pendentes"][0]["id"] == "c2"
    assert r["pendentes"][0]["conta_nome"] and "link" in r["pendentes"][0]
    assert "token" not in json.dumps(r)


def test_responder_publica_uma_vez_e_tira_dos_pendentes(banco):
    ig.coletar(MetaFalso())
    posts = []

    def post(url, params):
        posts.append((url, dict(params)))
        return {"id": "resp1"}

    r = ig.responder("contagem", "c2", "Oi, obrigada!", http_post=post)
    assert r["resposta_id"] == "resp1" and posts[0][0].endswith("/c2/replies")
    assert posts[0][1]["message"] == "Oi, obrigada!"
    assert ig.pendentes()["total"] == 0
    with pytest.raises(ig.RespostaRecusada):
        ig.responder("contagem", "c2", "de novo", http_post=post)
    with pytest.raises(ig.RespostaRecusada):   # ja respondido no Meta
        ig.responder("contagem", "c1", "oi", http_post=post)
    with pytest.raises(ig.RespostaRecusada):   # conta errada
        ig.responder("bh", "c2", "oi", http_post=post)
    assert len(posts) == 1


def test_responder_libera_de_novo_se_o_meta_recusar(banco):
    ig.coletar(MetaFalso())

    def falha(url, params):
        raise ig.ErroMeta(400, {"error": {"code": 10, "message": "sem permissao"}})

    with pytest.raises(ig.ErroMeta):
        ig.responder("contagem", "c2", "oi", http_post=falha)
    assert ig.pendentes()["total"] == 1


def test_republicar_copia_uma_vez_para_bh(banco, monkeypatch):
    monkeypatch.setenv("IG_TOKEN_BH", "token-bh")
    ig.coletar(MetaFalso())
    posts = []

    def http(url, params):
        if url.endswith("/p1") and "children" in params.get("fields", ""):
            return {"id": "p1", "media_type": "IMAGE", "media_url": "https://cdn/x.jpg"}
        if "status_code" in params.get("fields", ""):
            return {"status_code": "FINISHED"}
        if "permalink" == params.get("fields"):
            return {"permalink": "https://www.instagram.com/p/novo/"}
        return MetaFalso()(url, params)

    def post(url, params):
        posts.append((url, dict(params)))
        return {"id": "cont1"} if url.endswith("/media") else {"id": "novo1"}

    r = ig.republicar("p1", "bh", "Legenda BH", http=http, http_post=post, espera=0)
    assert r["novo_id"] == "novo1" and r["link"].endswith("/novo/")
    assert posts[0][1]["image_url"] == "https://cdn/x.jpg" and posts[0][1]["caption"] == "Legenda BH"
    assert posts[1][0].endswith("/media_publish")
    with pytest.raises(ig.RespostaRecusada):
        ig.republicar("p1", "bh", "de novo", http=http, http_post=post, espera=0)
    assert [x["origem_id"] for x in ig.republicados("bh")] == ["p1"]


def test_painel_entrega_as_tabelas_com_as_colunas_do_windsor(banco):
    ig.coletar(MetaFalso())
    import psycopg
    with psycopg.connect(banco, autocommit=True) as con:
        con.execute("""INSERT INTO ig_dia (conta, dia, metricas) VALUES ('contagem', current_date - 1,
                       '{"reach": 90, "views": 200, "total_interactions": 9, "profile_links_taps": 1, "novos_seguidores": 2}')
                       ON CONFLICT (conta, dia) DO UPDATE SET metricas = EXCLUDED.metricas""")
        con.execute("""UPDATE ig_publico SET dados = dados || '{"age,gender": {"25-34|F": 10, "35-44|M": 3}}'""")
    p = ig.painel()
    assert set(p) >= {"ig_daily", "ig_profile", "ig_posts", "ig_city", "ig_demo"}
    d = next(r for r in p["ig_daily"] if r["reach"] == 90)
    assert d["account_name"] == "Maria Brasileira Contagem" and d["follower_count_1d"] == 2
    assert p["ig_profile"][0]["account_name"] == "Maria Brasileira Contagem"
    assert {"F.25-34", "M.35-44"} <= {r["audience_gender_age_name"] for r in p["ig_demo"]}
    assert p["ig_city"][0]["city"] == "Contagem, Minas Gerais"
    assert all("Centro-Sul" in r["account_name"] or "Contagem" in r["account_name"] for r in p["ig_posts"])


def test_publicar_novo_da_agenda_uma_vez_e_carrossel(banco):
    import base64
    ig.coletar(MetaFalso())
    posts = []

    def http(url, params):
        if "status_code" in params.get("fields", ""):
            return {"status_code": "FINISHED"}
        if "permalink" == params.get("fields"):
            return {"permalink": "https://www.instagram.com/p/agenda/"}
        return MetaFalso()(url, params)

    def post(url, params):
        posts.append((url, dict(params)))
        return {"id": f"c{len(posts)}"} if url.endswith("/media") else {"id": "pub1"}

    img = {"tipo": "image/jpeg", "base64": base64.b64encode(b"\xff\xd8jpeg").decode()}
    r = ig.publicar_novo("2026-12-20-natal", "contagem", "Feliz Natal", [img, img], http=http, http_post=post,
                         espera=0, base_url="https://srv")
    assert r["novo_id"] == "pub1" and r["link"].endswith("/agenda/")
    assert posts[0][1]["image_url"].startswith("https://srv/ig-midia/") and posts[0][1]["is_carousel_item"] == "true"
    assert posts[2][1]["media_type"] == "CAROUSEL" and posts[2][1]["caption"] == "Feliz Natal"
    with pytest.raises(ig.RespostaRecusada):
        ig.publicar_novo("2026-12-20-natal", "contagem", "de novo", [img], http=http, http_post=post, espera=0,
                         base_url="https://srv")
    with pytest.raises(ig.RespostaRecusada):
        ig.publicar_novo("x", "contagem", "png", [{"tipo": "image/png", "base64": "AA=="}], base_url="https://srv")
    assert [a["chave"] for a in ig.agendados()] == ["2026-12-20-natal"]


def test_agenda_publica_um_dia_nas_duas_contas_e_marca_republicado(banco):
    import base64
    ig.coletar(MetaFalso())
    posts = []

    def http(url, params):
        if "status_code" in params.get("fields", ""):
            return {"status_code": "FINISHED"}
        if "permalink" == params.get("fields"):
            return {"permalink": "https://www.instagram.com/p/ag/"}
        return MetaFalso()(url, params)

    def post(url, params):
        posts.append((url, dict(params)))
        return {"id": f"pub{len(posts)}"}

    img = {"tipo": "image/jpeg", "base64": base64.b64encode(b"\xff\xd8jpeg").decode()}
    for conta in ("contagem", "bh"):
        ig.agenda_guardar("p1", conta, "2026-12-19", "Legenda 1", [img])
        ig.agenda_guardar("p2", conta, "2026-12-20", "Legenda 2", [img])
    assert len(ig.agenda_listar()) == 4
    r = ig.agenda_executar("2026-12-19", http=http, http_post=post, espera=0, base_url="https://srv")
    assert r["ok"] and set(r["resultados"]) == {"p1/contagem", "p1/bh"}
    assert ig.agenda_executar("2026-12-19", http=http, http_post=post, espera=0)["publicado"] is False
    for conta in ("contagem", "bh"):
        ig.agenda_guardar("p2-story1", conta, "2026-12-20", "", [img], formato="story")
    r2 = ig.agenda_executar("2026-12-20", http=http, http_post=post, espera=0, base_url="https://srv")
    assert set(r2["resultados"]) == {"p2/contagem", "p2/bh", "p2-story1/contagem", "p2-story1/bh"}
    assert any(p[1].get("media_type") == "STORIES" and "caption" not in p[1] for p in posts)
    assert len(ig.republicados("bh")) == 2
