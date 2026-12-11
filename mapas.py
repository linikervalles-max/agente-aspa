"""Google Maps (Routes API): rotas de onibus para a profissional e transito ate o endereco do cliente.

Usa a mesma GOOGLE_MAPS_KEY da geocodificacao. Sem chave, devolve "" e o agente segue sem mapa.
"""

from __future__ import annotations

import logging
import os

import httpx

log = logging.getLogger("mapas")
URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
TEMPO_S = float(os.environ.get("AGENTE_TEMPO_MAPAS_S", "5"))
# Ponto de partida para medir o transito quando nao se sabe de onde a profissional vem.
REFERENCIA = {"contagem": "Praça Silviano Brandão, Centro, Contagem, MG",
              "belo horizonte": "Praça Sete de Setembro, Centro, Belo Horizonte, MG"}


def _chave() -> str:
    return os.environ.get("GOOGLE_MAPS_KEY", "")


def _minutos(duracao: str) -> int:
    try:
        return round(int(str(duracao).rstrip("s")) / 60)
    except ValueError:
        return 0


def _post(corpo: dict, campos: str) -> dict:
    r = httpx.post(URL, json=corpo, timeout=TEMPO_S, headers={
        "X-Goog-Api-Key": _chave(), "X-Goog-FieldMask": campos, "Content-Type": "application/json"})
    r.raise_for_status()
    return r.json()


def rota_onibus(origem: str, destino: str, post=_post) -> str:
    corpo = {"origin": {"address": origem}, "destination": {"address": destino}, "travelMode": "TRANSIT",
             "languageCode": "pt-BR", "regionCode": "BR", "computeAlternativeRoutes": False}
    campos = ("routes.duration,routes.legs.steps.travelMode,routes.legs.steps.staticDuration,"
              "routes.legs.steps.transitDetails.transitLine.nameShort,routes.legs.steps.transitDetails.transitLine.name,"
              "routes.legs.steps.transitDetails.headsign,routes.legs.steps.transitDetails.stopDetails.departureStop.name,"
              "routes.legs.steps.transitDetails.stopDetails.arrivalStop.name,routes.legs.steps.transitDetails.stopCount")
    dados = post(corpo, campos)
    rotas = dados.get("routes") or []
    if not rotas:
        return "Google Maps não achou rota de transporte público entre esses endereços."
    partes, andando = [], 0
    for perna in rotas[0].get("legs", []):
        for passo in perna.get("steps", []):
            if passo.get("travelMode") == "TRANSIT":
                if andando:
                    partes.append(f"andar ~{andando} min")
                    andando = 0
                t = passo.get("transitDetails") or {}
                linha = (t.get("transitLine") or {})
                nome = linha.get("nameShort") or linha.get("name") or "ônibus"
                p = t.get("stopDetails") or {}
                partes.append(f"pegar {nome} (sentido {t.get('headsign', '')}) no ponto "
                              f"{(p.get('departureStop') or {}).get('name', '')} e descer em "
                              f"{(p.get('arrivalStop') or {}).get('name', '')}")
            else:
                andando += _minutos(passo.get("staticDuration", "0s"))
    if andando:
        partes.append(f"andar ~{andando} min até o local")
    return f"Rota de ônibus (~{_minutos(rotas[0].get('duration', '0s'))} min): " + "; ".join(partes)


def transito(destino: str, cidade: str = "", origem: str = "", post=_post) -> str:
    origem = origem or REFERENCIA["contagem" if "contagem" in (cidade or "").lower() else "belo horizonte"]
    corpo = {"origin": {"address": origem}, "destination": {"address": destino}, "travelMode": "DRIVE",
             "routingPreference": "TRAFFIC_AWARE", "languageCode": "pt-BR"}
    dados = post(corpo, "routes.duration,routes.staticDuration")
    rotas = dados.get("routes") or []
    if not rotas:
        return ""
    agora, normal = _minutos(rotas[0].get("duration", "0s")), _minutos(rotas[0].get("staticDuration", "0s"))
    if normal and agora >= normal * 1.3 and agora - normal >= 8:
        nivel = "trânsito intenso agora"
    elif normal and agora > normal * 1.1:
        nivel = "trânsito um pouco acima do normal"
    else:
        nivel = "trânsito normal"
    return f"Até o endereço: {nivel} ({agora} min agora; {normal} min sem trânsito)."


