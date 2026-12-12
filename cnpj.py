"""Consulta publica de CNPJ (BrasilAPI, gratuita, sem chave) para clientes empresariais.

Quando o cliente escreve um CNPJ valido, o agente recebe razao social, nome fantasia, situacao,
atividade principal e bairro/cidade da sede, para nao perguntar de novo. Nao guarda o CNPJ,
socios, telefone, e-mail nem endereco completo. AGENTE_CNPJ=0 desliga.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

import httpx

log = logging.getLogger("cnpj")

TEMPO_S = float(os.environ.get("AGENTE_TEMPO_CNPJ_S", "4"))
_CACHE: dict[str, tuple[float, dict | None]] = {}
_TRAVA = threading.Lock()


def ligado() -> bool:
    return os.environ.get("AGENTE_CNPJ", "1") == "1"


def _buscar(cnpj: str) -> dict:
    r = httpx.get(f"https://brasilapi.com.br/api/cnpj/v1/{cnpj}", timeout=TEMPO_S)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return r.json()


def regime(dados: dict[str, Any]) -> str:
    """MEI, Simples Nacional, Lucro Presumido/Real ou outro; '' se a Receita nao informou."""
    if dados.get("opcao_pelo_mei") is True:
        return "MEI"
    if dados.get("opcao_pelo_simples") is True:
        return "Simples Nacional"
    hist = [h for h in (dados.get("regime_tributario") or []) if isinstance(h, dict) and h.get("forma_de_tributacao")]
    if hist:
        ult = max(hist, key=lambda h: int(h.get("ano") or 0))["forma_de_tributacao"]
        return " ".join(str(ult).split()).title().replace(" Do ", " do ").replace(" De ", " de ")
    if dados.get("opcao_pelo_simples") is False:
        return "Outro (fora do Simples)"
    return ""


def resumo(dados: dict[str, Any]) -> dict[str, Any] | None:
    """So o que ajuda a atender. Sem socios, contatos, CNPJ nem rua/numero."""
    if not dados:
        return None
    titulo = lambda v: " ".join(str(v or "").split()).title()[:120]  # noqa: E731
    r = {
        "razao_social": titulo(dados.get("razao_social")),
        "nome_fantasia": titulo(dados.get("nome_fantasia")),
        "situacao": str(dados.get("descricao_situacao_cadastral") or "").strip().lower(),
        "atividade": str(dados.get("cnae_fiscal_descricao") or "").strip()[:120],
        "porte": str(dados.get("porte") or dados.get("descricao_porte") or "").strip().lower(),
        "regime_tributario": regime(dados),
        "bairro_da_sede": titulo(dados.get("bairro")),
        "cidade_da_sede": titulo(dados.get("municipio")) + (f"/{dados['uf']}" if dados.get("uf") else ""),
    }
    return {k: v for k, v in r.items() if v} or None


def consultar(cnpj: str, buscar=None) -> dict[str, Any] | None:
    """Resumo da empresa, {} se o CNPJ nao existe, None se nao deu para consultar."""
    if not ligado() or len(cnpj) != 14:
        return None
    with _TRAVA:
        g = _CACHE.get(cnpj)
        if g and time.time() - g[0] < 86400:
            return g[1]
    try:
        dados = (buscar or _buscar)(cnpj)
    except Exception:
        log.warning("consulta de CNPJ indisponivel")
        return None
    r = resumo(dados) if dados else {}
    with _TRAVA:
        _CACHE[cnpj] = (time.time(), r)
    return r


def texto_para_o_modelo(r: dict[str, Any] | None) -> str:
    if r is None:
        return ""
    if not r:
        return "CNPJ informado pelo cliente: não encontrado na Receita. Confirme os números com o cliente, sem acusar erro."
    partes = [f"{k.replace('_', ' ')}: {v}" for k, v in r.items()]
    aviso = " Regime tributário é só para a equipe (proposta, contrato, nota): não comente com o cliente."
    if r.get("situacao") and r["situacao"] != "ativa":
        aviso += " A situação não é ativa: não comente com o cliente, só avise no resumo_para_equipe."
    return ("EMPRESA DO CNPJ INFORMADO (Receita Federal, via BrasilAPI): " + "; ".join(partes) + ". "
            "Use para não perguntar o nome da empresa nem o ramo de novo; o local do serviço pode ser outro "
            "endereço, então confirme onde será a limpeza." + aviso)
