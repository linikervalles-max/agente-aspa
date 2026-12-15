"""Radar do dia (De 12/12): eventos que podem atrapalhar um atendimento em BH ou Contagem.
Fontes gratuitas, sem chave:
- chuva forte / alagamento: avisos do INMET (apiprevmet3) + previsao do Open-Meteo (>= 30 mm no dia);
- greve de onibus/metro, falta de agua (Copasa) e de luz (Cemig): Google Noticias (RSS), ultimas 48h,
  filtradas por palavras-chave; agua/luz so contam se a noticia cita o bairro (ou a cidade, sem bairros).
Le no maximo a cada RADAR_CACHE_MIN (padrao 180) minutos, em 2o plano: a conversa nunca espera.
A Mari so comenta se o evento atinge o dia e o bairro do cliente; nunca remarca nem cancela.
AGENTE_RADAR=0 desliga."""

from __future__ import annotations

import html
import logging
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

log = logging.getLogger("radar")
BRT = timezone(timedelta(hours=-3))
IBGE = {"belo horizonte": "3106200", "contagem": "3118601"}
COORD = {"belo horizonte": (-19.9191, -43.9386), "contagem": (-19.9317, -44.0536)}
TEMPO_S = 6
BUSCAS = {
    "greve": ["greve ônibus BH", "greve metrô BH", "paralisação ônibus Belo Horizonte", "greve ônibus Contagem"],
    "agua": ["Copasa falta de água bairros BH", "Copasa interrupção abastecimento Contagem"],
    "luz": ["Cemig desligamento programado Belo Horizonte", "Cemig falta de energia Contagem bairros"],
}
CHAVES = {
    "greve": re.compile(r"greve|paralisa", re.I),
    "agua": re.compile(r"(falta|sem|interrup\w*|desabastec\w*).{0,40}(água|agua|abastecimento)|copasa", re.I),
    "luz": re.compile(r"(falta|sem|desligamento|interrup\w*).{0,40}(energia|luz)|cemig", re.I),
}
ROTULO = {"chuva": "chuva forte/alagamento", "greve": "greve de transporte", "agua": "falta de água", "luz": "falta de luz"}

_ESTADO: dict[str, Any] = {"em": 0.0, "eventos": [], "erros": {}, "lendo": False}
_TRAVA = threading.Lock()


def ligado() -> bool:
    return os.environ.get("AGENTE_RADAR", "1") == "1"


def _norm(t: str) -> str:
    return unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()


def _cidade(c: str) -> str:
    return "contagem" if "contagem" in _norm(c) else "belo horizonte"


# ----------------------------------------------------------------- fontes
def _inmet(http=httpx) -> list[dict]:
    r = http.get("https://apiprevmet3.inmet.gov.br/avisos/ativos", timeout=TEMPO_S)
    r.raise_for_status()
    dados = r.json()
    avisos = []
    for grupo in ("hoje", "futuro"):
        avisos += list((dados or {}).get(grupo) or []) if isinstance(dados, dict) else []
    out = []
    for a in avisos:
        geos = str(a.get("geocodes") or "")
        cidades = [c for c, cod in IBGE.items() if cod in geos]
        if not cidades:
            continue
        desc = str(a.get("descricao") or a.get("evento") or "aviso meteorológico")
        try:
            ini = date.fromisoformat(str(a.get("data_inicio") or a.get("inicio") or "")[:10])
            fim = date.fromisoformat(str(a.get("data_fim") or a.get("fim") or "")[:10])
        except ValueError:
            ini = fim = datetime.now(BRT).date()
        out.append({"tipo": "chuva", "titulo": f"INMET: {desc} ({a.get('severidade') or 'aviso'})",
                    "cidades": cidades, "bairros": [], "de": ini.isoformat(), "ate": fim.isoformat(),
                    "fonte": "INMET", "link": "https://alertas2.inmet.gov.br"})
    return out


