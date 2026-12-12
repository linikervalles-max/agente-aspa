"""Contrato pelo WhatsApp (pedido da De 12/12): o cliente (ou a prestadora) diz "pode enviar o contrato";
o agente mostra o que ja sabe (com dado sensivel mascarado), pede so o que falta e, com a confirmacao,
gera o documento do modelo na Clicksign e envia para assinatura sozinho (decisao da De). A equipe recebe
o aviso no quadro-resumo.

Pacotes (De 12/12: a prestadora assina varios termos e contratos; a empresa tem o pacote dela):
CLICKSIGN_PACOTE_CLIENTE e CLICKSIGN_PACOTE_PRESTADORA = nomes dos modelos (como aparecem em /contratos)
separados por ";". Todos vao no MESMO envelope. CLICKSIGN_MODELO_* (um so) continua valendo.
Envio (CLICKSIGN_ENVIO): "link" (padrao) = a Clicksign nao avisa e o agente manda o link de assinatura
pelo proprio WhatsApp; "email" = a Clicksign manda por e-mail; "whatsapp" = a Clicksign manda pelo WhatsApp
dela (so se o plano permitir).
AGENTE_CONTRATO=0 desliga o gatilho.
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from typing import Any, Callable

log = logging.getLogger("contrato")

GATILHO = re.compile(
    r"(pode(mos)?|quero|vamos|bora|j[aá] pode)\s+(me\s+)?(enviar|mandar|fechar|assinar)\s+(o\s+)?contrato|"
    r"\b(envia|envie|manda|mande)\s+(o\s+)?contrato|\bcontrato\s+(para|pra)\s+assinar", re.IGNORECASE)
CONFIRMA = re.compile(r"^\s*(sim|s|isso|correto|certo|confirmo|confirmado|est[aá] certo|tudo certo|ok|pode enviar|"
                      r"pode mandar|perfeito|pode)\b", re.IGNORECASE)
DESISTE = re.compile(r"\b(cancela|cancelar|desisto|n[aã]o quero mais|deixa pra l[aá]|depois eu vejo)\b", re.IGNORECASE)

# Gatilho e NOSSO (De 12/12): o agente pergunta algo como "Podemos enviar o contrato?" (qualquer redacao)
# e o cliente responde que sim.
PERGUNTA_CONTRATO = re.compile(r"contrato[^?]*\?|(envi|mand|ger|prepar|segu|prossig)\w*[^?]*contrato[^?]*\?", re.IGNORECASE)
POSITIVO = re.compile(r"^\s*(sim|s|pode|podem|pode sim|claro|com certeza|isso|ok|okay|beleza|perfeito|quero|"
                      r"manda|mande|envia|envie|vamos|bora|fechado|positivo|certo|t[aá] [oó]timo|[oó]timo)\b", re.IGNORECASE)


def disparou(ultima_do_agente: str, texto: str) -> bool:
    """Cliente respondeu que sim a uma pergunta nossa sobre enviar o contrato, ou pediu o contrato."""
    if GATILHO.search(texto or ""):
        return True
    return bool(PERGUNTA_CONTRATO.search(ultima_do_agente or "")) and bool(POSITIVO.search(texto or "")) \
        and not DESISTE.search(texto or "") and not re.match(r"^\s*n[aã]o\b", texto or "", re.IGNORECASE)


SENSIVEIS = ("cpf", "cnpj", "documento", "rg", "nascimento", "email", "e_mail", "telefone", "celular")


def ligado() -> bool:
    return os.environ.get("AGENTE_CONTRATO", "1") == "1"


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")


def rotulo(campo: str) -> str:
    return campo.replace("_", " ").strip().capitalize()


def pacote(publico: str) -> list[str]:
    """Modelos do pacote de assinatura do publico (cliente/empresa ou prestadora)."""
    suf = "PRESTADORA" if publico == "prestadora" else "CLIENTE"
    bruto = os.environ.get(f"CLICKSIGN_PACOTE_{suf}") or os.environ.get(f"CLICKSIGN_MODELO_{suf}", "")
    vistos: list[str] = []
    for n in re.split(r"[;\n|]", bruto):
        n = n.strip()
        if n and n not in vistos:
            vistos.append(n)
    return vistos


def nome_do_modelo(publico: str) -> str:
    """Nome do pacote para mensagens e para saber se esta configurado ('' = desligado)."""
    return " + ".join(pacote(publico))


def campos_do_pacote(nomes: list[str], modelos: dict[str, dict]) -> list[str]:
    campos: list[str] = []
    for n in nomes:
        for c in modelos[n].get("campos") or []:
            if c not in campos:
                campos.append(c)
    return campos


def auto_preencher(campos: list[str], ctx: dict[str, Any], phone: str) -> dict[str, str]:
    """Valores que ja sabemos, pelo nome do campo do modelo."""
    p = {**(ctx.get("conhecidos") or {}), **{k: v for k, v in (ctx.get("pedido") or {}).items() if v}}
    emp = ctx.get("empresa_cnpj") or {}
    doc = (ctx.get("cobranca") or {}).get("doc_informado") or ""
    nome = ctx.get("cliente_nome") or p.get("nome") or ""
    fontes = {
        "razao_social": emp.get("razao_social") or p.get("empresa"), "empresa": emp.get("razao_social") or p.get("empresa"),
        "nome_fantasia": emp.get("nome_fantasia"), "regime_tributario": emp.get("regime_tributario"),
        "regime": emp.get("regime_tributario"), "enquadramento": emp.get("regime_tributario"),
        "enquadramento_tributario": emp.get("regime_tributario"), "porte": emp.get("porte"), "cnpj": doc if len(doc) == 14 else "",
        "cpf": doc if len(doc) == 11 else "", "cpf_cnpj": doc, "documento": doc,
        "nome": nome, "nome_cliente": nome, "contratante": emp.get("razao_social") or nome, "nome_completo": "",
        "endereco": p.get("endereco"), "endereco_servico": p.get("endereco"), "bairro": p.get("bairro"),
        "cidade": p.get("cidade"), "servico": p.get("servico"), "tipo_servico": p.get("servico"),
        "carga_horaria": p.get("tamanho"), "turno": p.get("turno"), "data_inicio": p.get("data_desejada"),
        "inicio": p.get("data_desejada"), "data": p.get("data_desejada"), "unidade": p.get("unidade"),
        "telefone": phone[-11:] if phone else "", "celular": phone[-11:] if phone else "", "whatsapp": phone[-11:] if phone else "",
    }
    out = {}
    for c in campos:
        v = fontes.get(_norm(c))
        if v not in (None, ""):
            out[c] = str(v)
    return out


def mascarar(campo: str, valor: str) -> str:
    n = _norm(campo)
    d = re.sub(r"\D", "", valor)
    if n in ("cpf", "cnpj", "cpf_cnpj", "documento", "rg") and len(d) >= 6:
        return d[:2] + "*" * (len(d) - 4) + d[-2:]
    if "email" in n and "@" in valor:
        u, dom = valor.split("@", 1)
        return u[:2] + "***@" + dom
    if n in ("telefone", "celular", "whatsapp") and len(d) >= 8:
        return "(**) *****-" + d[-4:]
    if "endereco" in n:
        partes = [x.strip() for x in valor.split(",")]
        rua = partes[0]
        return (rua[:9] + "***" if len(rua) > 9 else rua) + (", " + ", ".join(partes[2:]) if len(partes) > 2 else "")
    if "nascimento" in n:
        return "**/**/" + valor[-4:]
    return valor


def resumo_para_cliente(campos: list[str], valores: dict[str, str]) -> str:
    linhas = [f"• {rotulo(c)}: {mascarar(c, valores[c])}" for c in campos if valores.get(c)]
    return "\n".join(linhas)


def modo_envio() -> str:
    """link (padrao): nos mandamos o link pelo WhatsApp do agente; email; whatsapp (recurso do plano Clicksign)."""
    m = os.environ.get("CLICKSIGN_ENVIO", "link").strip().lower()
    return m if m in ("link", "email", "whatsapp") else "link"


def por_whatsapp() -> bool:
    return modo_envio() == "whatsapp"


def faltando(campos: list[str], valores: dict[str, str], sig: dict[str, str]) -> list[str]:
    f = [c for c in campos if not valores.get(c)]
    if len((sig.get("nome") or "").split()) < 2:
        f.append("nome completo de quem vai assinar")
    if not sig.get("email") and not por_whatsapp():
        f.append("e-mail de quem vai assinar")
    return f


ESQUEMA = {"type": "object", "additionalProperties": False,
           "properties": {"valores": {"type": "object", "additionalProperties": {"type": "string"}},
                          "assinante_nome": {"type": "string"}, "assinante_email": {"type": "string"}},
           "required": ["valores", "assinante_nome", "assinante_email"]}


def extrator_padrao(cliente: Any = None) -> Callable[[list[str], str], dict]:
    def extrair(campos: list[str], texto: str) -> dict:
        nonlocal cliente
        if cliente is None:
            import anthropic
            cliente = anthropic.Anthropic()
        r = cliente.messages.create(
            model=os.environ.get("FICHAS_MODELO", "claude-haiku-5-5"), max_tokens=600,
            output_config={"format": {"type": "json_schema", "schema": ESQUEMA}},
            system=("Extraia da mensagem do cliente os valores para preencher um contrato. Use exatamente os nomes "
                    "de campo pedidos como chaves em 'valores' e só inclua o que estiver escrito claramente. "
                    "assinante_nome = nome completo de quem assina, assinante_email = e-mail; vazio se não houver."),
            messages=[{"role": "user", "content": f"Campos: {json.dumps(campos, ensure_ascii=False)}\n\nMensagem: {texto}"}])
        return json.loads(next(b.text for b in r.content if getattr(b, "type", "") == "text"))
    return extrair


def passo(ctx: dict[str, Any], texto: str, phone: str, publico: str, modelos: dict[str, dict],
          extrair: Callable[[list[str], str], dict], criar_e_enviar: Callable[..., dict],
          ultima_do_agente: str = "") -> dict[str, Any] | None:
    """Uma mensagem do fluxo. None = nao e assunto de contrato (segue o agente normal).
    Devolve {"mensagens": [...], "fim": bool, "resumo": str} ."""
    c = ctx.get("contrato") or {}
    if c.get("etapa") in (None, "enviado", "cancelado", "falhou"):
        if not disparou(ultima_do_agente, texto):
            return None
        nomes = pacote(publico)
        sem = [n for n in nomes if n not in modelos]
        if not nomes or sem:
            return {"mensagens": ["Perfeito! Vou pedir para a equipe preparar o contrato e te enviar por aqui."], "fim": True,
                    "resumo": "Pediu o contrato, mas o pacote da Clicksign não está configurado"
                              + (f" (modelo não encontrado: {', '.join(sem)})" if sem else
                                 " (CLICKSIGN_PACOTE_CLIENTE / _PRESTADORA)") + ". Enviar manualmente."}
        nome_m = " + ".join(nomes)
        campos = campos_do_pacote(nomes, modelos)
        valores = auto_preencher(campos, ctx, phone)
        sig = {"nome": ctx.get("cliente_nome") if len(str(ctx.get("cliente_nome") or "").split()) >= 2 else "", "email": ""}
        c = ctx["contrato"] = {"etapa": "coletando", "modelo": nome_m, "pacote": nomes, "campos": campos, "valores": valores, "assinante": sig}
        partes = ["Perfeito! Para gerar o contrato, confira o que já tenho:"]
        r = resumo_para_cliente(campos, valores)
        if r:
            partes[0] += "\n" + r
        falta = faltando(campos, valores, sig)
        if falta:
            return {"mensagens": [partes[0], "Me envie, por favor: " + "; ".join(rotulo(x) if "_" in x else x for x in falta) + "."],
                    "fim": False}
        c["etapa"] = "confirmar"
        return {"mensagens": [partes[0], "Está tudo certo? Se sim, já envio o contrato para assinatura."], "fim": False}

    if DESISTE.search(texto or ""):
        c["etapa"] = "cancelado"
        return {"mensagens": ["Tudo bem, não vou enviar o contrato agora. Se mudar de ideia, é só me avisar."], "fim": False}

    campos, valores, sig = c["campos"], c["valores"], c["assinante"]
    if c["etapa"] == "confirmar" and CONFIRMA.search(texto or "") and not faltando(campos, valores, sig):
        try:
            r = criar_e_enviar(c.get("pacote") or [c["modelo"]], valores, sig, phone)
        except Exception as e:  # noqa: BLE001
            log.warning("contrato: falha na Clicksign: %s", e)
            c["etapa"] = "falhou"
            return {"mensagens": ["Tive um problema para gerar o contrato agora. A equipe vai te enviar por aqui."], "fim": True,
                    "resumo": f"Contrato NÃO gerado (erro na Clicksign: {str(e)[:150]}). Dados conferidos pelo cliente; enviar manualmente."}
        c["etapa"], c["envelope_id"] = "enviado", r.get("envelope_id")
        varios = len(c.get("pacote") or []) > 1
        oque = "os documentos" if varios else "o contrato"
        if r.get("link"):
            msgs = [f"Pronto! Aqui está o link para assinar {oque}:\n{r['link']}",
                    "A Clicksign vai pedir um código enviado ao seu e-mail para confirmar a assinatura."]
        else:
            onde = "aqui no WhatsApp" if r.get("via") == "whatsapp" or (not r.get("via") and por_whatsapp()) \
                else f"o e-mail {mascarar('email', sig['email'])}"
            msgs = [f"Pronto! Enviei {oque} para assinatura por {onde}. É só abrir o link da Clicksign e assinar."]
        return {"mensagens": msgs,
                "fim": True, "resumo": f"Contrato ({c['modelo']}) gerado e enviado para assinatura pela Clicksign "
                                       f"(envelope {r.get('envelope_id')}). Acompanhar em /contratos."}

    # coletando (ou correcao na confirmacao): extrai o que o cliente mandou
    pedir = [x for x in campos if not valores.get(x)] if c["etapa"] == "coletando" else list(campos)
    try:
        achado = extrair(pedir, texto or "")
    except Exception:
        log.exception("contrato: extracao falhou")
        achado = {"valores": {}, "assinante_nome": "", "assinante_email": ""}
    for k, v in (achado.get("valores") or {}).items():
        if k in campos and str(v).strip():
            valores[k] = str(v).strip()[:200]
    if len((achado.get("assinante_nome") or "").split()) >= 2:
        sig["nome"] = achado["assinante_nome"].strip()[:120]
    if "@" in (achado.get("assinante_email") or ""):
        sig["email"] = achado["assinante_email"].strip()[:120]
    falta = faltando(campos, valores, sig)
    if falta:
        c["etapa"] = "coletando"
        return {"mensagens": ["Obrigado! Ainda preciso de: " + "; ".join(rotulo(x) if "_" in x else x for x in falta) + "."],
                "fim": False}
    c["etapa"] = "confirmar"
    r = resumo_para_cliente(campos, valores)
    return {"mensagens": [("Confira, por favor:\n" + r + f"\n• Assinatura: {sig['nome']}" + (f" ({mascarar('email', sig['email'])})" if sig.get("email") else "")).strip(),
                          "Está tudo certo? Se sim, já envio o contrato para assinatura."], "fim": False}
