"""Funcoes puras do leitor do Conexao: mascarar caminhos e descrever o FORMATO de um JSON.

O modo descoberta grava so o formato (chaves e tipos), nunca os valores: assim da para
escrever o leitor sem copiar dados de clientes ou profissionais.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

_ID = re.compile(r"(?<=/)(\d+|[0-9a-f]{8}-[0-9a-f-]{27,}|[0-9a-f]{24})(?=/|$)", re.I)


def caminho_mascarado(url: str) -> str:
    """https://api.x.com/prestadores/216379/editar?id=216379&q=ana -> /prestadores/{id}/editar?id&q"""
    partes = urlsplit(url)
    caminho = _ID.sub("{id}", partes.path or "/")
    nomes = sorted({k for k, _ in parse_qsl(partes.query, keep_blank_values=True)})
    return caminho + ("?" + "&".join(nomes) if nomes else "")


def forma(valor: Any, profundidade: int = 0, max_prof: int = 6) -> Any:
    """Descreve a estrutura sem os valores: {"nome": "texto", "itens": ["lista(12) de", {...}]}."""
    if profundidade > max_prof:
        return "..."
    if isinstance(valor, dict):
        return {str(k): forma(v, profundidade + 1, max_prof) for k, v in list(valor.items())[:80]}
    if isinstance(valor, list):
        if not valor:
            return "lista vazia"
        return [f"lista({len(valor)}) de", forma(valor[0], profundidade + 1, max_prof)]
    if isinstance(valor, bool):
        return "booleano"
    if isinstance(valor, (int, float)):
        return "numero"
    if valor is None:
        return "nulo"
    if isinstance(valor, str):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ][\d:.]+)?(Z|[+-]\d{2}:?\d{2})?", valor):
            return "data"
        return "texto"
    return type(valor).__name__


METODOS_LEITURA = {"GET", "HEAD", "OPTIONS"}
_LOGIN = re.compile(r"login|logon|auth|autentic|token|sess|signin|entrar|acesso", re.I)


def pode_passar(metodo: str, url: str, em_login: bool) -> bool:
    """Trava de seguranca: so leitura. A unica excecao e o POST do proprio login,
    e so enquanto o login esta acontecendo."""
    metodo = (metodo or "").upper()
    if metodo in METODOS_LEITURA:
        return True
    return bool(em_login and metodo == "POST" and _LOGIN.search(urlsplit(url).path or ""))