def _open_meteo(http=httpx) -> list[dict]:
    out = []
    for cidade, (lat, lon) in COORD.items():
        r = http.get("https://api.open-meteo.com/v1/forecast", timeout=TEMPO_S, params={
            "latitude": lat, "longitude": lon, "timezone": "America/Sao_Paulo", "forecast_days": 3,
            "daily": "precipitation_sum"})
        r.raise_for_status()
        d = r.json().get("daily") or {}
        for dia, mm in zip(d.get("time", []), d.get("precipitation_sum", [])):
            if (mm or 0) >= float(os.environ.get("RADAR_CHUVA_MM", "30")):
                out.append({"tipo": "chuva", "titulo": f"Previsão de chuva forte ({mm:.0f} mm) — risco de alagamento",
                            "cidades": [cidade], "bairros": [], "de": dia, "ate": dia, "fonte": "Open-Meteo",
                            "link": "https://open-meteo.com"})
    return out


def _noticias(tipo: str, bairros_conhecidos: list[str], http=httpx) -> list[dict]:
    out, vistos = [], set()
    hoje = datetime.now(BRT).date()
    for q in BUSCAS[tipo]:
        r = http.get("https://news.google.com/rss/search", timeout=TEMPO_S,
                     params={"q": q + " when:5d", "hl": "pt-BR", "gl": "BR", "ceid": "BR:pt-419"})
        r.raise_for_status()
        for item in ET.fromstring(r.content).iter("item"):
            titulo = html.unescape(item.findtext("title") or "").strip()
            desc = re.sub(r"<[^>]+>", " ", html.unescape(item.findtext("description") or ""))
            texto = f"{titulo} {desc}"
            if titulo in vistos or not CHAVES[tipo].search(texto):
                continue
            try:
                pub = parsedate_to_datetime(item.findtext("pubDate") or "").astimezone(BRT)
            except Exception:
                pub = datetime.now(BRT)
            if pub.date() < hoje - timedelta(days=5):
                continue
            n = _norm(texto)
            cidades = [c for c in IBGE if c in n or (c == "belo horizonte" and re.search(r"\bbh\b", n))]
            if not cidades:
                continue
            vistos.add(titulo)
            bairros = [b for b in bairros_conhecidos if len(b) > 3 and re.search(r"\b" + re.escape(_norm(b)) + r"\b", n)]
            # data citada na noticia ("greve na segunda", "dia 14/12"), contada a partir da publicacao
            citada = _data_do_pedido(titulo, pub.date())
            de = citada or pub.date()
            ate = citada or pub.date() + timedelta(days=2)
            if ate < hoje:
                continue
            out.append({"tipo": tipo, "titulo": titulo[:200], "cidades": cidades, "bairros": bairros[:30],
                        "de": de.isoformat(), "ate": ate.isoformat(), "_pub": pub.isoformat(),
                        "_cancela": bool(CANCELADO.search(texto)),
                        "fonte": "Google Notícias", "link": item.findtext("link") or ""})
    return _sem_cancelados(out)


CANCELADO = re.compile(r"suspens|suspend|cancelad|cancela|adiad|desmarcad|encerrad|fim da greve|acordo|revogad|"
                       r"n[aã]o (vai|haver[aá]|ter[aá]) greve|volta(m)? a circular", re.I)


def _sem_cancelados(evs: list[dict]) -> list[dict]:
    """Noticia mais nova dizendo que foi suspensa/cancelada anula as anteriores da mesma cidade (ex.: greve de
    onibus de BH em 14/12/2026, suspensa em 13/12). A propria noticia de suspensao nunca vira alerta."""
    canc = [e for e in evs if e.get("_cancela")]
    out = []
    for e in evs:
        if e.get("_cancela"):
            continue
        if any(c["_pub"] >= e["_pub"] and set(c["cidades"]) & set(e["cidades"]) for c in canc):
            continue
        out.append({k: v for k, v in e.items() if not k.startswith("_")})
    return out


def _bairros_conhecidos() -> list[str]:
    nomes = []
    try:
        import csv
        with open(os.path.join(os.path.dirname(__file__), "bairros_bh_regionais.csv"), encoding="utf-8") as f:
            nomes = [r["nome"] for r in csv.DictReader(f)]
    except Exception:
        pass
    return nomes + [b.strip() for b in os.environ.get("RADAR_BAIRROS_EXTRA", "Eldorado,Riacho,Industrial,Ressaca,"
                                                     "Nacional,Petrolândia,Inconfidentes,Sede,Novo Eldorado").split(",") if b.strip()]


