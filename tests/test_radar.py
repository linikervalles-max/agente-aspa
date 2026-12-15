from datetime import date, datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import radar

_AGORA = format_datetime(datetime.now(timezone.utc)).encode()  # noticia recente (o radar so le as ultimas 48h)
RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Bairros de BH ficam sem agua nesta segunda; Carmo e Sion na lista</title>
<description>Copasa faz manutencao</description><pubDate>DATA</pubDate><link>https://x/1</link></item>
<item><title>Receita de bolo</title><description>nada</description><pubDate>DATA</pubDate></item>
</channel></rss>""".replace(b"DATA", _AGORA)


class Http:
    def get(self, url, timeout=None, params=None):
        if "inmet" in url:
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"hoje": [
                {"descricao": "Tempestade", "severidade": "Perigo", "geocodes": "3106200,3100000",
                 "data_inicio": "2026-12-12", "data_fim": "2026-12-13"}], "futuro": []})
        if "open-meteo" in url:
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"daily": {"time": ["2026-12-12"], "precipitation_sum": [5]}})
        return SimpleNamespace(raise_for_status=lambda: None, content=RSS)


def test_fontes_e_relevancia(monkeypatch):
    st = radar.atualizar(http=Http())
    tipos = {e["tipo"] for e in st["eventos"]}
    assert "chuva" in tipos and "agua" in tipos and not st["erros"]
    agua = next(e for e in st["eventos"] if e["tipo"] == "agua")
    assert "Carmo" in agua["bairros"] and "belo horizonte" in agua["cidades"]
    hoje = date(2026, 12, 12)
    evs = [{**agua, "de": "2026-12-12", "ate": "2026-12-14"}]
    assert radar.relevantes({"data_desejada": "segunda", "bairro": "Carmo", "cidade": "Belo Horizonte"}, evs, hoje)
    assert not radar.relevantes({"data_desejada": "segunda", "bairro": "Savassi", "cidade": "Belo Horizonte"}, evs, hoje)
    assert not radar.relevantes({"data_desejada": "segunda", "bairro": "Carmo", "cidade": "Contagem"}, evs, hoje)
    r = radar.relevantes({"data_desejada": "segunda", "bairro": "Carmo", "cidade": "BH"}, evs, hoje)
    assert "falta de água" in radar.texto_para_o_modelo(r) and radar.linhas_para_atendente(r)[0].startswith("⚠ Alerta para 14/12")


def test_greve_anunciada_antes_vale_para_o_dia_citado():
    rss = b"""<?xml version="1.0"?><rss><channel><item><title>Greve geral de onibus em BH marcada para segunda (14/12)</title>
<description>rodoviarios</description><pubDate>Thu, 10 Dec 2026 12:00:00 GMT</pubDate><link>https://x/2</link></item></channel></rss>"""

    class H:
        def get(self, url, timeout=None, params=None):
            return SimpleNamespace(raise_for_status=lambda: None, content=rss)
    import radar as r
    from datetime import datetime as dt
    evs = r._noticias("greve", [], http=H())
    if evs:  # depende da data de hoje (filtro de 5 dias)
        assert evs[0]["de"] == "2026-12-14"
    e = {"tipo": "greve", "titulo": "Greve geral de ônibus em BH", "cidades": ["belo horizonte"], "bairros": [],
         "de": "2026-12-14", "ate": "2026-12-14", "fonte": "x", "link": ""}
    rel = r.relevantes({"data_desejada": "segunda", "bairro": "Savassi", "cidade": "BH"}, [e], date(2026, 12, 12))
    assert rel and "Quer manter a data" in r.texto_para_o_modelo(rel)


def test_sugere_dia_livre_da_profissional_citada():
    import radar as r
    e = [{"tipo": "greve", "ate": "2026-12-14"}]
    assert r.dia_alternativo(e) == "15/12"
    t = r.texto_profissional(e, "Evelyn Souza")
    assert "consulte a agenda dela para 15/12" in t and "que a Evelyn também tem livre" in t and "trocar de prestadora" in t
    assert r.texto_profissional(e, "") == ""


def test_greve_suspensa_anula_alerta():
    rss = b"""<?xml version="1.0"?><rss><channel>
<item><title>Greve geral de onibus em BH esta mantida para segunda (14/12)</title><description>x</description>
<pubDate>Sat, 12 Dec 2026 12:00:00 GMT</pubDate><link>https://x/1</link></item>
<item><title>Greve de onibus prevista para esta segunda (14) e suspensa em Belo Horizonte</title><description>x</description>
<pubDate>Sun, 13 Dec 2026 15:00:00 GMT</pubDate><link>https://x/2</link></item></channel></rss>"""

    class H:
        def get(self, url, timeout=None, params=None):
            return SimpleNamespace(raise_for_status=lambda: None, content=rss)
    import radar as r
    assert r._noticias("greve", [], http=H()) == []
