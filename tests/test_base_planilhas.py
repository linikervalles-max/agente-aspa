"""Planilhas do Conexão (clientes, profissionais, CSAT): só campos permitidos, sem documentos."""

import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ["AGENTE_CLIMA"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import openpyxl  # noqa: E402

import base_planilhas as b  # noqa: E402
from agente import AgenteAspa, quadro_resumo  # noqa: E402


def xlsx(linhas):
    wb = openpyxl.Workbook()
    for r in linhas:
        wb.active.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


CLIENTES = xlsx([
    ["Situação", "Nome", "CPF", "CNPJ", "Telefone principal", "Email", "Endereço principal", "Complemento",
     "Data de nascimento", "Como conheceu Maria Brasileira", "Gênero", "Animais de estimação", "Rota", "Imóvel",
     "Locais de atendimento", "Data de cadastro", "Data do ultimo atendimento", "Data do primeiro atendimento"],
    ["Ativo", "Ana Maria Souza", "529.982.247-25", None, "(31) 99999-0000", "ana@x.com", "Rua X, 1", "apto 2",
     "01/02/1980", "Google", "Feminino", "Cachorro", None, "Apto 2 quartos", "Residencial, Apto, Rua Per, 10, Sion, Belo Horizonte - MG\n",
     "01/01/2026", "10/11/2026", "05/01/2026"],
    ["Total de registros:", None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None, None],
])
PROF = xlsx([
    ["Nome", "CPF/CNPJ", "RG", "Tipo", "Tempo do primeiro atendimento", "Habilidade", "Preferência de serviço", "Situação",
     "Telefone fixo", "Telefone celular", "Endereço", "Data de nascimento", "E-mail", "Motivo de inativação"],
    ["Evelyn Silva", "111.444.777-35", "MG123", "Agenciado", "3 meses", "Limpeza, Limpeza + Passadeira", None, "Ativo",
     None, "(31) 98888-7777", "Rua Y, 20, Vista Alegre, Belo Horizonte/MG", "02/03/1990", "e@x.com", "pessoal"],
    ["Total", None, None, None, None, None, None, None, None, None, None, None, None, None],
])
CSAT = xlsx([
    [None] * 14,
    ["Tipo", "Atendimento", "Contratação", "Cliente", "Tipo de cliente", "Telefone", "Profissionais", "Serviços",
     "Data do atendimento", "Data da resposta", "Nota", "Uniformizada", "Carga horária", "Comentário"],
    ["Prestação", "1", "Avulso", "Ana", "PF", "(31) 99999-0000", "Evelyn Silva", "Limpeza", "05/11/2026", "06/11/2026", "5", "Sim", "Sim", "Excelente!"],
    ["Prestação", "2", "Avulso", "Ana", "PF", "(31) 99999-0000", "Rita Lima", "Limpeza", "07/11/2026", "08/11/2026", "2", "Sim", "Sim", "Deixou a desejar, ficou sujo"],
    ["Prestação", "3", "Avulso", "Ana", "PF", "(31) 99999-0000", "Vanusa Cunha", "Limpeza", "09/11/2026", "10/11/2026", "1", "Sim", "Sim", "Gostamos muito da Vanusa!"],
])


def test_clientes_sem_documentos():
    tipo, regs = b.ler(CLIENTES)
    assert tipo == "clientes" and len(regs) == 1
    r = regs[0]
    assert r["chave"] == "3199990000"
    texto = json.dumps(r, ensure_ascii=False)
    for proibido in ("529.982", "ana@x.com", "1980", "Feminino", "Souza"):
        assert proibido not in texto
    assert r["dados"]["nome"] == "Ana" and r["dados"]["animais"] == "Cachorro"
    assert r["dados"]["ultimo_atendimento"] == "10/11/2026" and "Sion" in r["dados"]["locais"][0]


def test_profissionais_so_primeiro_nome_e_bairro():
    tipo, regs = b.ler(PROF)
    assert tipo == "profissionais" and [x["dados"]["primeiro_nome"] for x in regs] == ["Evelyn"]
    texto = json.dumps(regs, ensure_ascii=False)
    for proibido in ("111.444", "MG123", "98888", "Rua Y", "1990", "e@x.com", "pessoal", "Silva"):
        assert proibido not in texto
    assert "Vista Alegre" in regs[0]["dados"]["bairro_cidade"]


def test_csat_sinais():
    tipo, regs = b.ler(CSAT)
    assert tipo == "csat"
    assert [(r["profissional"], r["sinal"]) for r in regs] == [("Evelyn", "elogio"), ("Rita", "reclamacao"), ("Vanusa", "divergente")]
    base = {"cadastro": {"nome": "Ana"}, "csat": regs}
    m = b.para_o_modelo(base)
    assert m["profissionais_elogiadas"] == ["Evelyn"] and m["profissionais_a_evitar"] == ["Rita"]
    assert "comentario" not in json.dumps(m) and "sujo" not in json.dumps(m, ensure_ascii=False)
    avisos = b.linhas_para_atendente(base)
    assert len(avisos) == 2 and "sujo" in avisos[0] and "não batem" in avisos[1]


class Modelo:
    def __init__(self):
        self.chamadas = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.chamadas.append(kw)
        d = {"mensagens": ["Olá, Ana!"], "destino": "continuar", "resumo_para_equipe": "", "pedido": {},
             "consulta_mapa": {"tipo": "", "origem": "", "destino": ""},
             "consulta_cobranca": {"acao": "", "cpf_cnpj": "", "numero": 0, "forma": "", "envios": []}}
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(d))])


