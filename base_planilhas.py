"""Base estatica vinda das planilhas exportadas do Conexao (decidido por Dé em 11/12/2026).

Tres planilhas, reconhecidas pelo cabecalho:
- Clientes: ficha por telefone principal. Guarda so primeiro nome, PF/PJ, situacao, datas, como conheceu,
  animais, observacoes do imovel e da rota, locais de atendimento (para confirmar o endereco pela metade).
  NUNCA guarda CPF, CNPJ, e-mail, nascimento nem genero.
- Profissionais: so primeiro nome, tipo (agenciada/CLT), habilidades, situacao e bairro/cidade.
  NUNCA guarda CPF, RG, telefones, endereco completo, nascimento, e-mail nem motivo de inativacao.
- CSAT: marca por par cliente x profissional (elogio / reclamacao / divergente). O comentario fica so
  para a atendente (quadro-resumo); o modelo e o cliente nunca o veem.

Ordem de confianca no agente: Conexao ao vivo (leitor) > estas planilhas > ficha das conversas.
"""
from __future__ import annotations

import io
import json
import logging
import re
import threading
import time
from typing import Any

import fichas

log = logging.getLogger("base_planilhas")

_CRIAR = """
CREATE TABLE IF NOT EXISTS base_clientes (chave TEXT PRIMARY KEY, dados JSONB NOT NULL, importado TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS base_profissionais (nome TEXT PRIMARY KEY, dados JSONB NOT NULL, importado TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS base_csat (
    atendimento TEXT PRIMARY KEY, chave TEXT NOT NULL, profissional TEXT NOT NULL, nota INT, sinal TEXT NOT NULL,
    data TEXT, comentario TEXT, importado TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS base_csat_chave ON base_csat (chave);
"""

_POSITIVO = re.compile(r"gost(ei|amos|o)\b|excelente|[oó]tim[oa]|maravilh|parab[eé]ns|amei|adorei|perfeit|caprichos|"
                       r"queremos (ela|a mesma)|recomendo|muito bo[am]|nota 10|gracinha|direitinho", re.I)
_NEGATIVO = re.compile(r"n[aã]o gost|ruim|p[eé]ssim|reclam|suj[oa]|atras|falt(ou|a)\b|n[aã]o (limpou|fez|voltar)|"
                       r"quebr|descuid|grosseir|demor|insatisf|n[aã]o cumpriu|mal feit", re.I)

_trava = threading.Lock()
_pronto = False
_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def _norm(h: Any) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", str(h or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def primeiro_nome(nome: Any) -> str:
    partes = str(nome or "").strip().split()
    return partes[0].capitalize() if partes else ""


def _limpo(v: Any, n: int = 200) -> str:
    v = str(v or "").strip()
    for r in fichas._PROIBIDOS:  # noqa: SLF001
        v = r.sub("", v)
    return re.sub(r"\s{2,}", " ", v).strip(" ,;")[:n]


def _data(v: Any) -> str:
    if hasattr(v, "strftime"):
        return v.strftime("%d/%m/%Y")
    m = re.search(r"\d{2}/\d{2}/\d{4}", str(v or ""))
    return m.group(0) if m else ""


def sinal_csat(nota: Any, comentario: Any) -> str:
    """elogio (nota >= 4), reclamacao (nota <= 3); divergente quando o comentario diz o contrario da nota."""
    try:
        n = int(float(str(nota).replace(",", ".")))
    except (TypeError, ValueError):
        n = None
    c = str(comentario or "")
    pos, neg = bool(_POSITIVO.search(c)), bool(_NEGATIVO.search(c))
    if n is None:
        return "reclamacao" if neg and not pos else ("elogio" if pos and not neg else "neutro")
    if n <= 3:
        return "divergente" if pos and not neg else "reclamacao"
    return "divergente" if neg and not pos else "elogio"


# ---------- leitura das planilhas ----------

def _linhas(conteudo: bytes) -> list[tuple]:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    return [r for r in wb.worksheets[0].iter_rows(values_only=True)]


def _cabecalho(linhas: list[tuple]) -> tuple[int, dict[str, int]]:
    for i, r in enumerate(linhas[:10]):
        nomes = [_norm(x) for x in r]
        if sum(1 for x in nomes if x) >= 4:
            idx: dict[str, int] = {}
            for j, x in enumerate(nomes):
                idx.setdefault(x, j)
            return i, idx
    return -1, {}


def tipo_da_planilha(idx: dict[str, int]) -> str:
    if "nota" in idx and "profissionais" in idx:
        return "csat"
    if "telefone principal" in idx and "locais de atendimento" in idx:
        return "clientes"
    if "habilidade" in idx and "nome" in idx:
        return "profissionais"
    return ""


