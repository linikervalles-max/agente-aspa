"""Ficha do cliente a partir das conversas antigas do WhatsApp (decidido por Dé em 11/12/2026).

Para cada telefone de cliente, um modelo barato le as conversas que o Aspa mandou (webhook de
historico e o backup de 6 meses) e tira uma ficha curta: primeiro nome, bairro/cidade, endereco
(so para o agente confirmar pela metade), espaco, servicos ja feitos e preferencias.

Regras (LGPD e regras do agente):
- Chave = o proprio numero do WhatsApp (DDD + 8 ultimos digitos). Nada e cruzado por nome.
- A ficha NUNCA guarda CPF/CNPJ, e-mail, nascimento nem dados de pagamento (o modelo e instruido
  e o codigo ainda limpa esses padroes). As conversas em si nao sao guardadas aqui.
- Canal das profissionais e Instagram ficam fora (so o WhatsApp de clientes).
- Ficha sem contato ha mais de 12 meses e apagada ao ser lida; exclusao a pedido em /fichas.
- O cadastro do Conexao e o que o cliente diz na conversa valem mais que a ficha.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

log = logging.getLogger("fichas")

DATABASE_URL = os.environ.get("DATABASE_URL", "")
MODELO = os.environ.get("FICHAS_MODELO", "claude-haiku-5-5")
LIGADO = os.environ.get("AGENTE_FICHAS", "1") != "0"
CANAL_CLIENTES = os.environ.get("FICHAS_CANAL", "553195047500")  # numero publico do WhatsApp de clientes
DIAS_RETENCAO = int(os.environ.get("FICHAS_DIAS_RETENCAO", "365"))
MAX_CARACTERES = 15000  # da conversa mais recente para tras
EM_PARALELO = int(os.environ.get("FICHAS_EM_PARALELO", "4"))

_CRIAR = """
CREATE TABLE IF NOT EXISTS fichas_clientes (
    chave TEXT PRIMARY KEY,
    ficha JSONB NOT NULL,
    conversas INT NOT NULL DEFAULT 0,
    ultimo_contato TIMESTAMPTZ,
    atualizado TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

ESQUEMA_FICHA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["e_cliente", "nome", "bairro", "cidade", "endereco", "tipo_espaco", "tamanho", "empresa",
                 "servicos", "turno_preferido", "dia_preferido", "profissional_preferida", "observacoes"],
    "properties": {
        "e_cliente": {"type": "boolean", "description": "false se a conversa é de candidata a vaga, profissional, fornecedor ou spam"},
        "nome": {"type": "string", "description": "Primeiro nome do cliente (ou da pessoa de contato da empresa); vazio se não souber"},
        "bairro": {"type": "string"},
        "cidade": {"type": "string"},
        "endereco": {"type": "string", "description": "Rua, número e complemento do local de atendimento mais recente; vazio se não disse"},
        "tipo_espaco": {"type": "string", "description": "casa, apartamento, escritório, loja, clínica..."},
        "tamanho": {"type": "string", "description": "m² ou quartos/banheiros, como o cliente disse"},
        "empresa": {"type": "string", "description": "Nome da empresa, se for cliente empresarial"},
        "servicos": {"type": "array", "items": {"type": "string"}, "description": "Serviços pedidos ou feitos, do mais recente ao mais antigo (ex.: 'diária 6h', 'limpeza de vidros')"},
        "turno_preferido": {"type": "string", "description": "manhã, tarde... só se aparecer mais de uma vez ou o cliente disser que prefere"},
        "dia_preferido": {"type": "string"},
        "profissional_preferida": {"type": "string", "description": "Só o PRIMEIRO nome, se o cliente pediu ou elogiou uma profissional"},
        "observacoes": {"type": "string", "description": "Até 200 caracteres: animais, materiais do cliente, horário de acesso, cuidados. NUNCA dados de saúde, documentos ou pagamento"},
    },
}

