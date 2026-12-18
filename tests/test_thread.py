import json

import agente


def test_thread_lista_json():
    t = json.dumps([{"from": "contact", "text": "Quero limpeza amanhã"},
                    {"from": "agent", "text": "Qual o bairro?"},
                    {"fromMe": False, "body": "Savassi"}])
    out = agente.texto_da_thread(t)
    assert out.splitlines() == ["Cliente: Quero limpeza amanhã", "Equipe/Mari: Qual o bairro?", "Cliente: Savassi"]


def test_thread_objeto_e_texto():
    t = json.dumps({"messages": [{"author": {"type": "user"}, "content": "Oi"}]})
    assert agente.texto_da_thread(t) == "Cliente: Oi"
    assert agente.texto_da_thread("Cliente: oi\nAtendente: bom dia") == "Cliente: oi\nAtendente: bom dia"
    assert agente.texto_da_thread("") == ""
    assert len(agente.texto_da_thread("x" * 9000)) == 6000


def test_thread_vai_ao_modelo_e_nao_cumprimenta():
    ctx = {"historico": [], "pedido": {}, "_thread_aspa": "Atendente: valor é R$ 200"}
    msgs = agente._montar_mensagens(ctx, [{"type": "text", "text": "ok"}])
    tudo = json.dumps(msgs, ensure_ascii=False)
    assert "PRIMEIRO contato" not in tudo and "não cumprimente de novo" in tudo.lower() or "NÃO cumprimente" in tudo


def test_thread_com_anexo_sem_texto():
    from agente import texto_da_thread
    t = texto_da_thread('[{"from": "client", "text": "segue"}, {"from": "agent", "media": {"url": "x.pdf"}}]')
    assert t.splitlines() == ["Cliente: segue", "Equipe/Mari: [anexo]"]
