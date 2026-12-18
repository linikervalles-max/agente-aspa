"""Fase 2 do leitor: copia do Conexao para o Postgres (SO LEITURA no Conexao).

Duas rotinas:
- AGENDA (de hora em hora): atendimentos de hoje
  ate +30 dias das abas Programados (status 6), Previstos (1) e Pendentes (2).
- CADASTRO (toda madrugada, 3h): profissionais (disponibilidade, ausencias, preferencia,
  habilidades, observacoes) e clientes (telefones, perfil e locais de atendimento).

Tudo aqui recebe uma funcao `get(caminho, params) -> (status, corpo)` que so faz GET na API
do Conexao (conexao.api_get). As funcoes de transformacao sao puras, para testar sem rede.

O que NUNCA e gravado: CPF/CNPJ, e-mail, RG, nascimento, dados bancarios/Pix, telefone e
CSAT da profissional, remuneracao, alergias (dado de saude), coordenadas.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable

_BRT = timezone(timedelta(hours=-3))  # horarios mostrados a pessoas: Brasilia (UTC-3)

log = logging.getLogger("leitor.sync")

Get = Callable[[str, dict], tuple[int, Any]]
API = "api/business_unit"

ABAS = {6: "programados", 1: "previstos", 2: "pendentes"}
DIAS = {"sun": "dom", "mon": "seg", "tue": "ter", "wed": "qua", "thu": "qui", "fri": "sex", "sat": "sab"}


class SessaoCaiu(RuntimeError):
    """A API respondeu 401/403: precisa entrar de novo."""


class FalhaLeitura(RuntimeError):
    pass


# ------------------------------------------------------------------ utilidades
def digitos(valor: Any) -> str:
    return re.sub(r"\D", "", str(valor or ""))


def telefones_de(*valores: Any) -> list[str]:
    """Junta telefones (strings, listas ou objetos) em digitos, sem repetir. Ignora o que nao parece telefone."""
    achados: list[str] = []

    def andar(v: Any) -> None:
        if isinstance(v, dict):
            for x in v.values():
                andar(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                andar(x)
        elif v is not None:
            d = digitos(v)
            if 8 <= len(d) <= 13 and d not in achados:
                achados.append(d)

    for v in valores:
        andar(v)
    return achados


def final_tel(tel: str) -> str:
    """Ultimos 8 digitos: casa 31 99999-8888, 5531999998888 e 999998888."""
    return digitos(tel)[-8:]


def dados(corpo: Any) -> list[dict]:
    """Lista de itens de uma resposta: lista direta, {"data": [...]}, {"data": {"x": [...]}} ou {"x": [...]}."""
    if isinstance(corpo, list):
        return [x for x in corpo if isinstance(x, dict)]
    if isinstance(corpo, dict):
        for chave in ("data", "items", "results"):
            if isinstance(corpo.get(chave), list):
                return [x for x in corpo[chave] if isinstance(x, dict)]
        if isinstance(corpo.get("data"), dict):
            achado = dados({k: v for k, v in corpo["data"].items() if isinstance(v, list)})
            if achado:
                return achado
        for chave, valor in corpo.items():
            if chave not in ("meta", "links", "included", "errors") and isinstance(valor, list) \
                    and any(isinstance(x, dict) for x in valor):
                return [x for x in valor if isinstance(x, dict)]
    return []


PROGRESSO: dict[str, Any] = {}  # passo atual, para a pagina /evolucao (so contagens)


def progresso(etapa: str, feitos: int | None = None, total: int | None = None) -> None:
    PROGRESSO.update({"etapa": etapa, "feitos": feitos, "total": total, "desde": time.time()}
                     if PROGRESSO.get("etapa") != etapa else {"feitos": feitos, "total": total or PROGRESSO.get("total")})


FORMATOS: dict[str, Any] = {}  # ultima "cara" de cada lista (so chaves e tamanhos), para diagnostico


def _cara(corpo: Any) -> Any:
    if isinstance(corpo, list):
        return f"lista({len(corpo)})"
    if isinstance(corpo, dict):
        return {k: (_cara(v) if k in ("data", "meta", "page") else
                    f"lista({len(v)})" if isinstance(v, list) else type(v).__name__) for k, v in corpo.items()}
    return type(corpo).__name__


def objeto(corpo: Any) -> dict:
    if isinstance(corpo, dict) and isinstance(corpo.get("data"), dict):
        return corpo["data"]
    return corpo if isinstance(corpo, dict) else {}


def achatar_ficha(corpo: Any) -> dict:
    """providers/{id} vem como {"provider": {...}, "business_unit_provider": {...}, "meta": {...}}.
    Junta provider e business_unit_provider no primeiro nivel (provider primeiro; o outro so preenche o que falta)
    e acrescenta cada subcampo com o caminho ("business_unit_provider.considerations"), ate 3 niveis."""
    obj = objeto(corpo)
    blocos = [obj.get(k) for k in ("provider", "business_unit_provider") if isinstance(obj.get(k), dict)]
    if not blocos:
        blocos = [obj]
    plano: dict = {}
    for b in blocos:
        for k, v in b.items():
            if plano.get(k) in (None, "", [], {}):
                plano[k] = v

    def descer(prefixo: str, d: dict, nivel: int) -> None:
        for k, v in d.items():
            caminho = f"{prefixo}.{k}" if prefixo else k
            if prefixo:
                plano.setdefault(caminho, v)
            if isinstance(v, dict) and nivel < 3:
                descer(caminho, v, nivel + 1)

    descer("", {k: v for k, v in obj.items() if k != "meta"}, 0)
    return plano


def _textos(ficha: dict, trecho: str, preferido: str) -> Any:
    """Todos os valores nao vazios de campos cujo nome contem `trecho` (o campo preferido primeiro), sem repetir."""
    vistos, saida = set(), []
    chaves = [preferido] + [k for k in ficha if trecho in k.lower().rsplit(".", 1)[-1] and k != preferido]
    for k in chaves:
        v = ficha.get(k)
        if v in (None, "", [], {}) or isinstance(v, dict):
            continue
        chave = json.dumps(v, ensure_ascii=False, default=str).strip().lower()
        if chave not in vistos:
            vistos.add(chave)
            saida.append(v)
    if not saida:
        return None
    return saida[0] if len(saida) == 1 else " | ".join(_texto(v) or "" for v in saida)


def nome_de(v: Any) -> str | None:
    if isinstance(v, dict):
        return v.get("name") or v.get("nome")
    return str(v) if v not in (None, "") else None


def dia(v: Any) -> str | None:
    s = str(v or "")[:10]
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else None


def _chamar(get: Get, caminho: str, params: dict | None = None) -> Any:
    status, corpo = get(caminho, params or {})
    if status in (401, 403):
        raise SessaoCaiu(f"{status} em {caminho.split('?')[0]}")
    if status >= 400:
        raise FalhaLeitura(f"{status} em " + re.sub(r"/\d+", "/{id}", caminho))
    return corpo


def paginas(get: Get, caminho: str, params: dict, tamanho: int = 50, maximo: int = 400,
            pausa: float = 0.0, entre: Callable[[], None] | None = None) -> Iterable[dict]:
    """Percorre page[number] ate acabar (pelo meta.page ou por pagina incompleta)."""
    for n in range(1, maximo + 1):
        corpo = _chamar(get, caminho, {**params, "page[size]": str(tamanho), "page[number]": str(n)})
        itens = dados(corpo)
        if n == 1:
            try:
                PROGRESSO["total"] = int(corpo["meta"]["page"]["count"])
            except Exception:
                pass
            FORMATOS[caminho.rsplit("/", 1)[-1] + "".join(f"[{v}]" for k, v in params.items() if k == "filter[status]")] = _cara(corpo)
        yield from itens
        meta = (corpo.get("meta") or {}).get("page") if isinstance(corpo, dict) else None
        if isinstance(meta, dict) and meta.get("last") not in (None, ""):
            try:
                if n >= int(meta["last"]):
                    return
            except (TypeError, ValueError):
                pass
        elif len(itens) < tamanho:
            return
        if not itens:
            return
        if entre:
            entre()
        if pausa:
            time.sleep(pausa)


# ------------------------------------------------------------------ transformacoes (puras)
def linha_agenda(os_: dict, status_aba: int) -> dict | None:
    if not os_.get("id"):
        return None
    cli = os_.get("client") or {}
    profs = []
    for p in os_.get("providers") or []:
        prov = p.get("provider") or {}
        profs.append({"id": p.get("provider_id") or prov.get("id"), "nome": prov.get("name"),
                      "confirmacao": p.get("confirmation_status")})
    turnos = [{"id": t.get("id"), "nome": t.get("name")} for t in os_.get("shifts") or [] if isinstance(t, dict)]
    return {
        "os_id": int(os_["id"]),
        "codigo": str(os_.get("code") or ""),
        "data": dia(os_.get("date_attendance") or os_.get("attendance_date")),
        # start_time = hora de inicio; "hour" no Conexao e a DURACAO em horas (4, 6, 8...)
        "hora": str(os_.get("start_time") or "")[:5] or None,
        "duracao_h": os_.get("hour"),
        "inicio": str(os_.get("start_time") or "")[:8] or None,
        "turnos": [t["nome"] for t in turnos if t["nome"]],
        "status": os_.get("status"),
        "aba": ABAS.get(status_aba, str(status_aba)),
        "status_pagamento": None if os_.get("payment_status") is None else str(os_.get("payment_status")),
        "cliente_id": cli.get("id") or os_.get("client_id"),
        "cliente_nome": cli.get("name"),
        "cliente_telefones": telefones_de(cli.get("phone1")),
        "servico": nome_de(os_.get("service")),
        "endereco_id": os_.get("address_id"),
        "area_id": os_.get("zone_id"),
        "qtd_profissionais": os_.get("quantity_provider"),
        "profissionais": profs,
        "_turnos": turnos,
    }


def disponibilidade(lista: Any) -> dict[str, list]:
    """provider_availability [{sun: [ids], mon: [...]}] -> {"dom": [ids], "seg": [...]} (uniao)."""
    if isinstance(lista, dict):
        lista = [lista.get("availabilities", lista)]
    saida: dict[str, list] = {v: [] for v in DIAS.values()}
    for item in lista or []:
        if not isinstance(item, dict):
            continue
        for en, pt in DIAS.items():
            for t in item.get(en) or []:
                t = t.get("id") if isinstance(t, dict) else t
                if t is not None and t not in saida[pt]:
                    saida[pt].append(t)
    return saida


def ausencias(lista: Any, hoje: date) -> list[dict]:
    saida = []
    for a in lista or []:
        if not isinstance(a, dict) or a.get("active") is False:
            continue
        fim = dia(a.get("date_end")) or dia(a.get("date_start"))
        if fim and fim < hoje.isoformat():
            continue
        turno = a.get("shift")
        saida.append({"inicio": dia(a.get("date_start")), "fim": fim,
                      "turno": turno.get("id") if isinstance(turno, dict) else turno})
    return saida


def linha_profissional(semana: dict, lista: dict | None, ficha: dict | None, hoje: date) -> dict:
    lista, ficha = lista or {}, ficha or {}
    pref = ficha.get("service_preference")
    habilidades = []
    for s in (ficha.get("skills") or lista.get("skills") or []):
        n = nome_de(s.get("skill") if isinstance(s, dict) and "skill" in s else s)
        if n and n not in habilidades:
            habilidades.append(n)
    vinculos = lista.get("business_unit_providers") or []
    status = next((nome_de(v.get("status")) for v in vinculos if isinstance(v, dict) and v.get("status")), None)
    if pref is None:  # nome do campo pode variar: procura qualquer "preference" na ficha
        pref = next((v for k, v in ficha.items() if "prefer" in k.lower() and v not in (None, "", [])), None)
    if isinstance(pref, list) and pref:
        pref = pref[0]
    consid = _textos(ficha, "consider", "considerations")
    observ = _textos(ficha, "observ", "professional_observations")
    return {
        "id": int(semana.get("id") or lista.get("id") or ficha.get("id")),
        "nome": semana.get("name") or lista.get("name") or ficha.get("name"),
        "status": status,
        "ativo": None if status is None else status.strip().lower().startswith("ativ"),
        "cidade": nome_de(lista.get("city") or ficha.get("city")),
        "bairro": lista.get("address_district") or ficha.get("address_district"),
        "preferencia": nome_de(pref) if isinstance(pref, dict) else (pref if isinstance(pref, str) else next(
            (v for k, v in ficha.items() if "prefer" in k.lower() and isinstance(v, str) and v.strip()), None)),
        "preferencia_id": (pref.get("id") if isinstance(pref, dict) else (None if isinstance(pref, str) else pref)) if pref is not None
                          else semana.get("service_preference"),
        "fumante": semana.get("smoker") if semana.get("smoker") is not None else ficha.get("smoker"),
        "medo_animais": _texto(semana.get("pets_fears") or ficha.get("pets_fears")),
        "habilidades": habilidades,
        "contratacao": nome_de(lista.get("contract_type")) or (None if semana.get("contract_type") is None
                                                              else str(semana.get("contract_type"))),
        "disponibilidade": disponibilidade(semana.get("provider_availability")),
        "ausencias": ausencias(semana.get("provider_absence"), hoje),
        "observacoes": _texto(observ),
        "consideracoes": _texto(consid),
    }


_CAMPO_SENSIVEL = re.compile(r"cpf|rg\b|email|mail|phone|fone|tel|bank|banc|pix|birth|nasc|salar|remuner|pay|"
                             r"document|address|endere|zip|cep|allerg|alerg|depend|password|token", re.I)
_CAMPO_UTIL = re.compile(r"prefer|consider|observ|service|smok|pets|skill|habil|status|contract", re.I)


def campos_da_ficha(ficha: dict) -> dict:
    """Para a pagina de teste: nome de cada campo e, so nos campos uteis e nao sensiveis, um trecho do valor."""
    out = {}
    for k, v in (ficha or {}).items():
        if isinstance(v, dict):
            continue  # os subcampos ja aparecem com o caminho
        if _CAMPO_SENSIVEL.search(k) or not _CAMPO_UTIL.search(k):
            out[k] = type(v).__name__
        else:
            out[k] = json.dumps(v, ensure_ascii=False, default=str)[:200]
    return out


def _texto(v: Any) -> str | None:
    if v in (None, "", [], {}):
        return None
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)[:2000]
    return str(v)[:2000]


def local(e: dict) -> dict:
    return {
        "id": e.get("id"),
        "principal": bool(e.get("main")),
        "endereco": e.get("address"),
        "numero": e.get("address_number"),
        "complemento": e.get("complement") or e.get("address_complement"),
        "bairro": e.get("address_district"),
        "cidade": nome_de(e.get("city")),
        "area_id": (e.get("zone") or {}).get("id") if isinstance(e.get("zone"), dict) else e.get("zone_id"),
        "area": nome_de(e.get("zone")),
        "fora_area": e.get("out_of_area"),
        "tipo": nome_de(e.get("type")),
        "subtipo": nome_de(e.get("subtype")),
        "tamanho_m2": e.get("property_size"),
        "quartos": e.get("number_of_bedrooms"),
        "banheiros": e.get("number_of_bathrooms"),
        "salas": e.get("number_of_rooms"),
        "cozinhas": e.get("number_of_kitchens"),
    }


def linha_cliente(c: dict, enderecos: list[dict] | None) -> dict:
    tipo = c.get("type")
    return {
        "id": int(c["id"]),
        "nome": c.get("name"),
        "tipo": nome_de(tipo) if isinstance(tipo, dict) else (None if tipo is None else str(tipo)),
        "razao_social": c.get("corporate_name"),
        "telefones": telefones_de(c.get("phone1"), c.get("phone2"), c.get("extra_phones")),
        "aceita_fumante": c.get("accepts_smoker_provider"),
        "animais": _texto(c.get("pets")),
        "status": nome_de(c.get("status")),
        "locais": [local(e) for e in (enderecos or []) if isinstance(e, dict)],
        "alterado": None if c.get("updated_at") in (None, "") else str(c.get("updated_at")),
    }


def enderecos_de(corpo: Any) -> list[dict]:
    if isinstance(corpo, dict) and isinstance(corpo.get("addresses"), list):
        return corpo["addresses"]
    obj = objeto(corpo)
    if isinstance(obj.get("addresses"), list):
        return obj["addresses"]
    return dados(corpo)


# ------------------------------------------------------------------ coleta (so GET)
def coletar_agenda(get: Get, hoje: date, dias: int = 30, entre: Callable[[], None] | None = None,
                   max_paginas: int = 400) -> tuple[list[dict], dict]:
    linhas: dict[int, dict] = {}
    turnos: dict = {}
    fim = hoje + timedelta(days=dias)
    for status in ABAS:
        progresso(f"agenda: aba {ABAS[status]}", len(linhas))
        params = {"filter[start_date]": hoje.isoformat(), "filter[end_date]": fim.isoformat(),
                  "filter[status]": str(status), "sort": "attendance_date"}
        for os_ in paginas(get, f"{API}/order_services", params, entre=entre, maximo=max_paginas):
            l = linha_agenda(os_, status)
            if not l:
                continue
            for t in l.pop("_turnos"):
                if t.get("id") is not None and t.get("nome"):
                    turnos[t["id"]] = t["nome"]
            linhas.setdefault(l["os_id"], l)
    return list(linhas.values()), turnos


def coletar_profissionais(get: Get, hoje: date, pausa: float = 0.2,
                          entre: Callable[[], None] | None = None) -> list[dict]:
    progresso("profissionais: disponibilidade da semana")
    semana = dados(_chamar(get, f"{API}/weekly_schedule"))
    lista = {int(p["id"]): p for p in paginas(get, f"{API}/providers", {}, entre=entre) if p.get("id")}
    ids = {int(s["id"]) for s in semana if s.get("id")} | set(lista)
    por_id = {int(s["id"]): s for s in semana if s.get("id")}
    saida = []
    progresso("profissionais: fichas", 0, len(ids))
    for pid in sorted(ids):
        progresso("profissionais: fichas", len(saida), len(ids))
        ficha = achatar_ficha(_chamar(get, f"{API}/providers/{pid}"))
        if pid not in por_id:  # sem grade na weekly_schedule: le a disponibilidade da ficha
            disp = _chamar(get, f"{API}/providers/availabilities/{pid}")
            por_id[pid] = {"id": pid, "provider_availability": disponibilidade_bruta(disp)}
        saida.append(linha_profissional(por_id[pid], lista.get(pid), ficha, hoje))
        if entre:
            entre()
        if pausa:
            time.sleep(pausa)
    return saida


def disponibilidade_bruta(corpo: Any) -> list:
    obj = objeto(corpo)
    a = obj.get("availabilities", obj)
    return [a] if isinstance(a, dict) else []


def coletar_clientes(get: Get, pausa: float = 0.15, maximo: int = 8000,
                     entre: Callable[[], None] | None = None) -> list[dict]:
    saida = []
    progresso("clientes", 0)
    for c in paginas(get, f"{API}/clients", {}, entre=entre):
        progresso("clientes", len(saida))
        if not c.get("id"):
            continue
        end = enderecos_de(_chamar(get, f"{API}/clients/{int(c['id'])}/addresses"))
        saida.append(linha_cliente(c, end))
        if entre:
            entre()
        if pausa:
            time.sleep(pausa)
        if len(saida) >= maximo:
            log.warning("limite de %d clientes atingido", maximo)
            break
    return saida


def atualizar_clientes(get: Get, conhecidos: dict[int, str | None], gravar: Callable[[list[dict]], None],
                       max_pedidos: int = 1500, entre: Callable[[], None] | None = None) -> dict:
    """Atualizacao semanal: percorre a lista de clientes e so busca os enderecos de quem e novo ou mudou
    (updated_at diferente). Para em `max_pedidos` enderecos; o resto fica para a semana seguinte."""
    cont = {"lista": 0, "novos": 0, "alterados": 0, "sem_mudanca": 0, "parcial": False}
    lote: list[dict] = []
    for c in paginas(get, f"{API}/clients", {}, entre=entre):
        if not c.get("id"):
            continue
        cont["lista"] += 1
        cid = int(c["id"])
        alterado = None if c.get("updated_at") in (None, "") else str(c.get("updated_at"))
        if cid in conhecidos and (alterado is None or conhecidos[cid] == alterado):
            cont["sem_mudanca"] += 1
            continue
        if cont["novos"] + cont["alterados"] >= max_pedidos:
            cont["parcial"] = True
            break
        cont["alterados" if cid in conhecidos else "novos"] += 1
        lote.append(linha_cliente(c, enderecos_de(_chamar(get, f"{API}/clients/{cid}/addresses"))))
        if len(lote) >= 50:
            gravar(lote)
            lote = []
        if entre:
            entre()
    if lote:
        gravar(lote)
    return cont


def buscar_cliente_por_telefone(get: Get, telefone: str) -> list[dict]:
    """Consulta pontual (cliente novo do dia). So aceita quem tem telefone que termina igual."""
    d = digitos(telefone)
    if len(d) < 8:
        return []
    alvo = d[-8:]
    tentativas = []
    for t in (d[2:] if d.startswith("55") and len(d) >= 12 else d, d[-9:], d[-8:]):
        if t not in tentativas:
            tentativas.append(t)
    for t in tentativas:
        corpo = _chamar(get, f"{API}/clients", {"filter[phone]": t, "page[size]": "10", "page[number]": "1"})
        achados = [c for c in dados(corpo) if c.get("id") and any(
            final_tel(x) == alvo for x in telefones_de(c.get("phone1"), c.get("phone2"), c.get("extra_phones")))]
        if achados:
            return [linha_cliente(c, enderecos_de(_chamar(get, f"{API}/clients/{int(c['id'])}/addresses")))
                    for c in achados[:3]]
    return []


_DIAS_SEMANA_PT = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]


def historico_do_cliente(get: Get, cliente_id: int, hoje: date, dias: int = 365) -> dict | None:
    """Atendimentos passados de UM cliente (1 consulta, ate 50 itens) resumidos em preferencias.
    None = o Conexao nao filtrou pelo cliente (nao arrisca usar dado de outro cliente)."""
    corpo = _chamar(get, f"{API}/order_services", {
        "filter[client_id]": str(int(cliente_id)), "filter[start_date]": (hoje - timedelta(days=dias)).isoformat(),
        "filter[end_date]": (hoje - timedelta(days=1)).isoformat(), "page[size]": "50", "page[number]": "1"})
    itens = dados(corpo)
    if any(int((o.get("client") or {}).get("id") or o.get("client_id") or 0) != int(cliente_id) for o in itens):
        return None
    linhas = [l for l in (linha_agenda(o, 0) for o in itens) if l and l.get("data")]
    linhas.sort(key=lambda l: l["data"])
    if not linhas:
        return {"atendimentos": 0}

    def mais_comum(valores: list) -> str | None:
        valores = [v for v in valores if v not in (None, "")]
        if not valores:
            return None
        cont: dict = {}
        for v in valores:
            cont[v] = cont.get(v, 0) + 1
        return max(cont, key=lambda k: (cont[k], -valores.index(k)))

    profs = [((p.get("nome") or "").split() or [""])[0].capitalize() for l in linhas for p in l["profissionais"]]
    return {
        "atendimentos": len(linhas),
        "ultimo": linhas[-1]["data"],
        "turno": mais_comum(["/".join(l["turnos"]) for l in linhas]),
        "dia_semana": mais_comum([_DIAS_SEMANA_PT[date.fromisoformat(l["data"]).weekday()] for l in linhas]),
        "duracao_h": mais_comum([str(l.get("duracao_h")) if l.get("duracao_h") else None for l in linhas]),
        "servico": mais_comum([l.get("servico") for l in linhas]),
        "profissional": mais_comum(profs),
        "ultima_profissional": next((n for n in reversed([((p.get("nome") or "").split() or [""])[0].capitalize()
                                                          for p in linhas[-1]["profissionais"]]) if n), None),
    }


# ------------------------------------------------------------------ banco
CRIAR = """
CREATE TABLE IF NOT EXISTS conexao_agenda (
    os_id BIGINT PRIMARY KEY, codigo TEXT, data DATE, hora TEXT, inicio TEXT, turnos TEXT[],
    status INT, aba TEXT, status_pagamento TEXT, cliente_id BIGINT, cliente_nome TEXT,
    cliente_telefones TEXT[], cliente_finais TEXT[], servico TEXT, endereco_id BIGINT, area_id BIGINT,
    qtd_profissionais INT, profissionais JSONB, atualizado TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conexao_agenda_data ON conexao_agenda (data);
ALTER TABLE conexao_agenda ADD COLUMN IF NOT EXISTS duracao_h TEXT;
CREATE TABLE IF NOT EXISTS conexao_dias (data DATE PRIMARY KEY, lido_em TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS conexao_agenda_finais ON conexao_agenda USING GIN (cliente_finais);
CREATE TABLE IF NOT EXISTS conexao_profissionais (
    id BIGINT PRIMARY KEY, nome TEXT, status TEXT, ativo BOOLEAN, cidade TEXT, bairro TEXT,
    preferencia TEXT, preferencia_id TEXT, fumante BOOLEAN, medo_animais TEXT, habilidades TEXT[],
    contratacao TEXT, disponibilidade JSONB, ausencias JSONB, observacoes TEXT, consideracoes TEXT,
    atualizado TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS conexao_clientes (
    id BIGINT PRIMARY KEY, nome TEXT, tipo TEXT, razao_social TEXT, telefones TEXT[], finais TEXT[],
    aceita_fumante BOOLEAN, animais TEXT, status TEXT, locais JSONB,
    atualizado TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conexao_clientes_finais ON conexao_clientes USING GIN (finais);
ALTER TABLE conexao_profissionais ADD COLUMN IF NOT EXISTS ficha_em TIMESTAMPTZ;
ALTER TABLE conexao_clientes ADD COLUMN IF NOT EXISTS historico JSONB;
ALTER TABLE conexao_clientes ADD COLUMN IF NOT EXISTS historico_em TIMESTAMPTZ;
ALTER TABLE conexao_clientes ADD COLUMN IF NOT EXISTS conexao_alterado TEXT;
CREATE TABLE IF NOT EXISTS conexao_turnos (id TEXT PRIMARY KEY, nome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conexao_execucoes (
    id BIGSERIAL PRIMARY KEY, tipo TEXT NOT NULL, inicio TIMESTAMPTZ NOT NULL, fim TIMESTAMPTZ NOT NULL DEFAULT now(),
    ok BOOLEAN NOT NULL, erro TEXT, contagens JSONB
);
CREATE INDEX IF NOT EXISTS conexao_execucoes_tipo ON conexao_execucoes (tipo, fim DESC);
"""


def _b(v: Any) -> bool | None:
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("true", "sim", "s", "1", "yes"):
        return True
    if s in ("false", "nao", "não", "n", "0", "no"):
        return False
    return None


class Banco:
    def __init__(self, url: str):
        self.url = url

    def _con(self):
        import psycopg
        return psycopg.connect(self.url, connect_timeout=10)

    def criar(self) -> None:
        with self._con() as con:
            con.execute(CRIAR)

    def gravar_agenda(self, linhas: list[dict], turnos: dict, hoje: date, dias: int) -> None:
        """Substitui a janela hoje..hoje+dias inteira (o que saiu do Conexao some daqui)."""
        fim = hoje + timedelta(days=dias)
        with self._con() as con, con.transaction():
            con.execute("DELETE FROM conexao_agenda WHERE data IS NULL OR data >= %s", (hoje,))
            con.execute("DELETE FROM conexao_agenda WHERE data < %s", (hoje - timedelta(days=2),))
            validas = [l for l in linhas if l["data"] and hoje.isoformat() <= l["data"] <= fim.isoformat()]
            self._inserir_agenda(validas, turnos, con)

    def _inserir_agenda(self, linhas: list[dict], turnos: dict, con=None) -> None:
        if con is None:
            with self._con() as c, c.transaction():
                return self._inserir_agenda(linhas, turnos, c)
        if True:
            for l in linhas:
                con.execute(
                    """INSERT INTO conexao_agenda (os_id, codigo, data, hora, inicio, turnos, status, aba,
                       status_pagamento, cliente_id, cliente_nome, cliente_telefones, cliente_finais, servico,
                       endereco_id, area_id, qtd_profissionais, profissionais, duracao_h)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                       ON CONFLICT (os_id) DO UPDATE SET codigo=EXCLUDED.codigo, data=EXCLUDED.data,
                       hora=EXCLUDED.hora, inicio=EXCLUDED.inicio, turnos=EXCLUDED.turnos, status=EXCLUDED.status,
                       aba=EXCLUDED.aba, status_pagamento=EXCLUDED.status_pagamento, cliente_id=EXCLUDED.cliente_id,
                       cliente_nome=EXCLUDED.cliente_nome, cliente_telefones=EXCLUDED.cliente_telefones,
                       cliente_finais=EXCLUDED.cliente_finais, servico=EXCLUDED.servico,
                       endereco_id=EXCLUDED.endereco_id, area_id=EXCLUDED.area_id,
                       qtd_profissionais=EXCLUDED.qtd_profissionais, profissionais=EXCLUDED.profissionais,
                       duracao_h=EXCLUDED.duracao_h, atualizado=now()""",
                    (l["os_id"], l["codigo"], l["data"], l["hora"], l["inicio"], l["turnos"],
                     _int(l["status"]), l["aba"], l["status_pagamento"], _int(l["cliente_id"]), l["cliente_nome"],
                     l["cliente_telefones"], [final_tel(t) for t in l["cliente_telefones"]], l["servico"],
                     _int(l["endereco_id"]), _int(l["area_id"]), _int(l["qtd_profissionais"]),
                     json.dumps(l["profissionais"], ensure_ascii=False),
                     None if l.get("duracao_h") is None else str(l["duracao_h"])))
            for tid, nome in turnos.items():
                con.execute("INSERT INTO conexao_turnos (id, nome) VALUES (%s, %s) "
                            "ON CONFLICT (id) DO UPDATE SET nome = EXCLUDED.nome", (str(tid), nome))

    def gravar_dia(self, linhas: list[dict], turnos: dict, dia: date) -> None:
        """Substitui so os atendimentos de um dia (teste/consulta pontual)."""
        with self._con() as con, con.transaction():
            con.execute("DELETE FROM conexao_agenda WHERE data = %s", (dia,))
            self._inserir_agenda(linhas, turnos, con)
            con.execute("INSERT INTO conexao_dias (data) VALUES (%s) ON CONFLICT (data) DO UPDATE SET lido_em = now()",
                        (dia,))

    def atualizar_disponibilidade(self, semana: list[dict], hoje: date) -> int:
        """1 consulta (weekly_schedule) atualiza grade semanal, folgas e fumante de todas as profissionais."""
        n = 0
        with self._con() as con, con.transaction():
            for sem in semana:
                if not sem.get("id"):
                    continue
                r = con.execute(
                    """INSERT INTO conexao_profissionais (id, nome, fumante, disponibilidade, ausencias)
                       VALUES (%s,%s,%s,%s::jsonb,%s::jsonb)
                       ON CONFLICT (id) DO UPDATE SET nome=EXCLUDED.nome, fumante=EXCLUDED.fumante,
                       disponibilidade=EXCLUDED.disponibilidade, ausencias=EXCLUDED.ausencias, atualizado=now()""",
                    (int(sem["id"]), sem.get("name"), _b(sem.get("smoker")),
                     json.dumps(disponibilidade(sem.get("provider_availability"))),
                     json.dumps(ausencias(sem.get("provider_absence"), hoje))))
                n += r.rowcount
        return n

    def gravar_profissionais(self, linhas: list[dict]) -> None:
        with self._con() as con, con.transaction():
            ids = []
            for p in linhas:
                ids.append(p["id"])
                con.execute(
                    """INSERT INTO conexao_profissionais (id, nome, status, ativo, cidade, bairro, preferencia,
                       preferencia_id, fumante, medo_animais, habilidades, contratacao, disponibilidade, ausencias,
                       observacoes, consideracoes, ficha_em)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,now())
                       ON CONFLICT (id) DO UPDATE SET nome=EXCLUDED.nome, status=EXCLUDED.status, ativo=EXCLUDED.ativo,
                       cidade=EXCLUDED.cidade, bairro=EXCLUDED.bairro, preferencia=EXCLUDED.preferencia,
                       preferencia_id=EXCLUDED.preferencia_id, fumante=EXCLUDED.fumante,
                       medo_animais=EXCLUDED.medo_animais, habilidades=EXCLUDED.habilidades,
                       contratacao=EXCLUDED.contratacao, disponibilidade=EXCLUDED.disponibilidade,
                       ausencias=EXCLUDED.ausencias, observacoes=EXCLUDED.observacoes,
                       consideracoes=EXCLUDED.consideracoes, ficha_em=EXCLUDED.ficha_em, atualizado=now()""",
                    (p["id"], p["nome"], p["status"], p["ativo"], p["cidade"], p["bairro"], p["preferencia"],
                     None if p["preferencia_id"] is None else str(p["preferencia_id"]), _b(p["fumante"]),
                     p["medo_animais"], p["habilidades"], p["contratacao"],
                     json.dumps(p["disponibilidade"]), json.dumps(p["ausencias"]), p["observacoes"], p["consideracoes"]))
            if ids:
                con.execute("DELETE FROM conexao_profissionais WHERE NOT (id = ANY(%s))", (ids,))

    def gravar_clientes(self, linhas: list[dict], completo: bool) -> None:
        """completo=True (carga da madrugada): apaga quem nao veio. False: so acrescenta/atualiza."""
        with self._con() as con, con.transaction():
            ids = []
            for c in linhas:
                ids.append(c["id"])
                con.execute(
                    """INSERT INTO conexao_clientes (id, nome, tipo, razao_social, telefones, finais, aceita_fumante,
                       animais, status, locais, conexao_alterado) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                       ON CONFLICT (id) DO UPDATE SET nome=EXCLUDED.nome, tipo=EXCLUDED.tipo,
                       razao_social=EXCLUDED.razao_social, telefones=EXCLUDED.telefones, finais=EXCLUDED.finais,
                       aceita_fumante=EXCLUDED.aceita_fumante, animais=EXCLUDED.animais, status=EXCLUDED.status,
                       locais=EXCLUDED.locais,
                       conexao_alterado=COALESCE(EXCLUDED.conexao_alterado, conexao_clientes.conexao_alterado),
                       atualizado=now()""",
                    (c["id"], c["nome"], c["tipo"], c["razao_social"], c["telefones"],
                     [final_tel(t) for t in c["telefones"]], _b(c["aceita_fumante"]), c["animais"], c["status"],
                     json.dumps(c["locais"], ensure_ascii=False), c.get("alterado")))
            if completo and ids:
                con.execute("DELETE FROM conexao_clientes WHERE NOT (id = ANY(%s))", (ids,))

    def clientes_conhecidos(self) -> dict[int, str | None]:
        """id -> "updated_at" do Conexao na ultima leitura (para a atualizacao semanal ler so o que mudou)."""
        with self._con() as con:
            return {int(r[0]): r[1] for r in con.execute("SELECT id, conexao_alterado FROM conexao_clientes").fetchall()}

    def gravar_ficha(self, p: dict) -> None:
        """Ficha de UMA profissional (consulta pontual): so os campos da ficha, sem mexer na grade semanal."""
        with self._con() as con:
            con.execute(
                """UPDATE conexao_profissionais SET preferencia = COALESCE(%s, preferencia),
                   preferencia_id = COALESCE(%s, preferencia_id), medo_animais = COALESCE(%s, medo_animais),
                   habilidades = CASE WHEN %s THEN %s ELSE habilidades END,
                   observacoes = %s, consideracoes = %s, ficha_em = now() WHERE id = %s""",
                (p.get("preferencia"), None if p.get("preferencia_id") is None else str(p["preferencia_id"]),
                 p.get("medo_animais"), bool(p.get("habilidades")), p.get("habilidades") or [],
                 p.get("observacoes"), p.get("consideracoes"), int(p["id"])))

    def gravar_historico(self, cliente_id: int, resumo: dict) -> None:
        with self._con() as con:
            con.execute("UPDATE conexao_clientes SET historico = %s::jsonb, historico_em = now() WHERE id = %s",
                        (json.dumps(resumo, ensure_ascii=False), int(cliente_id)))

    def registrar(self, tipo: str, inicio: datetime, ok: bool, erro: str = "", contagens: dict | None = None) -> None:
        with self._con() as con:
            con.execute("INSERT INTO conexao_execucoes (tipo, inicio, ok, erro, contagens) VALUES (%s,%s,%s,%s,%s::jsonb)",
                        (tipo, inicio, ok, erro[:600] or None, json.dumps(contagens or {})))
            con.execute("DELETE FROM conexao_execucoes WHERE fim < now() - interval '30 days'")

    def ultima_ok(self, tipo: str) -> datetime | None:
        with self._con() as con:
            r = con.execute("SELECT max(fim) FROM conexao_execucoes WHERE tipo = %s AND ok AND (tipo <> 'cadastro' "
                            "OR COALESCE((contagens->>'profissionais')::int, 0) > 0)", (tipo,)).fetchone()
        return r[0] if r else None

    def falhas_login_recentes(self, horas: int = 24) -> tuple[int, datetime | None, bool]:
        """Falhas de login seguidas mais recentes (ultimas `horas`) e quando foi a ultima."""
        with self._con() as con:
            linhas = con.execute("SELECT ok, erro, fim FROM conexao_execucoes WHERE fim > now() - %s * interval '1 hour' "
                                 "ORDER BY fim DESC LIMIT 10", (horas,)).fetchall()
        n = 0
        for ok, erro, _ in linhas:
            if ok or not (erro or "").startswith("LoginFalhou"):
                break
            n += 1
        return n, (linhas[0][2] if n else None), bool(n and "login 401" in (linhas[0][1] or ""))

    def situacao(self) -> dict:
        """Para a pagina /resumo: so contagens e horarios (nenhum dado pessoal)."""
        with self._con() as con:
            out = {}
            for t in ("conexao_agenda", "conexao_profissionais", "conexao_clientes", "conexao_turnos"):
                out[t] = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            out["execucoes"] = [
                {"tipo": r[0], "fim": r[1].astimezone(_BRT).isoformat(timespec="seconds"), "ok": r[2], "erro": r[3], "contagens": r[4]}
                for r in con.execute("SELECT tipo, fim, ok, erro, contagens FROM conexao_execucoes "
                                     "ORDER BY fim DESC LIMIT 12").fetchall()]
            out["turnos"] = dict(con.execute("SELECT id, nome FROM conexao_turnos ORDER BY id").fetchall())
        return out


def _int(v: Any) -> int | None:
    try:
        return None if v in (None, "") else int(v)
    except (TypeError, ValueError):
        return None