INSTRUCOES = (
    "Você lê conversas de WhatsApp entre um cliente e a Maria Brasileira (limpeza) e preenche uma ficha curta "
    "para o atendimento lembrar do cliente. Use só o que está escrito; não invente. Campo sem informação = vazio. "
    "Se houver dados diferentes, fique com o mais recente. NUNCA escreva CPF, CNPJ, RG, e-mail, data de nascimento, "
    "dados bancários, cartão, chave Pix, valores pagos, informações de saúde ou de terceiros. "
    "A profissional (prestadora) só pelo primeiro nome."
)

_PROIBIDOS = [
    re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b"),  # CPF
    re.compile(r"\b\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}\b"),  # CNPJ
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),  # e-mail
    re.compile(r"\b\d{2}/\d{2}/\d{4}\b"),  # datas completas (nascimento)
]

_trava = threading.Lock()
_pronto = False
_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
PROGRESSO: dict[str, Any] = {"rodando": False}


def ligado() -> bool:
    return LIGADO and bool(DATABASE_URL)


def chave(telefone: str) -> str:
    """DDD + 8 ultimos digitos: ignora +55 e o 9 extra (o mesmo numero aparece dos dois jeitos)."""
    d = re.sub(r"\D", "", telefone or "")
    if d.startswith("55") and len(d) >= 12:
        d = d[2:]
    if len(d) < 10:
        return ""
    return d[:2] + d[-8:]


def limpar(ficha: dict[str, Any]) -> dict[str, Any]:
    """Tira campos vazios e qualquer padrao proibido que tenha escapado do modelo."""
    def tira(v: str) -> str:
        for r in _PROIBIDOS:
            v = r.sub("", v)
        return re.sub(r"\s{2,}", " ", v).strip(" ,;")

    out: dict[str, Any] = {}
    for k, v in ficha.items():
        if k == "e_cliente":
            continue
        if isinstance(v, list):
            v = [tira(str(x))[:60] for x in v if str(x).strip()][:5]
        elif isinstance(v, str):
            v = tira(v)[:200]
        if v:
            out[k] = v
    if out.get("nome"):
        out["nome"] = out["nome"].split()[0]
    if out.get("profissional_preferida"):
        out["profissional_preferida"] = out["profissional_preferida"].split()[0]
    return out


def _texto(mensagens: list[dict[str, Any]]) -> str:
    linhas = []
    for m in mensagens:
        conteudo = (m.get("content") or m.get("text") or "")
        if not isinstance(conteudo, str) or not conteudo.strip():
            continue
        quem = "Cliente" if (m.get("author") or "") in ("customer", "contact") else "Equipe"
        linhas.append(f"{quem}: {conteudo.strip()}")
    return "\n".join(linhas)


def _ts(m: dict[str, Any]) -> float:
    t = m.get("timestamp") or 0
    try:
        t = float(t)
    except (TypeError, ValueError):
        return 0.0
    return t / 1000 if t > 1e12 else t


class Extrator:
    """Chama o modelo barato com saida estruturada. Separado para os testes trocarem por um falso."""

    def __init__(self, cliente: Any = None):
        if cliente is None:
            import anthropic
            cliente = anthropic.Anthropic()
        self.cliente = cliente

    def __call__(self, texto: str) -> dict[str, Any]:
        r = self.cliente.messages.create(
            model=MODELO,
            max_tokens=800,
            output_config={"format": {"type": "json_schema", "schema": ESQUEMA_FICHA}},
            system=INSTRUCOES,
            messages=[{"role": "user", "content": "CONVERSAS (da mais antiga para a mais recente):\n\n" + texto}],
        )
        bruto = next((b.text for b in r.content if getattr(b, "type", "") == "text"), "{}")
        return json.loads(bruto)