def test_agente_ve_elogiadas_e_evitar_sem_comentario(monkeypatch):
    regs = b.ler(CSAT)[1]

    class Base:
        def do_telefone(self, phone):
            return {"cadastro": {"nome": "Ana"}, "csat": regs}
    modelo = Modelo()
    ag = AgenteAspa(cliente=modelo, documento="doc", verificar_area=lambda c: {}, clima=None, mapas=lambda *a: "",
                    fichas=SimpleNamespace(ficha_do_telefone=lambda p: {}), base=Base())
    ag.processar({"message": {"type": "text", "text": "oi"}, "phone": "5531999990000", "context": None})
    texto = json.dumps(modelo.chamadas[0]["messages"], ensure_ascii=False)
    assert "profissionais_a_evitar" in texto and "Rita" in texto and "sujo" not in texto
    monkeypatch.setattr(b, "do_telefone", lambda p: {"cadastro": {}, "csat": regs})
    q = quadro_resumo({"pedido": {}}, "orcamento", "5531999990000")
    assert "CSAT Reclamação: Rita" in q


def test_tela_de_volume_monta_tabela_e_percentuais():
    import servidor
    v = {p: {"conversas": 10, "clientes": 8, "passadas_para_equipe": 4, "resolvidas_pelo_agente": 5, "em_andamento": 1,
             "mensagens_clientes": 40, "mensagens_agente": 45} for p in ("hoje", "7 dias", "30 dias")}
    v["destinos_30_dias"] = {"orcamento": 3, "humano": 1}
    v["por_dia"] = [("2026-12-10", 4), ("2026-12-11", 6)]
    h = servidor._html_volume(v)
    assert "Resolvidas pelo agente" in h and "5 (50%)" in h and "4 (40%)" in h and "Orçamento" in h and "11/12" in h


def test_mesmo_telefone_em_dois_cadastros_fica_o_ativo_mais_recente():
    regs = [{"chave": "31987654321", "dados": {"nome": "Vanesa", "situacao": "Ativo", "ultimo_atendimento": "14/03/2025"}},
            {"chave": "31987654321", "dados": {"nome": "VW Ltda", "situacao": "Inativo", "ultimo_atendimento": "30/01/2026"}},
            {"chave": "31911112222", "dados": {"nome": "Ana", "situacao": "Inativo", "ultimo_atendimento": "15/07/2024"}},
            {"chave": "31911112222", "dados": {"nome": "Ana", "situacao": "Inativo", "ultimo_atendimento": "27/04/2025"}}]
    out = {r["chave"]: r["dados"] for r in b._um_por_telefone(regs)}
    assert out["31987654321"]["nome"] == "Vanesa"
    assert out["31987654321"]["outros_cadastros_no_mesmo_telefone"] == ["VW Ltda"]
    assert out["31911112222"]["ultimo_atendimento"] == "27/04/2025"