def consultar(pedido: dict, cidade: str = "") -> str:
    """pedido = {"tipo": "rota_onibus"|"transito", "origem": str, "destino": str}"""
    if not _chave():
        return ""
    tipo = (pedido or {}).get("tipo") or ""
    try:
        if tipo == "rota_onibus" and pedido.get("origem") and pedido.get("destino"):
            return rota_onibus(pedido["origem"], pedido["destino"])
        if tipo == "transito" and pedido.get("destino"):
            return transito(pedido["destino"], cidade, pedido.get("origem") or "")
    except Exception:
        log.warning("Google Maps (%s) indisponivel", tipo)
    return ""


# ------------------------------------------------------------ uso da equipe (pagina /rota)

def _reais(valor: dict) -> str:
    try:
        total = int(valor.get("units") or 0) + int(valor.get("nanos") or 0) / 1e9
        return f"R$ {total:.2f}".replace(".", ",")
    except (TypeError, ValueError):
        return ""


def resumo_rota(origem: str, destino: str, post=_post) -> dict:
    """Para a equipe: onibus (tempo, tarifa, linhas) e carro com transito agora, com previsao de chegada."""
    import time as _t
    if not _chave():
        return {"erro": "Google Maps desligado (sem GOOGLE_MAPS_KEY)."}
    saida: dict = {"origem": origem, "destino": destino}
    agora = _t.time()
    try:
        bus = post({"origin": {"address": origem}, "destination": {"address": destino}, "travelMode": "TRANSIT",
                    "languageCode": "pt-BR", "regionCode": "BR"},
                   "routes.duration,routes.travelAdvisory.transitFare,routes.distanceMeters")
        r = (bus.get("routes") or [{}])[0]
        if r:
            m = _minutos(r.get("duration", "0s"))
            saida["onibus_min"] = m
            saida["onibus_tarifa"] = _reais((r.get("travelAdvisory") or {}).get("transitFare") or {})
            saida["onibus_chegada"] = _t.strftime("%H:%M", _t.gmtime(agora - 3 * 3600 + m * 60))
            saida["onibus_rota"] = rota_onibus(origem, destino, post)
    except Exception:  # noqa: BLE001
        saida["onibus_erro"] = "sem rota de ônibus agora"
    try:
        carro = post({"origin": {"address": origem}, "destination": {"address": destino}, "travelMode": "DRIVE",
                      "routingPreference": "TRAFFIC_AWARE", "languageCode": "pt-BR"},
                     "routes.duration,routes.staticDuration,routes.distanceMeters")
        r = (carro.get("routes") or [{}])[0]
        if r:
            m = _minutos(r.get("duration", "0s"))
            saida["carro_min"] = m
            saida["carro_sem_transito_min"] = _minutos(r.get("staticDuration", "0s"))
            saida["distancia_km"] = round((r.get("distanceMeters") or 0) / 1000, 1)
            saida["carro_chegada"] = _t.strftime("%H:%M", _t.gmtime(agora - 3 * 3600 + m * 60))
    except Exception:  # noqa: BLE001
        saida["carro_erro"] = "sem rota de carro agora"
    return saida


# ------------------------------------------------- preparado para o Conexao (profissional mais perto)

MATRIZ_URL = "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix"


def ordenar_por_tempo(origens: list[tuple[str, str]], destino: str, modo: str = "TRANSIT", post=None) -> list[dict]:
    """origens = [(id_interno, endereco)]. Devolve [{id, minutos}] do mais perto ao mais longe.
    Uso interno da equipe/agente: nunca mostrar nome ou endereco da profissional ao cliente."""
    if not _chave() or not origens:
        return []
    corpo = {"origins": [{"waypoint": {"address": e}} for _, e in origens[:25]],
             "destinations": [{"waypoint": {"address": destino}}], "travelMode": modo}
    if post is None:
        r = httpx.post(MATRIZ_URL, json=corpo, timeout=TEMPO_S * 2, headers={
            "X-Goog-Api-Key": _chave(), "X-Goog-FieldMask": "originIndex,duration,condition",
            "Content-Type": "application/json"})
        r.raise_for_status()
        itens = r.json()
    else:
        itens = post(corpo)
    saida = [{"id": origens[i["originIndex"]][0], "minutos": _minutos(i.get("duration", "0s"))}
             for i in itens if i.get("condition") == "ROUTE_EXISTS" and "originIndex" in i]
    return sorted(saida, key=lambda x: x["minutos"])
