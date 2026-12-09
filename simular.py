"""Conversa de teste no terminal, imitando o Aspa (nada vai para clientes).

    python simular.py

Cada linha digitada vira uma mensagem do cliente. Comandos:
    /foto <url>   envia uma foto (link público)
    /audio        simula um áudio
    /reiniciar    começa uma conversa nova
    /sair
Precisa de credencial da API da Anthropic (ant auth login ou ANTHROPIC_API_KEY).
"""

import json
import time

from agente import AgenteAspa


def main() -> None:
    agente = AgenteAspa()
    contexto = None
    print("Simulador do agente. Digite como se fosse o cliente.\n")
    while True:
        try:
            linha = input("cliente> ").strip()
        except EOFError:
            break
        if not linha:
            continue
        if linha == "/sair":
            break
        if linha == "/reiniciar":
            contexto = None
            print("(nova conversa)\n")
            continue
        if linha.startswith("/foto "):
            message = {"type": "midia", "text": "", "attachment": linha[6:].strip()}
        elif linha == "/audio":
            message = {"type": "audio", "text": "", "attachment": "https://exemplo.invalid/audio.ogg"}
        else:
            message = {"type": "text", "text": linha, "attachment": None}

        inicio = time.monotonic()
        saida = agente.processar({"message": message, "phone": "5531900000000", "context": contexto})
        for m in saida["messages"]:
            print(f"agente> {m['text']}")
        print(f"        ({time.monotonic() - inicio:.1f}s)")
        if "variable" in saida:
            print(f"        >> TRANSFERIDO: {saida['variable']}")
            print("        >> resumo: " + saida["context"].get("resumo_para_equipe", ""))
            print("        >> pedido: " + json.dumps(saida["context"]["pedido"], ensure_ascii=False))
            contexto = None
            print("(conversa encerrada; a próxima mensagem começa outra)\n")
        else:
            contexto = saida["context"]


if __name__ == "__main__":
    main()
