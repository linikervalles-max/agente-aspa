"""O agente le a copia do Conexao que o leitor grava no Postgres (nunca o Conexao direto).

- dados_do_telefone(phone): cadastro do cliente e atendimentos marcados deste telefone.
- vagas(data, turnos, perfil): pre-checagem de vaga (disponibilidade semanal - folgas -
  atendimentos marcados - perfil incompativel). Nunca reserva e nunca devolve nomes.
- consultar_leitor(phone): cliente novo do dia, pede ao leitor uma consulta pontual (ate 8 s).

Desliga com AGENTE_CONEXAO=0. Agenda: ver agenda_fresca (7h-20h: 90 min; de noite: a ultima do dia).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any

log = logging.getLogger("agente.conexao")
BRT = timezone(timedelta(hours=-3))
DIAS_SEMANA = ["seg", "ter", "qua", "qui", "sex", "sab", "dom"]
NOMES_DIA = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]

_cache: dict[str, tuple[float, Any]] = {}
_tabelas_ok: dict[str, float] = {}


def ligado() -> bool:
    return bool(os.environ.get("DATABASE_URL")) and os.environ.get("AGENTE_CONEXAO", "1") != "0"


def _con():
    import psycopg
    return psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3)


def _sem_acento(t: Any) -> str:
    t = unicodedata.normalize("NFD", str(t or "").lower())
    return "".join(c for c in t if unicodedata.category(c) != "Mn").strip()


def final_tel(t: Any) -> str:
    return re.sub(r"\D", "", str(t or ""))[-8:]


def max_minutos() -> int:
    try:
        return int(os.environ.get("AGENTE_CONEXAO_MAX_MIN", "90"))
    except ValueError:
        return 90


def _tem_tabelas(con) -> bool:
    if time.time() - _tabelas_ok.get("t", 0) < 600:
        return True
    r = con.execute("SELECT to_regclass('conexao_agenda') IS NOT NULL AND to_regclass('conexao_clientes') "
                    "IS NOT NULL AND to_regclass('conexao_execucoes') IS NOT NULL").fetchone()
    if r and r[0]:
        _tabelas_ok["t"] = time.time()
        return True
    return False


def _ultima_agenda(con) -> datetime | None:
    r = con.execute("SELECT max(fim) FROM conexao_execucoes WHERE tipo = 'agenda' AND ok").fetchone()
    return r[0] if r else None


def agenda_fresca(ultima: datetime | None, agora: datetime | None = None) -> bool:
    """A agenda atualiza de hora em hora das 7h as 20h (Brasilia). Dentro desse horario vale por
    AGENTE_CONEXAO_MAX_MIN (90) min; de noite vale a ultima atualizacao do fim do dia (depois das 18h30)."""
    if not ultima:
        return False
    agora = (agora or datetime.now(timezone.utc)).astimezone(BRT)
    if 7 <= agora.hour < 20:
        # entre 7h e 8h30 a primeira leitura do dia pode nao ter rodado: vale a do fim da noite anterior
        if agora.hour < 8 or (agora.hour == 8 and agora.minute < 30):
            fechou = (agora - timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
            return ultima >= fechou - timedelta(minutes=max_minutos()) or agora - ultima <= timedelta(minutes=max_minutos())
        return agora - ultima <= timedelta(minutes=max_minutos())
    fechou = agora.replace(hour=20, minute=0, second=0, microsecond=0)
    if agora.hour < 7:
        fechou -= timedelta(days=1)
    return ultima >= fechou - timedelta(minutes=max_minutos())


# ------------------------------------------------------------------ cliente e agenda do telefone
def dados_do_telefone(phone: str, cache_s: int = 300) -> dict | None:
    """None = desligado/sem tabelas/erro. Senao {clientes, agendamentos, agenda_em, agenda_fresca}."""
    final = final_tel(phone)
    if not ligado() or len(final) < 8:
        return None
    agora = time.time()
    if final in _cache and agora - _cache[final][0] < cache_s:
        return _cache[final][1]
    try:
        with _con() as con:
            if not _tem_tabelas(con):
                return None
            clientes = [
                {"id": r[0], "nome": r[1], "tipo": r[2], "razao_social": r[3], "aceita_fumante": r[4],
                 "animais": r[5], "locais": r[6] or [], "historico": r[7], "historico_em": r[8]}
                for r in con.execute("SELECT id, nome, tipo, razao_social, aceita_fumante, animais, locais, "
                                     + ("historico, historico_em " if _tem_historico(con) else "NULL, NULL ") +
                                     "FROM conexao_clientes WHERE %s = ANY(finais) ORDER BY atualizado DESC LIMIT 3",
                                     (final,)).fetchall()]
            hoje = datetime.now(BRT).date()
            agendamentos = [
                {"data": r[0], "hora": r[1], "turnos": r[2] or [], "aba": r[3], "servico": r[4],
                 "endereco_id": r[5], "cliente_id": r[6], "lido_em": r[7]}
                for r in con.execute("SELECT a.data, a.hora, a.turnos, a.aba, a.servico, a.endereco_id, a.cliente_id, "
                                     "COALESCE(d.lido_em, a.atualizado) FROM conexao_agenda a "
                                     "LEFT JOIN conexao_dias d ON d.data = a.data "
                                     "WHERE %s = ANY(a.cliente_finais) AND a.data >= %s "
                                     "ORDER BY a.data, a.hora LIMIT 6", (final, hoje)).fetchall()]
            ultima = min((a["lido_em"] for a in agendamentos if a["lido_em"]), default=None)
    except Exception:
        log.exception("conexao: falha ao ler as tabelas")
        return None
    saida = {"clientes": clientes, "agendamentos": agendamentos,
             "agenda_em": ultima, "agenda_fresca": bool(agendamentos) and agenda_fresca(ultima)}
    if clientes:  # cliente nao achado: le de novo na proxima mensagem (o leitor pode ter acabado de gravar)
        _cache[final] = (agora, saida)
    return saida


def _tem_historico(con) -> bool:
    return bool(con.execute("SELECT 1 FROM information_schema.columns WHERE table_name = 'conexao_clientes' "
                            "AND column_name = 'historico'").fetchone())


def precisa_historico(dados: dict | None, dias: int = 7) -> bool:
    """Cliente sem historico lido (ou lido ha mais de `dias`): vale 1 consulta ao leitor nesta conversa."""
    if os.environ.get("AGENTE_HISTORICO", "1") == "0":
        return False
    clientes = (dados or {}).get("clientes") or []
    if not clientes:
        return True
    em = clientes[0].get("historico_em")
    return not em or datetime.now(timezone.utc) - em > timedelta(days=dias)


def esquecer_cache(phone: str) -> None:
    _cache.pop(final_tel(phone), None)


def _descrever_historico(h: dict | None) -> str:
    if not h or not h.get("atendimentos"):
        return ""
    partes = []
    if h.get("servico"):
        partes.append(f"serviço {h['servico']}")
    if h.get("duracao_h"):
        partes.append(f"diária de {h['duracao_h']}h")
    if h.get("turno"):
        partes.append(f"turno {h['turno']}")
    if h.get("dia_semana"):
        partes.append(f"mais às {h['dia_semana']}s" if not h["dia_semana"].endswith("o") else f"mais aos {h['dia_semana']}s")
    if h.get("profissional"):
        partes.append(f"profissional mais frequente: {h['profissional']}")
    try:
        ult = _data_br(h["ultimo"]) if h.get("ultimo") else ""
    except ValueError:
        ult = ""
    return (f" Histórico de atendimentos do cadastro: {h['atendimentos']} no último ano" + (f" (último {ult})" if ult else "")
            + ("; costuma: " + ", ".join(partes) if partes else "") + ". Use para SUGERIR (ex.: \"Quer como das outras "
            "vezes, diária de 6h à tarde?\"), sem listar o histórico. Da profissional, só o primeiro nome, e só para "
            "sugerir (consulte a agenda dela antes de dizer que está livre).")


def esquecer(phone: str) -> None:
    _cache.pop(final_tel(phone), None)


_TIPOS_RUA = r"(rua|r\.|avenida|av\.?|alameda|al\.|travessa|tv\.|praca|praça|rodovia|estrada|beco|via)"


def rua_anonimizada(rua: Any) -> str:
    """Regra do De (10/12): dado sensivel ao cliente sempre anonimizado. "Rua Pernambuco" -> "Rua Per***"."""
    texto = str(rua or "").strip()
    if not texto:
        return ""
    m = re.match(_TIPOS_RUA + r"\s+(.*)", texto, re.I)
    tipo, nome = (m.group(1), m.group(2)) if m else ("", texto)
    nome = re.sub(r"[\d,].*$", "", nome).strip()  # nunca numero
    mascarado = (nome[:3] + "***") if len(nome) > 3 else "***"
    return f"{tipo} {mascarado}".strip()


def _local_curto(l: dict) -> str:
    """Rua anonimizada e bairro, sem numero nem complemento (para conferir de forma parcial)."""
    partes = [rua_anonimizada(l.get("endereco")), l.get("bairro"), l.get("cidade")]
    texto = ", ".join(p for p in partes if p)
    extra = " / ".join(str(x) for x in (l.get("tipo"), l.get("subtipo")) if x)
    if l.get("tamanho_m2"):
        extra += f" {l['tamanho_m2']} m²"
    return texto + (f" ({extra.strip()})" if extra.strip() else "")


def _data_br(d: Any) -> str:
    if isinstance(d, str):
        d = date.fromisoformat(d[:10])
    return f"{NOMES_DIA[d.weekday()]} {d:%d/%m}"


def descrever(dados: dict) -> str:
    """Texto para o estado do modelo. Sem nome nem telefone de profissional."""
    partes = []
    clientes = dados.get("clientes") or []
    locais_por_id: dict = {}
    if clientes:
        itens = []
        for c in clientes:
            locais = c.get("locais") or []
            for l in locais:
                locais_por_id[l.get("id")] = l
            nome = c.get("nome") or "?"
            if c.get("razao_social") and c.get("razao_social") != nome:
                nome += f" ({c['razao_social']})"
            itens.append(f"{nome}, tipo {c.get('tipo') or '?'}; locais: " +
                         ("; ".join(f"L{i}) {_local_curto(l)}" for i, l in enumerate(locais, 1)) or "nenhum"))
        partes.append("Cadastro deste telefone no nosso sistema: " + " | ".join(itens) + "."
                      + _descrever_historico(clientes[0].get("historico")))
    else:
        partes.append("Este telefone não está no nosso cadastro (cliente novo): colete os dados normalmente.")
    ags = dados.get("agendamentos") or []
    if ags:
        linhas = []
        for a in ags:
            l = locais_por_id.get(a.get("endereco_id")) or {}
            onde = ", ".join(x for x in (rua_anonimizada(l.get("endereco")), l.get("bairro")) if x)
            txt = f"{_data_br(a['data'])}"
            if a.get("turnos"):
                txt += " " + "/".join(a["turnos"])
            if a.get("hora"):
                txt += f" às {str(a['hora'])[:5]}"
            if a.get("servico"):
                txt += f", {a['servico']}"
            if onde:
                txt += f", em {onde}"
            if a.get("aba") == "pendentes":
                txt += ", PAGAMENTO PENDENTE"
            linhas.append(txt)
        partes.append("Atendimentos marcados deste telefone: " + "; ".join(linhas) + ".")
    else:
        # modo pontual: a agenda so e lida dia a dia, entao "nao achei" nao quer dizer "nao tem"
        partes.append("Atendimentos marcados deste telefone: não consultados. Se o cliente perguntar de um "
                      "atendimento marcado, não confirme nem negue: diga que confirma e use destino \"humano\".")
    if ags and not dados.get("agenda_fresca"):
        em = dados.get("agenda_em")
        quando = f" (última atualização {em.astimezone(BRT):%d/%m %H:%M})" if em else ""
        partes.append("ATENÇÃO: a agenda está desatualizada" + quando +
                      ": não confirme horário como certo; diga que confirma com a equipe e use destino \"humano\" se o cliente precisar da certeza.")
    return " ".join(partes)


# ------------------------------------------------------------------ vagas
def tipo_cliente(*textos: Any) -> str:
    t = _sem_acento(" ".join(str(x) for x in textos if x))
    if re.search(r"empres|comerc|escritori|clinic|loja|consultori|hospital|condomin|galpao|industr|\bpj\b|juridic", t):
        return "empresa"
    if re.search(r"casa|apart|resid|\bap\b|\bpf\b|fisic|moradia|lar\b", t):
        return "residencial"
    return ""


def preferencia(nome: Any) -> str:
    t = _sem_acento(nome)
    if not t:
        return ""
    if re.search(r"ambos|todos|qualquer|indiferente|tanto", t):
        return "ambos"
    if re.search(r"comerc|empres", t):
        return "empresa"
    if re.search(r"resid", t):
        return "residencial"
    return ""


def _nome_turno(n: Any) -> str:
    t = _sem_acento(n)
    for chave in ("manha", "tarde", "noite", "madrugada"):
        if t.startswith(chave):
            return chave
    return t


_CLAUSULAS = [
    (r"\b(somente|so|apenas|exclusivamente)\s+(em\s+|para\s+|de\s+)?(empresa|empresas|empresarial|comercial)", "tipo", "empresa"),
    (r"\b(somente|so|apenas|exclusivamente)\s+(em\s+|para\s+|de\s+)?(residencia|residencias|residencial|casa|casas)", "tipo", "residencial"),
    (r"\b(somente|so|apenas)\s+(de\s+|pela\s+|a\s+)?manha", "turnos", {"tarde", "noite"}),
    (r"\b(somente|so|apenas)\s+(de\s+|pela\s+|a\s+)?tarde", "turnos", {"manha", "noite"}),
    (r"\bnao\s+(faz\s+|realiza\s+)?(passa|passadoria|passar)", "sem_passar", True),
]


def restricoes(texto: str | None) -> dict:
    """Le as Consideracoes e as Observacoes da ficha (uso interno, nunca vai ao cliente). Regras conhecidas:
    somente empresa/residencia, so manha/tarde, "ate as 14h" (sem tarde), nao passa.
    "desconhecido" = sobrou texto que nao bate com nenhuma regra (a equipe confere ao fechar)."""
    r: dict = {"tipo": None, "sem_turnos": set(), "sem_passar": False, "desconhecido": False, "limite_hora": None}
    t = _sem_acento(texto or "").strip()
    if not t:
        return r
    for parte in re.split(r"[,.;\n]+|\s+e\s+(?=atende|so|somente|nao|apenas)", t):
        parte = parte.strip()
        if not parte:
            continue
        entendeu = False
        for padrao, campo, valor in _CLAUSULAS:
            if re.search(padrao, parte):
                entendeu = True
                if campo == "turnos":
                    r["sem_turnos"] |= valor
                else:
                    r[campo] = valor
        m = re.search(r"\bate\s+(as\s+)?(\d{1,2})\s*(h|hs|horas|:\d\d)?\b", parte)
        if m:
            entendeu = True
            hora = int(m.group(2))
            if hora < 22:
                # limite de termino: o atendimento (inicio do turno + horas contratadas) nao pode passar disso
                r["limite_hora"] = min(hora, r.get("limite_hora") or 24)
                r["sem_turnos"] |= {"noite"}
        if not entendeu:
            r["desconhecido"] = True
    return r


def termino_previsto(turnos: list[str], duracao_h: Any = None) -> float:
    """Hora prevista de termino: inicio do 1o turno pedido + horas contratadas (+1h de almoco acima de 6h).
    Sem a carga informada: manha+tarde = 8h, um turno so = 4h."""
    inicio = {"manha": _hora_env("AGENTE_INICIO_MANHA", 8), "tarde": _hora_env("AGENTE_INICIO_TARDE", 13),
              "noite": _hora_env("AGENTE_INICIO_NOITE", 18)}
    ordem = [t for t in ("manha", "tarde", "noite") if t in (turnos or ["manha"])] or ["manha"]
    try:
        dur = float(duracao_h) if duracao_h not in (None, "", 0, "0") else (8.0 if len(ordem) > 1 else 4.0)
    except (TypeError, ValueError):
        dur = 8.0 if len(ordem) > 1 else 4.0
    return inicio[ordem[0]] + dur + (1 if dur > 6 else 0)


def _hora_env(nome: str, padrao: float) -> float:
    try:
        return float(os.environ.get(nome, padrao))
    except ValueError:
        return padrao


def _parecido(a: str, b: str) -> bool:
    """Mesmo nome com 1 letra de diferenca (Evelyn/Evelin/Evellyn), so para nomes de 4+ letras."""
    if a == b:
        return True
    if min(len(a), len(b)) < 4 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    curto, longo = sorted((a, b), key=len)
    return any(longo[:i] + longo[i + 1:] == curto for i in range(len(longo)))


def _achar_profissional(alvo: str, profissionais: list[dict]) -> list[int]:
    """Indices das profissionais ativas com esse nome: todas as palavras ditas pelo cliente batem
    (exato ou com 1 letra de diferenca) com palavras do nome do cadastro, a primeira com o primeiro nome."""
    pal = [p for p in _sem_acento(alvo).replace(".", " ").split() if p not in ("a", "o", "da", "de", "do", "dos", "das", "dona", "sra")]
    if not pal:
        return []
    achadas = []
    for i, p in enumerate(profissionais):
        if p.get("ativo") is False:
            continue
        nome = _sem_acento(p.get("nome")).split()
        if not nome or not _parecido(pal[0], nome[0]):
            continue
        if all(any(_parecido(w, n) for n in nome[1:]) for w in pal[1:]):
            achadas.append(i)
    exatas = [i for i in achadas if _sem_acento(profissionais[i].get("nome")).split()[0] == pal[0]]
    return exatas or achadas


def calcular_vagas(dia: date, turnos: list[str], perfil: dict, profissionais: list[dict],
                   agenda: list[dict], mapa_turnos: dict[str, str], alvo: str = "") -> dict:
    """Puro (testavel). mapa_turnos: id -> nome. Devolve contagens e, se o cliente citou uma
    profissional (alvo = primeiro nome), so se ela esta livre ou nao: nunca o motivo nem dados dela."""
    pedidos = [_nome_turno(t) for t in turnos] or ["manha"]
    ids = {i for i, n in mapa_turnos.items() if _nome_turno(n) in pedidos}
    if len({_nome_turno(mapa_turnos[i]) for i in ids}) < len(set(pedidos)):
        return {"livres": 0, "a_conferir": 0, "motivo": "turno desconhecido"}
    chave_dia = DIAS_SEMANA[dia.weekday()]
    ocupados: set[int] = set()
    for a in agenda:
        nomes = {_nome_turno(t) for t in a.get("turnos") or []}
        if not nomes or nomes & set(pedidos):
            for p in a.get("profissionais") or []:
                if p.get("id") is not None:
                    ocupados.add(int(p["id"]))
    tipo = perfil.get("tipo") or ""

    def situacao(p: dict) -> str:
        """livre | ocupada | nao_atende | folga | perfil | a_conferir (uso interno)."""
        if p.get("ativo") is False:
            return "inativa"
        if int(p["id"]) in ocupados:
            return "ocupada"
        grade = {str(x) for x in ((p.get("disponibilidade") or {}).get(chave_dia) or [])}
        if not ids <= grade:
            return "nao_atende"
        for au in p.get("ausencias") or []:
            ini, fim = au.get("inicio") or au.get("fim"), au.get("fim") or au.get("inicio")
            if ini and fim and ini <= dia.isoformat() <= fim and (au.get("turno") is None or str(au["turno"]) in ids):
                return "folga"
        if p.get("fumante") and perfil.get("aceita_fumante") is not True:
            return "perfil"
        if perfil.get("animais") and p.get("medo_animais"):
            return "perfil"
        if perfil.get("precisa_passar") and not any("passad" in _sem_acento(h) for h in p.get("habilidades") or []):
            return "perfil"
        rest = restricoes(p.get("consideracoes"))
        if set(pedidos) & rest["sem_turnos"]:
            return "nao_atende"
        if rest["limite_hora"] is not None and termino_previsto(pedidos, perfil.get("duracao_h")) > rest["limite_hora"]:
            return "nao_atende"
        if perfil.get("precisa_passar") and rest["sem_passar"]:
            return "perfil"
        if rest["tipo"] and tipo and rest["tipo"] != tipo:
            return "perfil"
        pref = preferencia(p.get("preferencia")) or rest["tipo"]
        if not pref:
            return "a_conferir"  # sem preferencia no cadastro: equipe decide
        if pref != "ambos" and not tipo:
            return "tipo_desconhecido"  # so atende um tipo de local e ainda nao sabemos se e casa ou empresa
        if pref != "ambos" and tipo and pref != tipo:
            return "perfil"
        return "livre"

    sit = [situacao(p) for p in profissionais]
    saida = {"livres": sit.count("livre"), "a_conferir": sit.count("a_conferir")}
    # sugestoes pelo primeiro nome (so isso): perfil compativel primeiro, depois agenda livre sem preferencia
    # no cadastro; a ordem gira por dia para nao oferecer sempre as mesmas
    import hashlib

    def _ordem(i: int) -> str:
        return hashlib.md5(f"{dia.isoformat()}-{profissionais[i].get('id')}".encode()).hexdigest()

    sugest, ids_sugest = [], []
    for tipo_sit in ("livre", "a_conferir"):
        for i in sorted((i for i, x in enumerate(sit) if x == tipo_sit), key=_ordem):
            nome = (str(profissionais[i].get("nome") or "").split() or [""])[0].capitalize()
            if nome and nome not in [n for n, _ in sugest]:
                sugest.append((nome, tipo_sit))
                ids_sugest.append(profissionais[i].get("id"))
    saida["sugestoes"] = sugest[:3]
    saida["ids_sugestoes"] = ids_sugest[:3]
    saida["com_observacao"] = [n for (n, _), i in zip(sugest[:3], ids_sugest[:3])
                               if restricoes(next((p.get("consideracoes") for p in profissionais if p.get("id") == i), None))["desconhecido"]]
    if alvo:
        achadas = _achar_profissional(alvo, profissionais)
        if not achadas:
            saida["alvo"] = "nao_encontrada"
        else:
            sits = {sit[i] for i in achadas}
            saida["ids_alvo"] = [profissionais[i].get("id") for i in achadas]
            if any(restricoes(profissionais[i].get("consideracoes"))["desconhecido"] for i in achadas):
                saida["alvo_com_observacao"] = True
            if len(sits) == 1:  # uma so, ou todas com esse nome na mesma situacao
                saida["alvo"] = sits.pop()
            else:
                saida["alvo"] = "mais_de_uma"
    return saida


def _dia_fresco(con, dia: date) -> bool:
    r = con.execute("SELECT lido_em FROM conexao_dias WHERE data = %s", (dia,)).fetchone()
    try:
        limite = int(os.environ.get("AGENTE_DIA_MAX_MIN", "60"))
    except ValueError:
        limite = 60
    return bool(r and r[0] and datetime.now(timezone.utc) - r[0] <= timedelta(minutes=limite))


_TENTOU_DIA: dict[str, float] = {}
_DIA_ESTADO: dict[str, tuple[float, str]] = {}  # dia -> (desde quando, "lendo" | "erro: ...")
ULTIMA_LEITURA: dict = {}  # para o /diagnostico (sem dados)


def ler_dia_no_leitor(dia: date, limite: float | None = None) -> str:
    """Pede ao leitor que leia agora os atendimentos de um dia (1 a 3 consultas leves no Conexao).
    Devolve "ok", "lendo" (demorou: o leitor termina sozinho e grava) ou "erro: ...".
    "lendo" vale no maximo ~1 min por dia; depois disso vira erro (nunca fica "conferindo" sem fim)."""
    base = os.environ.get("LEITOR_URL", "").rstrip("/")
    token = os.environ.get("LEITOR_TOKEN", "")
    if not base or not token:
        return "erro: LEITOR_URL ou LEITOR_TOKEN faltando no agente"
    if limite is None:
        try:
            limite = float(os.environ.get("AGENTE_LEITOR_LIMITE_S", "14"))
        except ValueError:
            limite = 14.0
    chave, agora = dia.isoformat(), time.time()
    anterior = _DIA_ESTADO.get(chave)
    if anterior and anterior[1] == "lendo" and agora - anterior[0] > 75:
        _DIA_ESTADO[chave] = (agora, "erro: o leitor não terminou a leitura")
        return _DIA_ESTADO[chave][1]
    if agora - _TENTOU_DIA.get(chave, 0) < 90:
        return anterior[1] if anterior else "lendo"  # ja pedido ha pouco: nao espera de novo
    _TENTOU_DIA[chave] = agora
    req = urllib.request.Request(f"{base}/dia?data={chave}", headers={"authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=limite) as r:
            corpo = json.loads(r.read() or b"{}")
        estado = "ok" if corpo.get("ok") else "erro: " + (str(corpo.get("erro") or "leitor não leu")[:80])
    except urllib.error.HTTPError as e:
        estado = f"erro: leitor respondeu {e.code}" + (" (LEITOR_TOKEN diferente nos 2 serviços?)" if e.code == 401 else "")
    except (TimeoutError, OSError) as e:
        estado = "lendo" if "timed out" in str(e).lower() or isinstance(e, TimeoutError) else f"erro: {type(e).__name__}"
    except Exception as e:
        estado = f"erro: {type(e).__name__}"
    if estado == "lendo" and anterior and anterior[1] == "lendo":
        estado = "erro: o leitor não terminou a leitura"
    _DIA_ESTADO[chave] = (agora if not (anterior and anterior[1] == "lendo" and estado == "lendo") else anterior[0], estado)
    ULTIMA_LEITURA.clear()
    ULTIMA_LEITURA.update({"dia": chave, "estado": estado, "em": datetime.now(BRT).isoformat(timespec="seconds")})
    log.info("leitor: leitura do dia %s -> %s", chave, estado)
    return estado


_FICHAS_DIAS = 8  # a atualizacao de sabado relê todas; 8 dias cobre a semana


def ler_fichas_no_leitor(ids: list, limite: float = 8.0) -> bool:
    """Pede ao leitor a ficha de ate 3 profissionais (Consideracoes, preferencia...). Se demorar, ele termina sozinho."""
    base = os.environ.get("LEITOR_URL", "").rstrip("/")
    token = os.environ.get("LEITOR_TOKEN", "")
    ids = [str(int(i)) for i in ids if i is not None][:3]
    if not base or not token or not ids or os.environ.get("AGENTE_FICHAS", "1") == "0":
        return False
    req = urllib.request.Request(f"{base}/fichas?ids={','.join(ids)}", headers={"authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=limite) as r:
            return bool(json.loads(r.read() or b"{}").get("lidas"))
    except Exception as e:  # noqa: BLE001
        log.info("leitor: fichas falharam (%s)", type(e).__name__)
        return False


def vagas(data_iso: str, turnos: list[str], perfil: dict, _ja_pediu: bool = False, profissional: str = "",
          _fichas_lidas: bool = False) -> dict:
    """Resultado para o modelo: ha_vaga | sem_vaga | equipe_confirma, com o motivo."""
    try:
        dia = date.fromisoformat((data_iso or "")[:10])
    except ValueError:
        return {"resultado": "equipe_confirma", "motivo": "data não entendida"}
    hoje = datetime.now(BRT).date()
    if dia <= hoje:
        return {"resultado": "equipe_confirma", "motivo": "mesmo dia ou data passada"}
    if dia > hoje + timedelta(days=29):
        return {"resultado": "equipe_confirma", "motivo": "data além da agenda que temos (30 dias)"}
    if not ligado():
        return {"resultado": "equipe_confirma", "motivo": "consulta desligada"}
    try:
        with _con() as con:
            if not _tem_tabelas(con):
                return {"resultado": "equipe_confirma", "motivo": "sem dados"}
            if not _dia_fresco(con, dia):
                if _ja_pediu:
                    return {"resultado": "equipe_confirma", "motivo": "agenda desse dia desatualizada"}
                con.close()
                estado = ler_dia_no_leitor(dia)
                if estado == "lendo":
                    return {"resultado": "equipe_confirma", "motivo": "lendo", "lendo": True}
                if estado != "ok":
                    return {"resultado": "equipe_confirma", "motivo": estado}
                return vagas(data_iso, turnos, perfil, _ja_pediu=True, profissional=profissional)
            tem_ficha = bool(con.execute("SELECT 1 FROM information_schema.columns WHERE table_name = "
                                         "'conexao_profissionais' AND column_name = 'ficha_em'").fetchone())
            profs = [{"id": r[0], "ativo": r[1], "preferencia": r[2], "fumante": r[3], "medo_animais": r[4],
                      "habilidades": r[5] or [], "disponibilidade": r[6] or {}, "ausencias": r[7] or [], "nome": r[8],
                      "consideracoes": " . ".join(x for x in (r[9], r[11]) if x) or None, "ficha_em": r[10]}
                     for r in con.execute("SELECT id, ativo, preferencia, fumante, medo_animais, habilidades, "
                                          "disponibilidade, ausencias, nome, consideracoes, "
                                          + ("ficha_em, " if tem_ficha else "NULL, ") + "observacoes "
                                          "FROM conexao_profissionais").fetchall()]
            agenda = [{"turnos": r[0] or [], "profissionais": r[1] or []}
                      for r in con.execute("SELECT turnos, profissionais FROM conexao_agenda WHERE data = %s",
                                           (dia,)).fetchall()]
            mapa = dict(con.execute("SELECT id, nome FROM conexao_turnos").fetchall())
    except Exception:
        log.exception("conexao: falha ao calcular vagas")
        return {"resultado": "equipe_confirma", "motivo": "falha na consulta"}
    if not profs:
        return {"resultado": "equipe_confirma", "motivo": "sem dados de profissionais"}
    if not mapa:
        # ainda nao vimos os nomes dos turnos em nenhum atendimento
        return {"resultado": "equipe_confirma", "motivo": "turnos ainda não conhecidos"}
    r = calcular_vagas(dia, turnos, perfil, profs, agenda, mapa, alvo=profissional)
    if r.get("motivo"):
        return {"resultado": "equipe_confirma", "motivo": r["motivo"]}
    if not _fichas_lidas:
        # antes de sugerir/confirmar: ficha (Consideracoes) das candidatas que nao foi lida nos ultimos 7 dias
        limite_ficha = datetime.now(timezone.utc) - timedelta(days=_FICHAS_DIAS)
        por_id = {p["id"]: p for p in profs}
        ids = [i for i in (r.get("ids_alvo") or [])[:2] + (r.get("ids_sugestoes") or []) if i in por_id]
        velhas = [i for i in dict.fromkeys(ids) if not por_id[i].get("ficha_em") or por_id[i]["ficha_em"] < limite_ficha]
        if velhas and ler_fichas_no_leitor(velhas[:3]):
            return vagas(data_iso, turnos, perfil, _ja_pediu=True, profissional=profissional, _fichas_lidas=True)
    extra = {}
    if profissional:
        alvo = r.get("alvo")
        extra["profissional"] = {"livre": "livre", "a_conferir": "livre_conferir", "nao_encontrada": "nao_encontrada",
                                 "mais_de_uma": "mais_de_uma", "tipo_desconhecido": "perguntar_tipo"}.get(alvo, "indisponivel")
    extra["sugestoes"] = [n for n, _ in r.get("sugestoes") or []]
    extra["com_observacao"] = r.get("com_observacao") or []
    if r.get("alvo_com_observacao"):
        extra["alvo_com_observacao"] = True
    if r["livres"] >= max(1, int(perfil.get("profissionais") or 1)):
        return {"resultado": "ha_vaga", "motivo": "", **extra}
    if r["a_conferir"]:
        # agenda livre, so falta a preferencia no cadastro: o agente oferece, a equipe confirma ao fechar
        return {"resultado": "ha_vaga", "motivo": "agenda livre; preferência do cadastro a conferir", **extra}
    if r["a_conferir"]:
        return {"resultado": "equipe_confirma", "motivo": "há profissionais com perfil a conferir", **extra}
    return {"resultado": "sem_vaga", "motivo": "", **extra}


def descrever_vagas(data_iso: str, turnos: list[str], r: dict, profissional: str = "") -> str:
    texto = _descrever_vagas(data_iso, turnos, r)
    nomes = [n for n in r.get("sugestoes") or [] if n]
    if r.get("resultado") == "ha_vaga" and nomes:
        texto += (" Profissionais com agenda livre nesse dia e turno (só o primeiro nome, nesta ordem): "
                  + ", ".join(nomes) + ". Quando o cliente aceitar outra profissional ou não tiver preferência, "
                  "sugira UMA delas pelo primeiro nome (ex.: \"A " + nomes[0] + " tem agenda livre na quinta à tarde. "
                  "Pode ser com ela?\"). Nunca diga nada além do primeiro nome.")
    obs = [n for n in r.get("com_observacao") or [] if n in nomes]
    nome = (profissional or "").strip().split()[0].capitalize() if (profissional or "").strip() else ""
    if nome and r.get("alvo_com_observacao") and nome not in obs:
        obs.append(nome)
    if obs:
        texto += (" A ficha de " + ", ".join(obs) + " tem uma observação que a equipe confere ao fechar: pode sugerir/"
                  "confirmar normalmente, NUNCA fale dessa observação ao cliente, e anote no resumo_para_equipe "
                  "\"conferir observação da ficha de " + ", ".join(obs) + "\".")
    if nome and r.get("profissional") == "livre":
        texto += (f" A profissional que o cliente citou ({nome}) ESTÁ livre nesse dia e turno: pode dizer que ela "
                  "tem disponibilidade e que a gente confirma ao fechar.")
    elif nome and r.get("profissional") == "indisponivel":
        texto += (f" A profissional que o cliente citou ({nome}) NÃO está disponível nesse dia e turno. Diga só isso, "
                  "sem motivo, e ofereça outra profissional (se houver vaga) ou outro dia em que ela possa.")
    elif nome and r.get("profissional") == "livre_conferir":
        texto += (f" A profissional que o cliente citou ({nome}) está com a agenda LIVRE nesse dia e turno: diga que ela "
                  "tem agenda livre e que a equipe confirma ao fechar.")
    elif nome and r.get("profissional") == "perguntar_tipo":
        texto += (f" Sobre a {nome}: antes de responder, pergunte se o atendimento é em casa ou em empresa (sem dizer "
                  "por quê) e peça consulta_agenda de novo; não diga ainda se ela pode.")
    elif nome and r.get("profissional") == "nao_encontrada":
        texto += (f" Não achei nenhuma profissional chamada {nome} no cadastro: pergunte, com naturalidade, se o nome "
                  "está certo ou qual o nome completo dela (e peça consulta_agenda de novo com o nome corrigido).")
    elif nome and r.get("profissional") == "mais_de_uma":
        texto += (f" Há mais de uma profissional chamada {nome}, em situações diferentes: pergunte o sobrenome dela "
                  "(e peça consulta_agenda de novo com nome e sobrenome).")
    elif nome:
        texto += (f" Sobre a {nome}: não dá para confirmar agora; diga que a gente confirma se ela pode e avise no "
                  "resumo_para_equipe.")
    return texto


def _descrever_vagas(data_iso: str, turnos: list[str], r: dict) -> str:
    try:
        quando = _data_br(data_iso) + " " + "+".join(turnos or ["manha"])
    except ValueError:
        quando = data_iso
    if r["resultado"] == "ha_vaga":
        return (f"Vaga para {quando}: HÁ profissional com perfil compatível livre (pré-checagem; não reserva). "
                "Pode dizer que tem disponibilidade nesse dia e que a gente confirma a profissional ao fechar.")
    if r["resultado"] == "sem_vaga":
        return (f"Vaga para {quando}: NÃO há profissional compatível livre. Diga com naturalidade que esse dia "
                "está cheio e ofereça outro dia ou turno (pode pedir nova consulta).")
    if r.get("lendo"):
        return (f"Vaga para {quando}: a agenda desse dia está sendo lida agora (fica pronta em alguns segundos). "
                "NÃO diga que não consegue ver a agenda nem que a equipe confirma: diga, curto, que está conferindo a "
                "agenda e aproveite para perguntar o turno ou outro dado que falte. Na PRÓXIMA mensagem do cliente, "
                "peça consulta_agenda de novo com a mesma data (aí a resposta vem).")
    return (f"Vaga para {quando}: não dá pra afirmar agora ({r.get('motivo')}). Não diga que tem nem que não tem "
            "e não explique o motivo ao cliente: diga uma vez que a equipe confirma a vaga, siga coletando os dados, "
            "se o cliente perguntar de novo depois, pode consultar outra vez, e avise no resumo_para_equipe que a vaga precisa ser confirmada.")


# ------------------------------------------------------------------ consulta pontual no leitor
def consultar_leitor(phone: str, limite: float = 8.0) -> bool:
    """Pede ao leitor que busque o telefone no Conexao agora. True = achou (ja gravado na tabela)."""
    base = os.environ.get("LEITOR_URL", "").rstrip("/")
    token = os.environ.get("LEITOR_TOKEN", "")
    if not base or not token or len(final_tel(phone)) < 8:
        return False
    url = f"{base}/cliente?" + urllib.parse.urlencode({"telefone": re.sub(r"\D", "", phone)})
    req = urllib.request.Request(url, headers={"authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=limite) as r:
            achou = bool(json.loads(r.read() or b"{}").get("encontrado"))
    except Exception as e:
        log.info("leitor: consulta pontual falhou (%s)", type(e).__name__)
        return False
    if achou:
        esquecer(phone)
    return achou


# ------------------------------------------------------------------ E.O.C (De 14/12)
def atendimento_do_dia(phone: str, dia: date, os_codigo: str = "") -> dict | None:
    """O atendimento deste telefone no dia (confirmacao enviada pela equipe; O.S. se a mensagem citar). Le o dia no leitor se preciso.
    None = nao achou (ou mais de 1 O.S. no dia: a equipe confere)."""
    final = final_tel(phone)
    if not ligado() or len(final) < 8:
        return None

    def buscar() -> list:
        with _con() as con:
            if not _tem_tabelas(con):
                return []
            return con.execute("SELECT codigo, hora, turnos, profissionais, cliente_nome FROM conexao_agenda "
                               "WHERE %s = ANY(cliente_finais) AND data = %s AND COALESCE(codigo, '') <> '' "
                               + ("AND codigo = %s " if os_codigo else "") +
                               "ORDER BY hora", (final, dia, os_codigo) if os_codigo else (final, dia)).fetchall()
    try:
        rows = buscar()
        if not rows:
            with _con() as con:
                fresco = _dia_fresco(con, dia)
            if not fresco and ler_dia_no_leitor(dia) == "ok":
                rows = buscar()
    except Exception:
        log.exception("conexao: falha ao achar o atendimento do dia")
        return None
    if len(rows) != 1:
        return None
    codigo, hora, turnos, profs, nome = rows[0]
    if isinstance(profs, str):
        try:
            profs = json.loads(profs)
        except ValueError:
            profs = []
    primeiros = [str(p.get("nome") or "").split()[0].title() for p in (profs or []) if (p.get("nome") or "").strip()]
    return {"os": str(codigo), "data": dia.isoformat(), "hora": (hora or "")[:5], "turnos": list(turnos or []),
            "profissionais": primeiros, "cliente": nome or ""}


def pedir_eoc(os_codigo: str, data_iso: str, cliente: str = "", limite: float = 6.0) -> str:
    """Pede ao leitor que marque o E.O.C (roda em 2o plano la). Devolve 'marcando', 'ja pedido...' ou 'erro: ...'."""
    from urllib.parse import urlencode
    base = os.environ.get("LEITOR_URL", "").rstrip("/")
    token = os.environ.get("LEITOR_TOKEN", "")
    if not base or not token:
        return "erro: LEITOR_URL ou LEITOR_TOKEN faltando no agente"
    url = f"{base}/marcar-eoc?" + urlencode({"os": os_codigo, "data": data_iso, "cliente": cliente})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"authorization": f"Bearer {token}"}),
                                    timeout=limite) as r:
            corpo = json.loads(r.read() or b"{}")
        return str(corpo.get("estado") or "erro: sem resposta") if corpo.get("ok") else "erro: " + str(corpo.get("estado"))[:80]
    except urllib.error.HTTPError as e:
        return f"erro: leitor respondeu {e.code}"
    except Exception as e:  # noqa: BLE001
        return f"erro: {type(e).__name__}"