def atualizar(http=httpx) -> dict[str, Any]:
    """Le todas as fontes (cada uma pode falhar sozinha)."""
    eventos, erros = [], {}
    bairros = _bairros_conhecidos()
    fontes = {"INMET": lambda: _inmet(http), "Open-Meteo": lambda: _open_meteo(http),
              **{f"notícias {t}": (lambda t=t: _noticias(t, bairros, http)) for t in BUSCAS}}
    for nome, f in fontes.items():
        try:
            eventos += f()
        except Exception as e:  # noqa: BLE001
            erros[nome] = type(e).__name__
            log.warning("radar: %s indisponivel (%s)", nome, e)
    with _TRAVA:
        _ESTADO.update(em=time.time(), eventos=eventos, erros=erros, lendo=False)
    return _ESTADO


def estado(esperar: bool = False) -> dict[str, Any]:
    """Ultima leitura; se velha, dispara outra em 2o plano (ou espera, se pedido)."""
    if not ligado():
        return {"em": 0, "eventos": [], "erros": {}}
    velho = time.time() - _ESTADO["em"] > float(os.environ.get("RADAR_CACHE_MIN", "180")) * 60
    if velho and esperar:
        return atualizar()
    if velho:
        with _TRAVA:
            if _ESTADO["lendo"]:
                return _ESTADO
            _ESTADO["lendo"] = True
        threading.Thread(target=atualizar, daemon=True).start()
    return _ESTADO


# ----------------------------------------------------------------- uso
def _data_do_pedido(texto: str, hoje: date) -> date | None:
    t = _norm(texto)
    if not t:
        return None
    if "amanha" in t:
        return hoje + timedelta(days=1)
    if "hoje" in t:
        return hoje
    m = re.search(r"(\d{1,2})/(\d{1,2})", t)
    if m:
        try:
            d = date(hoje.year, int(m.group(2)), int(m.group(1)))
            return d if d >= hoje - timedelta(days=1) else date(hoje.year + 1, d.month, d.day)
        except ValueError:
            return None
    for i, nome in enumerate(["segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo"]):
        if nome in t:
            return hoje + timedelta(days=(i - hoje.weekday()) % 7 or 7)
    return None


def relevantes(pedido: dict[str, Any], eventos: list[dict] | None = None, hoje: date | None = None) -> list[dict]:
    """Eventos que atingem a data e o local do pedido."""
    hoje = hoje or datetime.now(BRT).date()
    dia = _data_do_pedido(pedido.get("data_desejada") or "", hoje)
    if not dia or dia > hoje + timedelta(days=2):
        return []  # so faz sentido para hoje, amanha e depois
    cidade = _cidade(pedido.get("cidade") or pedido.get("endereco") or "")
    bairro = _norm(pedido.get("bairro") or "")
    out = []
    for e in eventos if eventos is not None else estado()["eventos"]:
        if cidade not in e["cidades"] or not (e["de"] <= dia.isoformat() <= e["ate"]):
            continue
        if e["tipo"] in ("agua", "luz") and e["bairros"] and not (bairro and any(_norm(b) == bairro for b in e["bairros"])):
            continue
        if e["tipo"] in ("agua", "luz") and not e["bairros"]:
            continue  # sem bairro na noticia: nao da para dizer que atinge o cliente
        out.append({**e, "dia": dia.isoformat()})
    return out


PERGUNTA_RADAR = re.compile(r"greve|paralisa|chuva|temporal|alagamento|enchente|(falta|sem)\s+(de\s+)?(água|agua|luz|energia)", re.I)