def montar_ficha(conversas: list[list[dict[str, Any]]], extrair: Callable[[str], dict[str, Any]]) -> dict[str, Any] | None:
    """conversas = listas de mensagens do MESMO telefone. Devolve a ficha limpa ou None (sem dado de cliente)."""
    msgs = sorted((m for c in conversas for m in c if isinstance(m, dict)), key=_ts)
    if not any((m.get("author") or "") in ("customer", "contact") for m in msgs):
        return None
    texto = _texto(msgs)[-MAX_CARACTERES:]
    if len(texto) < 20:
        return None
    bruto = extrair(texto)
    if not bruto.get("e_cliente", True):
        return None
    ficha = limpar(bruto)
    return ficha or None


# ---------- banco ----------

def _conectar():
    import psycopg
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def _garantir() -> None:
    global _pronto
    with _trava:
        if _pronto:
            return
        with _conectar() as con:
            con.execute(_CRIAR)
        _pronto = True


def salvar(telefone: str, ficha: dict[str, Any], conversas: int, ultimo: float) -> None:
    k = chave(telefone)
    if not k:
        return
    _garantir()
    with _conectar() as con:
        con.execute(
            "INSERT INTO fichas_clientes (chave, ficha, conversas, ultimo_contato, atualizado) "
            "VALUES (%s, %s::jsonb, %s, to_timestamp(%s), now()) ON CONFLICT (chave) DO UPDATE SET "
            "ficha = EXCLUDED.ficha, conversas = EXCLUDED.conversas, "
            "ultimo_contato = GREATEST(fichas_clientes.ultimo_contato, EXCLUDED.ultimo_contato), atualizado = now()",
            (k, json.dumps(ficha, ensure_ascii=False), conversas, ultimo or time.time()))
    _cache.pop(k, None)


def ficha_do_telefone(telefone: str) -> dict[str, Any] | None:
    """Leitura rapida (cache 10 min). Ficha vencida (sem contato ha mais de DIAS_RETENCAO) e apagada."""
    if not ligado():
        return None
    k = chave(telefone)
    if not k:
        return None
    agora = time.time()
    if k in _cache and agora - _cache[k][0] < 600:
        return _cache[k][1]
    try:
        _garantir()
        with _conectar() as con:
            con.execute("DELETE FROM fichas_clientes WHERE ultimo_contato < now() - make_interval(days => %s)",
                        (DIAS_RETENCAO,))
            row = con.execute("SELECT ficha FROM fichas_clientes WHERE chave = %s", (k,)).fetchone()
        ficha = row[0] if row else None
    except Exception:
        log.exception("fichas: falha ao ler")
        return None
    _cache[k] = (agora, ficha)
    return ficha


def apagar(telefone: str) -> bool:
    k = chave(telefone)
    if not k or not ligado():
        return False
    _garantir()
    with _conectar() as con:
        n = con.execute("DELETE FROM fichas_clientes WHERE chave = %s", (k,)).rowcount
    _cache.pop(k, None)
    return bool(n)


def contagem() -> dict[str, Any]:
    if not ligado():
        return {"banco": "desligado"}
    try:
        _garantir()
        with _conectar() as con:
            total, ultimo = con.execute("SELECT count(*), max(atualizado) FROM fichas_clientes").fetchone()
        return {"fichas": total, "ultima_atualizacao": str(ultimo or "")[:16]}
    except Exception as e:  # noqa: BLE001
        return {"erro": type(e).__name__}


# ---------- fontes ----------

def _mensagens_do_payload(p: Any) -> list[dict[str, Any]]:
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except ValueError:
            return []
    return [m for m in (p or {}).get("messages") or [] if isinstance(m, dict)] if isinstance(p, dict) else []


def conversas_do_banco(telefone: str) -> list[list[dict[str, Any]]]:
    """Historicos (webhook do Aspa) gravados para o mesmo numero."""
    import registro
    if not registro.ligado():
        return []
    k = chave(telefone)
    with registro._conectar() as con:  # noqa: SLF001
        rows = con.execute("SELECT phone, payload FROM historicos WHERE right(regexp_replace(phone, '\\D', '', 'g'), 8) = %s",
                           (k[-8:],)).fetchall()
    return [_mensagens_do_payload(p) for ph, p in rows if chave(ph) == k]