def ler(conteudo: bytes) -> tuple[str, list[dict[str, Any]]]:
    """Devolve (tipo, registros ja limpos). Nada de documento, e-mail ou nascimento sai daqui."""
    linhas = _linhas(conteudo)
    i, idx = _cabecalho(linhas)
    tipo = tipo_da_planilha(idx)
    if not tipo:
        return "", []

    def g(r: tuple, col: str) -> Any:
        j = idx.get(col)
        return r[j] if j is not None and j < len(r) else None

    out: list[dict[str, Any]] = []
    for r in linhas[i + 1:]:
        if tipo == "clientes":
            k = fichas.chave(str(g(r, "telefone principal") or ""))
            if not k:
                continue
            locais = [_limpo(l, 160) for l in str(g(r, "locais de atendimento") or "").splitlines() if l.strip()][:3]
            pj = bool(str(g(r, "cnpj") or "").strip())
            dados = {
                "nome": _limpo(g(r, "nome"), 80) if pj else primeiro_nome(g(r, "nome")),
                "tipo": "empresa" if pj else "pessoa física",
                "situacao": _limpo(g(r, "situacao"), 20),
                "primeiro_atendimento": _data(g(r, "data do primeiro atendimento")),
                "ultimo_atendimento": _data(g(r, "data do ultimo atendimento")),
                "como_conheceu": _limpo(g(r, "como conheceu maria brasileira"), 60),
                "animais": _limpo(g(r, "animais de estimacao"), 60),
                "imovel": _limpo(g(r, "imovel"), 200),
                "rota": _limpo(g(r, "rota"), 200),
                "locais": locais,
            }
            out.append({"chave": k, "dados": {c: v for c, v in dados.items() if v}})
        elif tipo == "profissionais":
            nome = primeiro_nome(g(r, "nome"))
            if not nome or nome.lower().startswith("total"):
                continue
            end = [p.strip() for p in str(g(r, "endereco") or "").split(",") if p.strip()]
            bairro_cidade = ", ".join(end[-2:]) if len(end) >= 2 else ""  # so o fim do endereco (bairro, cidade)
            hab = sorted({h.strip() for h in str(g(r, "habilidade") or "").split(",") if h.strip()})
            dados = {"tipo": _limpo(g(r, "tipo"), 20), "habilidades": hab, "situacao": _limpo(g(r, "situacao"), 20),
                     "bairro_cidade": re.sub(r"\d", "", bairro_cidade)[:80].strip(" ,-")}
            sobrenome = str(g(r, "nome") or "").strip().split()[1:]
            chave_prof = nome + (f" {sobrenome[-1][0].upper()}." if sobrenome else "")  # 2 Joanas nao se sobrescrevem
            dados["primeiro_nome"] = nome
            out.append({"nome": chave_prof, "dados": {c: v for c, v in dados.items() if v}})
        else:  # csat
            k = fichas.chave(str(g(r, "telefone") or ""))
            prof = primeiro_nome(g(r, "profissionais"))
            if not k or not prof:
                continue
            nota = g(r, "nota")
            com = g(r, "comentario")
            try:
                nota_i = int(float(str(nota).replace(",", ".")))
            except (TypeError, ValueError):
                nota_i = None
            out.append({"atendimento": str(g(r, "atendimento") or f"{k}-{prof}-{g(r, 'data do atendimento')}"),
                        "chave": k, "profissional": prof, "nota": nota_i, "sinal": sinal_csat(nota, com),
                        "data": _data(g(r, "data do atendimento")), "comentario": _limpo(com, 200)})
    if tipo == "clientes":
        out = _um_por_telefone(out)
    elif tipo == "profissionais":
        vistos: dict[str, int] = {}
        for r in out:  # mesma inicial de sobrenome: numera para nao sobrescrever
            vistos[r["nome"]] = vistos.get(r["nome"], 0) + 1
            if vistos[r["nome"]] > 1:
                r["nome"] = f"{r['nome']} ({vistos[r['nome']]})"
    return tipo, out


def _ordem_data(d: str) -> str:
    p = str(d or "").split("/")
    return f"{p[2]}{p[1]}{p[0]}" if len(p) == 3 else ""


