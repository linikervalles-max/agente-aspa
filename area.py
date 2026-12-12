"""Area de atendimento: diz se um CEP e nosso, neutro ou de outra unidade.

Regras (definidas por De em 09/12/2026):
  - Contagem: a cidade inteira e nossa.
  - BH: o mapa da rede (Google My Maps, exportado em KML) traz os poligonos de cada
    unidade. Dentro do poligono da BH Centro-Sul = nosso. Dentro do poligono de
    outra unidade = de outra unidade. Fora de qualquer poligono = area neutra,
    qualquer unidade pode atender (entao nos atendemos).
  - O CEP do cliente vira coordenada (BrasilAPI v2) e passa pelo teste de ponto no
    poligono. Sem coordenada, cai na lista de bairros; sem isso, a equipe confere.

O arquivo do mapa fica em areas.kml (recorte da Grande BH do mapa oficial da rede
"Mapas - Unidades"; ou no caminho de AGENTE_AREAS_KML). Os poligonos sao
reconhecidos pelo nome (trechos separados por "|", sem diferenca de maiusculas e
acentos):
  AGENTE_AREAS_NOSSAS   -> nossos (padrao: "Centro, Belo Horizonte" e "Contagem, MG")
  AGENTE_AREAS_CONFERIR -> a equipe confere antes (padrao: "Belvedere, Belo Horizonte",
                           que inclui Belvedere, Sion, Serra e Santa Lucia: aguardando De)
"""

from __future__ import annotations

import logging
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import httpx

log = logging.getLogger("agente_aspa.area")

PASTA = Path(__file__).resolve().parent
ARQUIVO_KML = Path(os.environ.get("AGENTE_AREAS_KML", PASTA / "areas.kml"))
def _lista(var: str, padrao: str) -> list[str]:
    return [n.strip() for n in os.environ.get(var, padrao).split("|") if n.strip()]


NOMES_NOSSOS = _lista("AGENTE_AREAS_NOSSAS", "centro, belo horizonte|contagem, mg|belvedere, belo horizonte")
NOMES_CONFERIR = _lista("AGENTE_AREAS_CONFERIR", "")
TEMPO_CEP_S = float(os.environ.get("AGENTE_TEMPO_CEP_S", "3"))

# Reserva para quando o CEP nao tem coordenada (lista aprovada em 05/12/2026).
# Os quatro de BAIRROS_BH_CONFERIR ficam, no mapa da rede, na area "Belvedere".
# Bairros cruzados com o mapa da rede em 09/12/2026 (centros aproximados).
# Nossos: regional Centro-Sul inteira + regional Leste, confirmada por De (09/12/2026: "Esplanada, Sao Geraldo,
# Comiteco... incluir todos para nao dar falso negativo"). Lista de bairros: base publica da PBH por regional.
BAIRROS_BH_NOSSOS = ["floresta", "santa tereza", "sagrada familia", "anchieta", "barro preto", "belvedere", "boa viagem", "carmo", "centro", "cidade jardim", "comiteco", "coracao de jesus", "cruzeiro", "fazendinha", "funcionarios", "lourdes", "luxemburgo", "mangabeiras", "marcola", "novo sao lucas", "santa efigenia", "santa lucia", "santa rita de cassia", "santo agostinho", "santo antonio", "sao bento", "sao lucas", "sao pedro", "savassi", "serra", "sion", "vila barragem santa lucia", "vila paris", "horto", "acaba mundo", "vila fazendinha", "conjunto santa maria", "barragem santa lucia", "vila pindura saia", "aglomerado da serra", "boa vista", "casa branca", "esplanada", "vila esplanada", "granja de freitas", "horto florestal", "jardim pirineus", "jonas veiga", "nova vista", "paraiso", "pompeia", "santa ines", "sao geraldo", "vila sao geraldo", "saudade", "vera cruz", "vila boa vista", "alto vera cruz", "taquaril", "mariano de abreu", "instituto agronomico"]
# Divisa com a unidade Cidade Nova: a equipe confere.
BAIRROS_BH_CONFERIR: list[str] = []
BAIRROS_BH_UNIDADE = {
    **dict.fromkeys(["gutierrez", "buritis", "estoril", "havai", "nova suica", "barroca", "grajau",
                     "betania", "salgado filho", "jardim america"], "Buritis"),
    **dict.fromkeys(["prado", "calafate", "carlos prates"], "Prado"),
    **dict.fromkeys(["cidade nova", "colegio batista", "lagoinha", "padre eustaquio", "caicara",
                     "silveira", "uniao"], "Cidade Nova"),
    **dict.fromkeys(["pampulha", "ouro preto", "castelo", "santa amelia", "bandeirantes", "sao luiz",
                     "itapoa", "planalto"], "Pampulha"),
}
BAIRROS_BH_NEUTROS = ["barreiro", "venda nova"]