def conversas_do_backup(conteudo: bytes) -> dict[str, list[list[dict[str, Any]]]]:
    """Le o .zip do backup do Aspa (pastas '<nome> · <telefone> · <uid>/data.json') e devolve
    {telefone: [mensagens...]} so do canal de WhatsApp de clientes."""
    z = zipfile.ZipFile(io.BytesIO(conteudo))
    nomes = z.namelist()
    canais_ok: set[str] = set()
    conta = next((n for n in nomes if n.endswith("account-data.json")), None)
    if conta:
        dados = json.loads(z.read(conta))
        canais_ok = {uid for uid, c in (dados.get("channels") or {}).items()
                     if c.get("type") == "whatsapp" and str(c.get("public")) == CANAL_CLIENTES}
    por_tel: dict[str, list[list[dict[str, Any]]]] = {}
    for n in nomes:
        if not n.endswith("data.json") or n.endswith("account-data.json"):
            continue
        try:
            d = json.loads(z.read(n))
        except ValueError:
            continue
        if canais_ok and d.get("channel") not in canais_ok:
            continue
        tel = str((d.get("contact") or {}).get("phone") or "")
        if chave(tel):
            por_tel.setdefault(tel, []).append([m for m in d.get("messages") or [] if isinstance(m, dict)])
    return por_tel


def _ultimo_ts(conversas: list[list[dict[str, Any]]]) -> float:
    return max((_ts(m) for c in conversas for m in c), default=0.0)


def processar_lote(por_tel: dict[str, list[list[dict[str, Any]]]], extrair: Callable[[str], dict[str, Any]] | None = None,
                   salvar_fn: Callable[..., None] = salvar) -> None:
    """Monta e grava as fichas (em paralelo). Junta com os historicos do banco do mesmo numero."""
    extrair = extrair or Extrator()
    PROGRESSO.update({"rodando": True, "total": len(por_tel), "feitas": 0, "fichas": 0, "puladas": 0, "erros": 0,
                      "inicio": time.strftime("%d/%m %H:%M", time.gmtime(time.time() - 3 * 3600))})

    def um(tel: str) -> None:
        try:
            conversas = list(por_tel[tel])
            try:
                conversas += conversas_do_banco(tel)
            except Exception:  # noqa: BLE001
                pass
            ficha = montar_ficha(conversas, extrair)
            if ficha and not por_tel[tel]:  # so historicos do banco: completa a ficha que ja existe (ex.: do backup)
                ficha = {**(ficha_do_telefone(tel) or {}), **ficha}
            if ficha:
                salvar_fn(tel, ficha, len(conversas), _ultimo_ts(conversas))
                PROGRESSO["fichas"] += 1
            else:
                PROGRESSO["puladas"] += 1
        except Exception:
            log.exception("fichas: falha em um telefone")
            PROGRESSO["erros"] += 1
        finally:
            PROGRESSO["feitas"] += 1

    try:
        with ThreadPoolExecutor(max_workers=EM_PARALELO) as ex:
            list(ex.map(um, list(por_tel)))
    finally:
        PROGRESSO["rodando"] = False
        PROGRESSO["fim"] = time.strftime("%d/%m %H:%M", time.gmtime(time.time() - 3 * 3600))


def em_segundo_plano(alvo: Callable[[], None]) -> bool:
    if PROGRESSO.get("rodando"):
        return False
    PROGRESSO["rodando"] = True
    threading.Thread(target=alvo, daemon=True).start()
    return True


def importar_backup(conteudo: bytes) -> int:
    por_tel = conversas_do_backup(conteudo)
    em_segundo_plano(lambda: processar_lote(por_tel))
    return len(por_tel)