def _um_por_telefone(regs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mesmo telefone em mais de um cadastro (ex.: pessoa e empresa): fica o atendido mais recentemente
    e marca que o numero tem outros cadastros, para o agente confirmar o nome em vez de presumir."""
    grupos: dict[str, list[dict[str, Any]]] = {}
    for r in regs:
        grupos.setdefault(r["chave"], []).append(r)
    out = []
    for k, rs in grupos.items():
        rs.sort(key=lambda r: (r["dados"].get("situacao") == "Ativo", _ordem_data(r["dados"].get("ultimo_atendimento", ""))),
                reverse=True)
        escolhido = rs[0]
        if len(rs) > 1:
            escolhido["dados"]["outros_cadastros_no_mesmo_telefone"] = [r["dados"].get("nome", "") for r in rs[1:]][:3]
        out.append(escolhido)
    return out


# ---------- banco ----------

def _garantir() -> None:
    global _pronto
    with _trava:
        if _pronto:
            return
        with fichas._conectar() as con:  # noqa: SLF001
            con.execute(_CRIAR)
        _pronto = True


def importar(conteudo: bytes) -> dict[str, Any]:
    tipo, regs = ler(conteudo)
    if not tipo:
        return {"tipo": "", "registros": 0}
    _garantir()
    with fichas._conectar() as con:  # noqa: SLF001
        if tipo == "clientes":
            for r in regs:
                con.execute("INSERT INTO base_clientes (chave, dados) VALUES (%s, %s::jsonb) ON CONFLICT (chave) DO UPDATE "
                            "SET dados = EXCLUDED.dados, importado = now()", (r["chave"], json.dumps(r["dados"], ensure_ascii=False)))
        elif tipo == "profissionais":
            con.execute("DELETE FROM base_profissionais")  # a planilha e a lista inteira: troca tudo
            for r in regs:
                con.execute("INSERT INTO base_profissionais (nome, dados) VALUES (%s, %s::jsonb) ON CONFLICT (nome) DO UPDATE "
                            "SET dados = EXCLUDED.dados, importado = now()", (r["nome"], json.dumps(r["dados"], ensure_ascii=False)))
        else:
            for r in regs:
                con.execute("INSERT INTO base_csat (atendimento, chave, profissional, nota, sinal, data, comentario) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (atendimento) DO UPDATE SET nota = EXCLUDED.nota, "
                            "sinal = EXCLUDED.sinal, comentario = EXCLUDED.comentario, importado = now()",
                            (r["atendimento"], r["chave"], r["profissional"], r["nota"], r["sinal"], r["data"], r["comentario"]))
    _cache.clear()
    return {"tipo": tipo, "registros": len(regs)}


def contagem() -> dict[str, Any]:
    if not fichas.ligado():
        return {}
    try:
        _garantir()
        with fichas._conectar() as con:  # noqa: SLF001
            return {t: con.execute(f"SELECT count(*) FROM base_{t}").fetchone()[0]
                    for t in ("clientes", "profissionais", "csat")}
    except Exception as e:  # noqa: BLE001
        return {"erro": type(e).__name__}


def do_telefone(telefone: str) -> dict[str, Any] | None:
    """{"cadastro": {...}, "csat": [{"profissional", "sinal", "nota", "data", "comentario"}]} ou None.
    O comentario so vai para o quadro da atendente: use para_o_modelo() antes de mostrar ao modelo."""
    k = fichas.chave(telefone)
    if not k or not fichas.ligado():
        return None
    agora = time.time()
    if k in _cache and agora - _cache[k][0] < 600:
        return _cache[k][1]
    try:
        _garantir()
        with fichas._conectar() as con:  # noqa: SLF001
            row = con.execute("SELECT dados FROM base_clientes WHERE chave = %s", (k,)).fetchone()
            csat = con.execute("SELECT profissional, sinal, nota, data, comentario FROM base_csat WHERE chave = %s "
                               "ORDER BY importado DESC", (k,)).fetchall()
        r = None
        if row or csat:
            r = {"cadastro": row[0] if row else {},
                 "csat": [{"profissional": p, "sinal": s, "nota": n, "data": d, "comentario": c} for p, s, n, d, c in csat]}
    except Exception:
        log.exception("base_planilhas: falha ao ler")
        return None
    _cache[k] = (agora, r)
    return r


def profissional(nome: str) -> dict[str, Any] | None:
    if not fichas.ligado() or not nome:
        return None
    try:
        _garantir()
        with fichas._conectar() as con:  # noqa: SLF001
            rows = con.execute("SELECT dados FROM base_profissionais WHERE dados->>'primeiro_nome' = %s",
                               (primeiro_nome(nome),)).fetchall()
        return rows[0][0] if len(rows) == 1 else None  # 2 com o mesmo primeiro nome: nao adivinha
    except Exception:
        return None


def para_o_modelo(base: dict[str, Any] | None) -> dict[str, Any]:
    """O que o modelo pode ver: cadastro + quem sugerir e quem evitar (sem comentarios nem notas)."""
    if not base:
        return {}
    out: dict[str, Any] = {}
    if base.get("cadastro"):
        out["cadastro"] = base["cadastro"]
    preferidas = sorted({c["profissional"] for c in base.get("csat") or [] if c["sinal"] == "elogio"})
    evitar = sorted({c["profissional"] for c in base.get("csat") or [] if c["sinal"] == "reclamacao"})
    preferidas = [p for p in preferidas if p not in evitar]
    if preferidas:
        out["profissionais_elogiadas"] = preferidas
    if evitar:
        out["profissionais_a_evitar"] = evitar
    return out


def linhas_para_atendente(base: dict[str, Any] | None) -> list[str]:
    """Avisos do CSAT para o quadro-resumo (so a atendente ve)."""
    linhas = []
    for c in (base or {}).get("csat") or []:
        if c["sinal"] in ("reclamacao", "divergente"):
            rot = "Reclamação" if c["sinal"] == "reclamacao" else "Nota e comentário não batem"
            linhas.append(f"CSAT {rot}: {c['profissional']}, nota {c['nota']}, {c['data']}"
                          + (f" · \"{c['comentario'][:120]}\"" if c.get("comentario") else ""))
    return linhas[:3]