CEP_RE = re.compile(r"(?<!\d)(\d{2})\.?(\d{3})-?(\d{3})(?!\d)")

Ponto = tuple[float, float]  # (longitude, latitude), como no KML


def normalizar(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", sem_acento).strip().lower()


def achar_cep(texto: str) -> str | None:
    m = CEP_RE.search(texto or "")
    return "".join(m.groups()) if m else None


# ---------------------------------------------------------------- mapa (KML)

def _coordenadas(texto: str) -> list[Ponto]:
    pontos = []
    for trinca in (texto or "").split():
        partes = trinca.split(",")
        if len(partes) >= 2:
            pontos.append((float(partes[0]), float(partes[1])))
    return pontos


def ler_kml(conteudo: str | bytes) -> list[dict[str, Any]]:
    """Devolve [{"nome", "pasta", "aneis": [externo, *buracos]}] para cada poligono."""
    raiz = ET.fromstring(conteudo)
    ns = ""
    if raiz.tag.startswith("{"):
        ns = raiz.tag.split("}")[0] + "}"

    areas: list[dict[str, Any]] = []

    def visitar(no: ET.Element, pasta: str) -> None:
        for filho in no:
            tag = filho.tag.replace(ns, "")
            if tag in ("Folder", "Document"):
                nome = filho.findtext(f"{ns}name") or pasta
                visitar(filho, nome)
            elif tag == "Placemark":
                nome = filho.findtext(f"{ns}name") or ""
                for poligono in filho.iter(f"{ns}Polygon"):
                    externo = poligono.find(f"{ns}outerBoundaryIs/{ns}LinearRing/{ns}coordinates")
                    if externo is None:
                        continue
                    aneis = [_coordenadas(externo.text)]
                    for buraco in poligono.findall(f"{ns}innerBoundaryIs/{ns}LinearRing/{ns}coordinates"):
                        aneis.append(_coordenadas(buraco.text))
                    areas.append({"nome": nome, "pasta": pasta, "aneis": aneis})

    visitar(raiz, "")
    return areas


def _dentro_do_anel(p: Ponto, anel: list[Ponto]) -> bool:
    x, y = p
    dentro = False
    j = len(anel) - 1
    for i in range(len(anel)):
        xi, yi = anel[i]
        xj, yj = anel[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            dentro = not dentro
        j = i
    return dentro


def dentro_da_area(p: Ponto, area: dict[str, Any]) -> bool:
    externo, *buracos = area["aneis"]
    return _dentro_do_anel(p, externo) and not any(_dentro_do_anel(p, b) for b in buracos)


def _bate(area: dict[str, Any], nomes: list[str]) -> bool:
    rotulo = normalizar(area["nome"])
    return any(normalizar(n) in rotulo for n in nomes)


def e_nossa(area: dict[str, Any]) -> bool:
    return _bate(area, NOMES_NOSSOS)


@lru_cache(maxsize=1)
def areas_do_mapa() -> tuple[dict[str, Any], ...]:
    try:
        areas = ler_kml(ARQUIVO_KML.read_bytes())
        log.info("mapa carregado: %d poligonos (%d nossos)", len(areas), sum(e_nossa(a) for a in areas))
        return tuple(areas)
    except FileNotFoundError:
        log.warning("mapa de areas nao encontrado em %s; usando so a lista de bairros", ARQUIVO_KML)
        return ()


# ---------------------------------------------------------------- CEP

def _viacep(cep: str) -> dict[str, Any] | None:
    """ViaCEP: base dos Correios (bairro, cidade, rua). Sem coordenadas."""
    try:
        r = httpx.get(f"https://viacep.com.br/ws/{cep}/json/", timeout=TEMPO_CEP_S)
        d = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return None
    if not d or d.get("erro"):
        return None
    return {"cidade": d.get("localidade") or "", "uf": d.get("uf") or "",
            "bairro": d.get("bairro") or "", "rua": d.get("logradouro") or ""}


def consultar_cep(cep: str) -> dict[str, Any] | None:
    """Bairro e cidade pelos Correios (ViaCEP); coordenadas pela BrasilAPI ou OpenStreetMap."""
    correios = _viacep(cep)
    outra = _brasilapi(cep)
    if not correios and not outra:
        return None
    base = correios or outra
    fonte_ponto = "Google Maps"
    ponto = geocodificar_google(cep, base.get("rua", ""), base.get("bairro", ""), base.get("cidade", ""), base.get("uf", ""))
    if ponto is None:
        ponto, fonte_ponto = (outra or {}).get("ponto"), "BrasilAPI"
    if ponto is None and (base.get("bairro") or base.get("rua")):
        ponto = geocodificar(base.get("rua", ""), base.get("bairro", ""), base.get("cidade", ""), base.get("uf", ""))
        fonte_ponto = "OpenStreetMap"
    return {**base, "ponto": ponto, "fonte_ponto": fonte_ponto if ponto else "nenhuma",
            "fonte_bairro": "Correios" if correios else "BrasilAPI"}


def _brasilapi(cep: str) -> dict[str, Any] | None:
    """BrasilAPI v2: cidade, bairro, rua e (quando tem) coordenadas."""
    try:
        r = httpx.get(f"https://brasilapi.com.br/api/cep/v2/{cep}", timeout=TEMPO_CEP_S)
    except httpx.HTTPError:
        log.warning("CEP %s: BrasilAPI fora do ar", cep)
        return None
    if r.status_code != 200:
        return None
    dados = r.json()
    coord = ((dados.get("location") or {}).get("coordinates")) or {}
    try:
        ponto = (float(coord["longitude"]), float(coord["latitude"]))
    except (KeyError, TypeError, ValueError):
        ponto = None
    return {
        "cidade": dados.get("city") or "",
        "uf": dados.get("state") or "",
        "bairro": dados.get("neighborhood") or "",
        "rua": dados.get("street") or "",
        "ponto": ponto,
    }


GOOGLE_MAPS_KEY = os.environ.get("GOOGLE_MAPS_KEY", "")


def geocodificar_google(cep: str, rua: str, bairro: str, cidade: str, uf: str) -> Ponto | None:
    """Google Maps Geocoding (precisa de GOOGLE_MAPS_KEY no Railway). O mais preciso."""
    if not GOOGLE_MAPS_KEY:
        return None
    endereco = ", ".join(x for x in (rua, bairro, cidade, uf, cep, "Brasil") if x)
    try:
        r = httpx.get("https://maps.googleapis.com/maps/api/geocode/json", timeout=TEMPO_CEP_S,
                      params={"address": endereco, "components": f"country:BR|postal_code:{cep}",
                              "key": GOOGLE_MAPS_KEY, "language": "pt-BR"})
        dados = r.json()
    except (httpx.HTTPError, ValueError):
        log.warning("CEP %s: Google Maps fora do ar", cep)
        return None
    if dados.get("status") != "OK" or not dados.get("results"):
        log.warning("CEP %s: Google Maps respondeu %s: %s", cep, dados.get("status"), dados.get("error_message", ""))
        return None
    loc = dados["results"][0]["geometry"]["location"]
    return (float(loc["lng"]), float(loc["lat"]))


def geocodificar(rua: str, bairro: str, cidade: str, uf: str) -> Ponto | None:
    """Plano B quando o CEP vem sem coordenada: OpenStreetMap (Nominatim)."""
    if not cidade:
        return None
    for consulta in (f"{rua}, {bairro}, {cidade}, {uf}, Brasil", f"{bairro}, {cidade}, {uf}, Brasil"):
        if consulta.startswith(", "):
            continue
        try:
            r = httpx.get("https://nominatim.openstreetmap.org/search",
                          params={"q": consulta, "format": "json", "limit": 1, "countrycodes": "br"},
                          headers={"User-Agent": "agente-atendimento/1.0"}, timeout=TEMPO_CEP_S)
            itens = r.json() if r.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            return None
        if itens:
            return (float(itens[0]["lon"]), float(itens[0]["lat"]))
    return None


# ---------------------------------------------------------------- decisao

# Regional de cada bairro de BH (Prefeitura). Usado quando o bairro nao esta nas listas acima.
REGIONAIS_NOSSAS = {"centro-sul", "leste"}
REGIONAIS_NEUTRAS = {"barreiro", "venda nova"}
UNIDADES_PROVAVEIS = {"noroeste": "Prado ou Pampulha", "oeste": "Buritis ou Prado", "pampulha": "Pampulha",
                      "norte": "Pampulha ou Cidade Nova", "nordeste": "Cidade Nova"}


def _carregar_regionais() -> dict[str, str]:
    import csv
    arq = Path(__file__).with_name("bairros_bh_regionais.csv")
    try:
        with arq.open(encoding="utf-8") as f:
            return {normalizar(l["nome"]): l["regional"] for l in csv.DictReader(f)}
    except OSError:
        return {}


REGIONAL_DO_BAIRRO = _carregar_regionais()


def classificar_endereco(cidade: str, bairro: str, ponto: Ponto | None,
                         areas: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> dict[str, str]:
    """resultado: nossa | neutra | outra_unidade | conferir"""
    c = normalizar(cidade)
    b = normalizar(bairro)
    if c == "contagem":
        return {"resultado": "nossa", "unidade": "Contagem", "motivo": "Contagem é toda nossa"}

    if c == "belo horizonte":
        if b in BAIRROS_BH_UNIDADE:
            return {"resultado": "outra_unidade", "unidade": f"Maria Brasileira {BAIRROS_BH_UNIDADE[b]}",
                    "motivo": f"bairro {bairro} é da unidade {BAIRROS_BH_UNIDADE[b]}"}
        if b in BAIRROS_BH_NEUTROS:
            return {"resultado": "neutra", "unidade": "BH Centro-Sul", "motivo": f"bairro {bairro} sem unidade"}
        if b in BAIRROS_BH_CONFERIR:
            return {"resultado": "conferir", "unidade": "", "motivo": f"bairro {bairro}: a equipe confere"}
        if b in BAIRROS_BH_NOSSOS:
            return {"resultado": "nossa", "unidade": "BH Centro-Sul", "motivo": f"bairro {bairro} está na lista"}
        regional = normalizar(REGIONAL_DO_BAIRRO.get(b, ""))
        if regional in REGIONAIS_NOSSAS:
            return {"resultado": "nossa", "unidade": "BH Centro-Sul", "motivo": f"bairro {bairro}, regional {regional}"}
        if regional in REGIONAIS_NEUTRAS:
            return {"resultado": "neutra", "unidade": "BH Centro-Sul", "motivo": f"bairro {bairro}, regional {regional} sem unidade"}
        if regional in UNIDADES_PROVAVEIS:
            # Regional de outras unidades: o mapa diz qual; se o mapa nao fechar, a equipe confere (nunca "atendemos").
            if ponto and areas:
                dentro = [a for a in areas if dentro_da_area(ponto, a)]
                if dentro and not any(e_nossa(a) for a in dentro):
                    nome = dentro[0]["nome"].strip().replace(", Belo Horizonte, MG", "").replace(", Belo Horizonte", "")
                    return {"resultado": "outra_unidade", "unidade": f"Maria Brasileira {nome}",
                            "motivo": f"bairro {bairro}, regional {regional}, dentro da área de {dentro[0]['nome'].strip()}"}
            unidade = UNIDADES_PROVAVEIS[regional]
            return {"resultado": "outra_unidade", "unidade": f"Maria Brasileira {unidade}",
                    "motivo": f"bairro {bairro}, regional {regional}, atendida pela unidade {unidade} (não é área nossa)"}


    if ponto and areas:
        dentro = [a for a in areas if dentro_da_area(ponto, a)]
        for area in dentro:  # se houver sobreposicao, a nossa vence
            if e_nossa(area):
                unidade = "Contagem" if "contagem" in normalizar(area["nome"]) else "BH Centro-Sul"
                return {"resultado": "nossa", "unidade": unidade, "motivo": f"dentro do mapa: {area['nome'].strip()}"}
        for area in dentro:
            if _bate(area, NOMES_CONFERIR):
                return {"resultado": "conferir", "unidade": "", "motivo": f"área {area['nome'].strip()}: a equipe confere"}
        if dentro:
            nome = dentro[0]["nome"].strip().replace(", Belo Horizonte, MG", "").replace(", Belo Horizonte", "")
            return {"resultado": "outra_unidade", "unidade": f"Maria Brasileira {nome}",
                    "motivo": f"dentro da área de outra unidade: {dentro[0]['nome'].strip()}"}
        if c == "belo horizonte":
            return {"resultado": "neutra", "unidade": "BH Centro-Sul", "motivo": "fora de qualquer área demarcada"}

    return {"resultado": "conferir", "unidade": "", "motivo": "não deu para confirmar pelo CEP; a equipe confere"}


def distancia_km(p: Ponto, area: dict[str, Any]) -> float:
    """Distancia aproximada (km) do ponto ate a borda da area; 0 se estiver dentro."""
    import math
    if dentro_da_area(p, area):
        return 0.0
    lat0 = math.radians(p[1])
    kx, ky = 111.32 * math.cos(lat0), 110.57

    def xy(q: Ponto) -> tuple[float, float]:
        return ((q[0] - p[0]) * kx, (q[1] - p[1]) * ky)

    melhor = float("inf")
    anel = area["aneis"][0]
    for a, b in zip(anel, anel[1:] + anel[:1]):
        (ax, ay), (bx, by) = xy(a), xy(b)
        dx, dy = bx - ax, by - ay
        t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / (dx * dx + dy * dy)))
        melhor = min(melhor, math.hypot(ax + t * dx, ay + t * dy))
    return round(melhor, 1)


LIMITE_KM = float(os.environ.get("AGENTE_LIMITE_KM", "0"))  # 0 = so informa a distancia; >0 = aceita "conferir" ate essa distancia


def distancia_da_nossa_area(ponto: Ponto | None, areas) -> float | None:
    nossas = [a for a in (areas or ()) if e_nossa(a)]
    if not ponto or not nossas:
        return None
    return min(distancia_km(ponto, a) for a in nossas)


def cidade_pela_faixa(cep: str) -> str:
    """Cidade pela faixa de CEP dos Correios, sem consultar nada (reserva se as consultas falharem)."""
    try:
        n = int(cep)
    except ValueError:
        return ""
    if 32000000 <= n <= 32399999:
        return "Contagem"
    if 30000000 <= n <= 31999999:
        return "Belo Horizonte"
    return ""


def verificar_cep(cep: str, consultar: Callable[[str], dict[str, Any] | None] = consultar_cep) -> dict[str, Any]:
    info = consultar(cep)
    if not info:  # tenta de novo uma vez (consulta pode falhar por lentidao)
        info = consultar(cep)
    if not info:
        cidade = cidade_pela_faixa(cep)
        if cidade == "Contagem":
            return {"cep": cep, "cidade": "Contagem", "bairro": "", "rua": "", "resultado": "nossa",
                    "unidade": "Contagem", "motivo": "CEP de Contagem pela faixa dos Correios (rua não consultada: peça rua, número e bairro)"}
        if cidade:
            return {"cep": cep, "cidade": cidade, "bairro": "", "rua": "", "resultado": "conferir", "unidade": "",
                    "motivo": "CEP de Belo Horizonte, mas não deu para ver o bairro agora: pergunte o bairro e a rua"}
        return {"cep": cep, "resultado": "conferir", "unidade": "",
                "motivo": "não consegui consultar este CEP: pergunte rua, bairro e cidade"}
    decisao = classificar_endereco(info["cidade"], info["bairro"], info["ponto"], areas_do_mapa())
    if decisao.get("resultado") != "nossa":
        km = distancia_da_nossa_area(info["ponto"], areas_do_mapa())
        if km is not None:
            decisao["distancia_da_nossa_area_km"] = km
            if decisao["resultado"] == "conferir" and LIMITE_KM and km <= LIMITE_KM:
                decisao.update(resultado="neutra", unidade="BH Centro-Sul",
                               motivo=decisao["motivo"] + f"; a {km} km da nossa área (limite {LIMITE_KM} km)")
    return {"cep": cep, "cidade": info["cidade"], "bairro": info["bairro"], "rua": info["rua"],
            "localizacao_no_mapa": info.get("fonte_ponto", "nenhuma"), **decisao}