def gerar_do_banco() -> None:
    """Uma ficha para cada telefone que ja tem historico no banco."""
    import registro

    def rodar() -> None:
        with registro._conectar() as con:  # noqa: SLF001
            fones = [r[0] for r in con.execute("SELECT DISTINCT phone FROM historicos WHERE phone <> ''").fetchall()]
        processar_lote({f: [] for f in fones})

    em_segundo_plano(rodar)


def atualizar_telefone(telefone: str) -> None:
    """Chamado em 2o plano quando chega um historico novo: refaz a ficha daquele numero."""
    if not ligado() or not chave(telefone):
        return

    def rodar() -> None:
        try:
            conversas = conversas_do_banco(telefone)
            ficha = montar_ficha(conversas, Extrator())
            if ficha:
                antiga = ficha_do_telefone(telefone) or {}
                salvar(telefone, {**antiga, **ficha}, len(conversas), _ultimo_ts(conversas) or time.time())
        except Exception:
            log.exception("fichas: falha ao atualizar")

    threading.Thread(target=rodar, daemon=True).start()


# ---------- mensagens recentes do chat (a equipe falou antes deste atendimento) ----------
# Caso Priscila (14/12): a atendente perguntou na sexta se a profissional podia ir na segunda,
# concluiu o atendimento e hoje a cliente respondeu "Sim". A Mari comecou do zero.
# Aqui o agente le o fim do ultimo historico que o Aspa mandou na conclusao (webhook /aspa/historico).
DIAS_RECENTES = float(os.environ.get("AGENTE_DIAS_RECENTES", "7"))
_AUTOR_CLIENTE = ("customer", "contact")


def ultimas_mensagens(conversas: list[list[dict[str, Any]]], agora: float | None = None,
                      dias: float = DIAS_RECENTES, maximo: int = 6) -> list[dict[str, str]]:
    """Fim da conversa mais recente, se a ultima mensagem tem ate `dias` dias. Sem nada pessoal alem do texto."""
    agora = agora or time.time()
    melhor: list[dict[str, Any]] = []
    for c in conversas:
        msgs = [m for m in c if isinstance(m.get("content") or m.get("text"), str) and (m.get("content") or m.get("text")).strip()]
        if msgs and (not melhor or max(map(_ts, msgs)) > max(map(_ts, melhor))):
            melhor = msgs
    if not melhor:
        return []
    melhor = sorted(melhor, key=_ts)
    ultima = _ts(melhor[-1])
    if not ultima or agora - ultima > dias * 86400:
        return []
    out = []
    for m in melhor[-maximo:]:
        t = _ts(m)
        quando = time.strftime("%d/%m %H:%M", time.gmtime(t - 3 * 3600)) if t else ""
        texto = (m.get("content") or m.get("text") or "").strip()
        out.append({"de": "cliente" if (m.get("author") or "") in _AUTOR_CLIENTE else "equipe",
                    "quando": quando, "texto": texto[:500]})
    return out


def recentes_do_telefone(telefone: str) -> list[dict[str, str]]:
    """Fim do ultimo atendimento concluido deste numero (ate DIAS_RECENTES dias)."""
    import registro
    if not registro.ligado() or not chave(telefone):
        return []
    k = chave(telefone)
    try:
        with registro._conectar() as con:  # noqa: SLF001
            rows = con.execute("SELECT phone, payload FROM historicos WHERE right(regexp_replace(phone, '\\D', '', 'g'), 8) = %s "
                               "AND recebido > now() - make_interval(days => %s) ORDER BY id DESC LIMIT 3",
                               (k[-8:], int(DIAS_RECENTES) + 1)).fetchall()
    except Exception:
        log.exception("fichas: falha ao ler mensagens recentes")
        return []
    return ultimas_mensagens([_mensagens_do_payload(p) for ph, p in rows if chave(ph) == k])
