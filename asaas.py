"""Leitura de cobrancas e notas fiscais no Asaas para o agente reenviar boleto,
Pix copia e cola ou o PDF da nota fiscal.

So le (GET): nao cria, nao altera e nao cancela nada. A chave fica na variavel
ASAAS_API_KEY do Railway (de preferencia so com permissao de leitura de Cobrancas,
Clientes e Notas fiscais: PAYMENT, CUSTOMER e INVOICE em READ) e ASAAS_AMBIENTE escolhe "sandbox" (padrao) ou "producao".

Seguranca: so libera cobranca quando o CPF/CNPJ informado existe no Asaas E o
telefone do WhatsApp bate com o celular ou telefone do cadastro. Caso contrario
a resposta e sempre a mesma ("nao_confere"), sem dizer se o CPF e cliente.

Docs: https://docs.asaas.com/reference/comece-por-aqui
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import httpx

log = logging.getLogger("agente_aspa.asaas")

URLS = {"sandbox": "https://api-sandbox.asaas.com/v3", "producao": "https://api.asaas.com/v3"}
PREFIXOS = {"sandbox": "$aact_hmlg_", "producao": "$aact_prod_"}
TEMPO_S = float(os.environ.get("ASAAS_TEMPO_S", "6"))
MAX_COBRANCAS = 5
MAX_NOTAS = 5
EM_ABERTO = ("PENDING", "OVERDUE")


def _ambiente() -> str:
    amb = (os.environ.get("ASAAS_AMBIENTE") or "sandbox").strip().lower()
    return "producao" if amb in ("producao", "produção", "production", "prod") else "sandbox"


def _chave() -> str:
    return (os.environ.get("ASAAS_API_KEY") or "").strip()


def ligado() -> bool:
    """Ligado so com chave do mesmo ambiente (evita usar chave de producao no sandbox e vice-versa)."""
    chave = _chave()
    if not chave:
        return False
    if not chave.startswith(PREFIXOS[_ambiente()]):
        log.error("ASAAS_API_KEY nao e do ambiente %s: integracao desligada", _ambiente())
        return False
    return True


def so_digitos(texto: str) -> str:
    return re.sub(r"\D", "", texto or "")


def cpf_valido(cpf: str) -> bool:
    d = so_digitos(cpf)
    if len(d) != 11 or d == d[0] * 11:
        return False
    for n in (9, 10):
        soma = sum(int(d[i]) * (n + 1 - i) for i in range(n))
        if (soma * 10 % 11) % 10 != int(d[n]):
            return False
    return True


def cnpj_valido(cnpj: str) -> bool:
    d = so_digitos(cnpj)
    if len(d) != 14 or d == d[0] * 14:
        return False
    pesos = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    for n in (12, 13):
        p = pesos if n == 12 else [6, *pesos]
        resto = sum(int(d[i]) * p[i] for i in range(n)) % 11
        if (0 if resto < 2 else 11 - resto) != int(d[n]):
            return False
    return True


def documento_valido(doc: str) -> bool:
    return cpf_valido(doc) or cnpj_valido(doc)


_DOC = re.compile(r"\d{3}\.?\d{3}\.?\d{3}-?\d{2}|\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}")


def documentos_no_texto(texto: str) -> list[str]:
    """CPFs/CNPJs validos escritos no texto, so digitos."""
    return [d for d in (so_digitos(m.group(0)) for m in _DOC.finditer(texto or "")) if documento_valido(d)]


def mascarar_documentos(texto: str) -> str:
    """Esconde CPF/CNPJ validos no texto guardado (historico e painel): 123.***.***-00."""
    def troca(m: re.Match) -> str:
        d = so_digitos(m.group(0))
        if not documento_valido(d):
            return m.group(0)
        return f"{d[:3]}.***.***-{d[-2:]}" if len(d) == 11 else f"{d[:2]}.***.***/****-{d[-2:]}"
    return _DOC.sub(troca, texto or "")


def telefone_confere(whatsapp: str, *cadastrados: str | None) -> bool:
    """Compara os ultimos 8 digitos (ignora +55, DDD com 0 e o 9 extra)."""
    w = so_digitos(whatsapp)[-8:]
    return len(w) == 8 and any(len(so_digitos(t)) >= 8 and so_digitos(t)[-8:] == w for t in cadastrados if t)


def _get(caminho: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    resp = httpx.get(
        URLS[_ambiente()] + caminho,
        params=params,
        headers={"access_token": _chave(), "User-Agent": "agente-maria-brasileira"},
        timeout=TEMPO_S,
    )
    resp.raise_for_status()
    return resp.json()


def buscar_cobrancas(documento: str, whatsapp: str) -> dict[str, Any]:
    """Cobrancas em aberto (a vencer e vencidas) e ultimas notas fiscais emitidas do
    cliente, se o telefone conferir.

    Retorna {"resultado": "ok", "cobrancas": [...], "notas": [...] | None} |
    {"resultado": "nao_confere"} | {"resultado": "falha"}. notas None = nao deu para
    consultar (ex.: chave sem permissao de notas fiscais); as cobrancas seguem valendo."""
    doc = so_digitos(documento)
    if not documento_valido(doc):
        return {"resultado": "nao_confere"}
    try:
        clientes = [c for c in _get("/customers", {"cpfCnpj": doc, "limit": 10}).get("data", [])
                    if not c.get("deleted")]
        donos = [c for c in clientes if telefone_confere(whatsapp, c.get("mobilePhone"), c.get("phone"))]
        if not donos:
            log.info("asaas: documento sem cadastro ou telefone nao confere (clientes=%d)", len(clientes))
            return {"resultado": "nao_confere"}
        cobrancas: list[dict[str, Any]] = []
        for dono in donos:
            for status in EM_ABERTO:
                dados = _get("/payments", {"customer": dono["id"], "status": status, "limit": 20})
                cobrancas += [p for p in dados.get("data", []) if not p.get("deleted")]
    except Exception:
        log.exception("asaas: falha ao buscar cobrancas")
        return {"resultado": "falha"}
    cobrancas.sort(key=lambda p: p.get("dueDate") or "")
    notas: list[dict[str, Any]] | None = []
    try:
        for dono in donos:
            dados = _get("/invoices", {"customer": dono["id"], "status": "AUTHORIZED", "limit": 20})
            notas += [n for n in dados.get("data", []) if n.get("pdfUrl")]
        notas.sort(key=lambda n: n.get("effectiveDate") or "", reverse=True)  # mais recentes primeiro
    except Exception:
        log.exception("asaas: falha ao buscar notas fiscais (chave sem permissao INVOICE?)")
        notas = None
    return {"resultado": "ok", "notas": None if notas is None else [
        {
            "numero_nf": str(n.get("number") or ""),
            "valor": n.get("value"),
            "emissao": n.get("effectiveDate") or "",
            "descricao": (n.get("serviceDescription") or "")[:80],
            "link_pdf": n.get("pdfUrl") or "",
        }
        for n in notas[:MAX_NOTAS]
    ], "cobrancas": [
        {
            "id": p.get("id"),
            "valor": p.get("value"),
            "numero": str(p.get("invoiceNumber") or ""),
            "vencimento": p.get("dueDate") or "",
            "descricao": (p.get("description") or "")[:80],
            "vencida": p.get("status") == "OVERDUE",
            "forma": p.get("billingType") or "",
            "link_boleto": p.get("bankSlipUrl") or "",
            "link_fatura": p.get("invoiceUrl") or "",
        }
        for p in cobrancas[:MAX_COBRANCAS]
    ]}


def linha_digitavel(cobranca_id: str) -> str:
    return _get(f"/payments/{cobranca_id}/identificationField").get("identificationField") or ""


def pix_copia_e_cola(cobranca_id: str) -> str:
    return _get(f"/payments/{cobranca_id}/pixQrCode").get("payload") or ""


def diagnostico(documento: str = "") -> dict[str, Any]:
    """Para conferir a configuracao sem expor dados: mostra se a chave funciona e, com um
    CPF/CNPJ, quantos cadastros e cobrancas existem por status e o final dos telefones."""
    amb = _ambiente()
    chave = _chave()
    info: dict[str, Any] = {
        "ambiente": amb,
        "chave_configurada": bool(chave),
        "chave_e_do_ambiente": chave.startswith(PREFIXOS[amb]) if chave else False,
        "ligado": ligado(),
    }
    if not info["ligado"]:
        return info
    try:
        info["clientes_na_conta"] = _get("/customers", {"limit": 1}).get("totalCount")
    except Exception as e:  # noqa: BLE001
        info["erro_ao_acessar"] = str(e)[:200]
        resp = getattr(e, "response", None)
        if resp is not None:
            info["http_status"] = resp.status_code
            try:
                erros = (resp.json() or {}).get("errors") or []
                info["motivo_asaas"] = "; ".join(f"{x.get('code', '')}: {x.get('description', '')}" for x in erros)[:300]
            except Exception:  # noqa: BLE001
                info["motivo_asaas"] = (resp.text or "")[:300]
        return info
    doc = so_digitos(documento)
    if doc:
        info["documento_valido"] = documento_valido(doc)
        try:
            clientes = _get("/customers", {"cpfCnpj": doc, "limit": 10}).get("data", [])
            info["cadastros"] = []
            for c in clientes:
                por_status: dict[str, int] = {}
                for p in _get("/payments", {"customer": c["id"], "limit": 100}).get("data", []):
                    por_status[p.get("status", "?")] = por_status.get(p.get("status", "?"), 0) + 1
                try:
                    notas = _get("/invoices", {"customer": c["id"], "limit": 100}).get("totalCount")
                except Exception as e:  # noqa: BLE001
                    notas = f"erro: {str(e)[:80]}"
                info["cadastros"].append({
                    "removido": bool(c.get("deleted")),
                    "celular_final": so_digitos(c.get("mobilePhone") or "")[-4:],
                    "telefone_final": so_digitos(c.get("phone") or "")[-4:],
                    "cobrancas_por_status": por_status,
                    "notas_fiscais": notas,
                })
        except Exception as e:  # noqa: BLE001
            info["erro_na_consulta"] = str(e)[:200]
    return info