def texto_consulta(cidade: str, hoje: date | None = None, eventos: list[dict] | None = None,
                   em: float | None = None) -> str:
    """Quando o CLIENTE pergunta de greve, chuva, água ou luz: o que o radar sabe para os próximos 5 dias."""
    hoje = hoje or datetime.now(BRT).date()
    st = None if eventos is not None else estado()
    eventos = eventos if eventos is not None else st["eventos"]
    em = em if em is not None else (st or {}).get("em") or 0
    c = _cidade(cidade or "") or "belo horizonte"
    achados = [e for e in eventos if c in e["cidades"] and e["ate"] >= hoje.isoformat()
               and e["de"] <= (hoje + timedelta(days=5)).isoformat()]
    quando = datetime.fromtimestamp(em, BRT).strftime("%d/%m %H:%M") if em else "agora"
    if achados:
        itens = "; ".join(f"{ROTULO[e['tipo']]} {e['de'][8:10]}/{e['de'][5:7]}" + (f" a {e['ate'][8:10]}/{e['ate'][5:7]}" if e["ate"] != e["de"] else "")
                          + f" ({e['titulo'][:90]})" for e in achados[:4])
        return ("RADAR (o cliente perguntou; notícias e avisos públicos lidos em " + quando + "): " + itens
                + ". Diga o que você viu, sem alarde, e deixe o cliente decidir se mantém a data ou prefere outro dia.")
    return ("RADAR (o cliente perguntou; notícias e avisos públicos lidos em " + quando + "): NENHUM aviso de greve, "
            "chuva forte, falta de água ou de luz para " + c.title() + " nos próximos dias. Responda que você "
            "conferiu as notícias e não encontrou aviso, que se algo mudar a equipe avisa, e pergunte se mantém a data. "
            "Nunca diga só \"não tenho essa informação\".")


def texto_para_o_modelo(evs: list[dict]) -> str:
    if not evs:
        return ""
    itens = "; ".join(f"{ROTULO[e['tipo']]} em {e['dia'][8:10]}/{e['dia'][5:7]} ({e['titulo']})" for e in evs[:3])
    return ("RADAR DO DIA (fontes públicas, podem estar incompletas): " + itens + ". AVISE o cliente UMA vez, de forma "
            "leve e sem alarde, e deixe ele decidir se segue com a data (ex.: \"Vi que há greve de ônibus marcada para "
            "segunda. Pode haver atraso da profissional. Quer manter a data?\"; \"Vi que há previsão de falta de água no "
            "Carmo na segunda. Quer manter a data?\"). Se ele mantiver, siga normalmente. Nunca remarque, cancele nem "
            "prometa nada por conta própria.")


def dia_alternativo(evs: list[dict]) -> str:
    """Proximo dia util depois do evento (para sugerir com a profissional citada), dd/mm."""
    try:
        import expediente
        d = date.fromisoformat(max(e["ate"] for e in evs)) + timedelta(days=1)
        while not expediente.dia_util(d):
            d += timedelta(days=1)
        return f"{d:%d/%m}"
    except Exception:
        return ""


def texto_profissional(evs: list[dict], profissional: str) -> str:
    """Cliente citou uma profissional: consulta UM dia alternativo dela e sugere junto (De 12/12)."""
    alt = dia_alternativo(evs) if evs and profissional else ""
    if not alt:
        return ""
    nome = profissional.split()[0]
    return (f" O cliente citou a profissional {nome}: antes de perguntar, consulte a agenda dela para {alt} "
            f"(consulta_agenda com data {alt} e a profissional) e, se ela estiver livre, sugira na MESMA pergunta: "
            f"\"Quer manter segunda ou prefere {alt}, que a {nome} também tem livre?\" (use o dia da semana). "
            f"Se ela NÃO estiver livre em {alt}, ofereça manter a data com ela OU trocar de prestadora em {alt}, usando as "
            "sugestões da consulta (outra profissional livre e compatível com o perfil do cliente, só o primeiro nome), ex.: "
            f"\"Quer manter segunda com a {nome} ou prefere {alt} com a Rosa?\". Não consulte outros dias.")


def linhas_para_atendente(evs: list[dict]) -> list[str]:
    return [f"⚠ Alerta para {e['dia'][8:10]}/{e['dia'][5:7]}: {ROTULO[e['tipo']]} — {e['titulo']} ({e['fonte']})"
            + (" · risco de atraso da profissional" if e["tipo"] == "greve" else "") for e in evs[:4]]
