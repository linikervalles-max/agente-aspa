"""Fase 2 do leitor: transformacoes, coleta com API falsa (formatos iguais aos da descoberta)
e gravacao num Postgres temporario (so roda se houver o Postgres instalado na maquina)."""

from __future__ import annotations

import glob
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "leitor"))
os.environ.setdefault("CONEXAO_INTERVALO_S", "0")

import sincronizar as s  # noqa: E402
from rotina import Rotina  # noqa: E402

HOJE = date(2026, 12, 10)


def _os(id_, status, cliente_tel="(31) 99876-5432", data="2026-12-11"):
    return {"id": id_, "code": f"OS{id_}", "client_id": 9, "address_id": 70, "zone_id": 3, "service_id": 1,
            "status": status, "virtual_status": 1, "payment_status": 0, "quantity_provider": 1, "hour": "08:00",
            "date_attendance": data, "start_time": "08:00:00", "shifts": [{"id": 1, "name": "Manhã"}],
            "client": {"id": 9, "name": "Empresa X", "phone1": cliente_tel},
            "service": {"id": 1, "name": "Diária 8h"},
            "providers": [{"provider_id": 7, "confirmation_status": 1,
                           "provider": {"id": 7, "name": "Ana Souza", "service_preference": 1}}]}


SEMANA = [{"id": 7, "name": "Ana Souza", "smoker": False, "pets_fears": None, "driver_licenses": [],
           "service_preference": 1, "contract_type": 1,
           "provider_availability": [{"sun": [], "mon": [1, 2], "tue": [1], "wed": [], "thu": [2], "fri": [1],
                                      "sat": []}],
           "provider_absence": [{"date_start": "2026-12-20", "date_end": "2026-12-22", "shift": 1, "active": True},
                                {"date_start": "2026-11-01", "date_end": "2026-11-02", "shift": 1, "active": True}]}]


class ApiFalsa:
    def __init__(self, clientes=3, por_pagina=2, filtro_ignorado=False):
        self.chamadas = []
        self.clientes = [{"id": 100 + i, "name": f"Cliente {i}", "type": "PJ", "corporate_name": None,
                          "phone1": f"(31) 9988{i:01d}-00{i:02d}", "extra_phones": [{"phone": "31 3333-000%d" % i}],
                          "accepts_smoker_provider": False, "pets": None, "status": {"name": "Ativo"},
                          "cpf": "111.111.111-11", "email": "x@y"} for i in range(clientes)]
        self.por_pagina = por_pagina
        self.filtro_ignorado = filtro_ignorado
        self.expirar_uma_vez = False

    def __call__(self, caminho, params):
        self.chamadas.append((caminho, dict(params)))
        if self.expirar_uma_vez:
            self.expirar_uma_vez = False
            return 401, {"error": "expired"}
        if caminho.endswith("/order_services"):
            st = int(params["filter[status]"])
            itens = {6: [_os(1, 6, data="2026-12-10")], 1: [_os(2, 1), _os(3, 1, data="2027-02-01")],
                     2: [_os(4, 2)]}[st]
            return 200, {"data": itens, "meta": {"page": {"number": 1, "last": 1, "size": 50}}}
        if caminho.endswith("/weekly_schedule"):
            return 200, SEMANA
        if caminho.endswith("/providers"):
            return 200, {"data": [{"id": 7, "name": "Ana Souza", "skills": [{"skill": {"name": "Passadeira"}}],
                                   "city": {"name": "Contagem"}, "address_district": "Eldorado",
                                   "contract_type": {"name": "Agenciado"}, "phone1": "31999990000",
                                   "business_unit_providers": [{"status": {"name": "Ativo"}}]}],
                         "meta": {"page": {"last": 1}}}
        if "/providers/availabilities/" in caminho:
            return 200, {"availabilities": {"mon": [1]}}
        if "/providers/" in caminho:
            return 200, {"data": {"id": 7, "service_preference": {"id": 1, "name": "Comercial"},
                                  "considerations": "Prefere manhã", "professional_observations": "Pontual",
                                  "allergies": "poeira", "skills": [{"skill": {"name": "Passadeira"}}]}}
        if caminho.endswith("/clients"):
            if "filter[phone]" in params and not self.filtro_ignorado:
                alvo = params["filter[phone]"]
                itens = [c for c in self.clientes if s.digitos(c["phone1"]).endswith(alvo[-8:])]
                return 200, {"data": itens}
            n = int(params.get("page[number]", 1))
            tam = int(params.get("page[size]", 50))
            tam = min(tam, self.por_pagina)
            fatia = self.clientes[(n - 1) * tam: n * tam]
            last = max(1, -(-len(self.clientes) // tam))
            return 200, {"data": fatia, "meta": {"page": {"number": n, "last": last}}}
        if caminho.endswith("/addresses"):
            return 200, {"addresses": [{"id": 70, "main": True, "address": "Rua A", "address_number": "10",
                                        "address_district": "Sion", "city": {"name": "Belo Horizonte"},
                                        "out_of_area": False, "zone": {"id": 3, "name": "BH - Centro"},
                                        "type": {"name": "Comercial"}, "subtype": {"name": "Escritório"},
                                        "property_size": 80, "number_of_bedrooms": 0, "number_of_bathrooms": 2,
                                        "location": {"lat": -19.9, "lng": -43.9}}]}
        return 404, None


# ---------------------------------------------------------------- transformacoes
def test_linha_agenda():
    l = s.linha_agenda(_os(1, 6), 6)
    assert l["aba"] == "programados" and l["data"] == "2026-12-11" and l["turnos"] == ["Manhã"]
    assert l["cliente_telefones"] == ["31998765432"] and l["profissionais"][0]["nome"] == "Ana Souza"


def test_disponibilidade_e_ausencias():
    p = s.linha_profissional(SEMANA[0], None, {"service_preference": {"id": 1, "name": "Comercial"}}, HOJE)
    assert p["disponibilidade"]["seg"] == [1, 2] and p["disponibilidade"]["dom"] == []
    assert p["ausencias"] == [{"inicio": "2026-12-20", "fim": "2026-12-22", "turno": 1}]  # a de novembro some
    assert p["preferencia"] == "Comercial"


def test_telefones_e_final():
    assert s.telefones_de("(31) 3333-0000", ["31 99999-8888", {"phone": "31999998888"}], "abc") == \
        ["3133330000", "31999998888"]
    assert s.final_tel("5531999998888") == s.final_tel("(31) 99999-8888")


# ---------------------------------------------------------------- coleta
def test_coleta_agenda_tres_abas():
    api = ApiFalsa()
    linhas, turnos = s.coletar_agenda(api, HOJE, 30)
    assert {l["os_id"] for l in linhas} == {1, 2, 3, 4}
    assert {p["filter[status]"] for _, p in api.chamadas} == {"6", "1", "2"}
    assert turnos == {1: "Manhã"}
    assert all(c.startswith("api/business_unit/order_services") for c, _ in api.chamadas)


def test_coleta_profissionais_sem_dados_sensiveis():
    profs = s.coletar_profissionais(ApiFalsa(), HOJE, pausa=0)
    p = profs[0]
    assert p["habilidades"] == ["Passadeira"] and p["cidade"] == "Contagem" and p["ativo"] is True
    assert p["observacoes"] == "Pontual" and p["consideracoes"] == "Prefere manhã"
    texto = str(profs)
    assert "poeira" not in texto and "31999990000" not in texto  # alergia e telefone da profissional


def test_coleta_clientes_paginas_e_sem_cpf():
    api = ApiFalsa(clientes=5, por_pagina=2)
    clis = s.coletar_clientes(api, pausa=0)
    assert len(clis) == 5
    assert clis[0]["locais"][0]["bairro"] == "Sion"
    texto = str(clis)
    assert "111.111" not in texto and "x@y" not in texto and "-19.9" not in texto


def test_busca_por_telefone_confere_o_numero():
    api = ApiFalsa(clientes=3)
    achados = s.buscar_cliente_por_telefone(api, "55 31 99881-0001")
    assert [c["id"] for c in achados] == [101]
    # se o Conexao ignorar o filtro e devolver todo mundo, nao aceita ninguem errado
    api2 = ApiFalsa(clientes=3, filtro_ignorado=True)
    assert s.buscar_cliente_por_telefone(api2, "5531900000000") == []


def test_so_get_na_api():
    # as funcoes so recebem um `get`; nao existe caminho de escrita
    for nome in dir(s):
        assert not nome.lower().startswith(("post", "put", "delete", "patch"))


# ---------------------------------------------------------------- rotina (horarios)
class BancoFalso:
    def __init__(self):
        self.ult = {}
        self.reg = []
        self.agenda = self.profs = self.clis = None

    def criar(self):
        pass

    def ultima_ok(self, tipo):
        return self.ult.get(tipo)

    def registrar(self, tipo, inicio, ok, erro="", contagens=None):
        self.reg.append((tipo, ok, erro, contagens))
        if ok:
            self.ult[tipo] = inicio

    def gravar_agenda(self, linhas, turnos, hoje, dias):
        self.agenda = linhas

    def gravar_profissionais(self, l):
        self.profs = l

    def gravar_clientes(self, l, completo):
        self.clis = (l, completo)


BR = ZoneInfo("America/Sao_Paulo")


def test_rotina_horarios_e_relogin(monkeypatch):
    monkeypatch.setenv("CONEXAO_ROTINAS", "1")
    monkeypatch.setenv("CONEXAO_SEMANAL", "0")  # a semanal de sabado tem teste proprio
    monkeypatch.setattr(s.time, "sleep", lambda *_: None)
    api = ApiFalsa()
    aberturas = []

    def abrir():
        aberturas.append(1)
        return api, lambda: None

    relogio = [datetime(2026, 12, 10, 10, 0, tzinfo=BR)]  # quinta, 10h
    banco = BancoFalso()
    r = Rotina(banco, abrir, agora=lambda: relogio[0])
    r.passo()  # sem carga ainda: roda cadastro e agenda
    assert [x[0] for x in banco.reg] == ["cadastro", "agenda"] and all(x[1] for x in banco.reg)
    relogio[0] += timedelta(minutes=50)
    r.passo()
    assert len(banco.reg) == 2  # nada antes de 1 hora
    relogio[0] += timedelta(minutes=11)
    api.expirar_uma_vez = True  # sessao caiu: entra de novo e segue
    r.passo()
    assert banco.reg[-1][:2] == ("agenda", True) and len(aberturas) == 2
    # sabado 10h: so de hora em hora; cadastro roda de novo (madrugada passou)
    relogio[0] = datetime(2026, 12, 12, 10, 0, tzinfo=BR)
    r.passo()
    assert [x[0] for x in banco.reg[-2:]] == ["cadastro", "agenda"]
    relogio[0] += timedelta(minutes=30)
    r.passo()
    assert banco.reg[-1][0] == "cadastro" or len(banco.reg) == 5
    # madrugada seguinte 2h: ainda nao; 3h: sim
    relogio[0] = datetime(2026, 12, 13, 2, 0, tzinfo=BR)
    n = sum(1 for x in banco.reg if x[0] == "cadastro")
    r.passo()
    assert sum(1 for x in banco.reg if x[0] == "cadastro") == n
    relogio[0] = datetime(2026, 12, 13, 3, 1, tzinfo=BR)
    r.passo()
    assert sum(1 for x in banco.reg if x[0] == "cadastro") == n + 1


def test_consulta_pontual_pela_fila(monkeypatch):
    import threading
    api = ApiFalsa(clientes=3)
    banco = BancoFalso()
    r = Rotina(banco, lambda: (api, lambda: None))
    resposta = {}
    t = threading.Thread(target=lambda: resposta.update(r.pedir_cliente("5531998820002", limite=5)))
    t.start()
    for _ in range(50):
        r.atender_fila()
        if not t.is_alive():
            break
        time.sleep(0.05)
    t.join()
    assert resposta["encontrado"] is True and resposta["clientes"] == 1 and "historico" in resposta
    assert banco.clis[1] is False and banco.clis[0][0]["id"] == 102


# ---------------------------------------------------------------- Postgres de verdade (temporario)
def _pg_bin():
    for d in sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True):
        if os.path.exists(os.path.join(d, "initdb")):
            return d
    return None


@pytest.fixture(scope="module")
def pg_url():
    pytest.importorskip("psycopg")
    if os.environ.get("LEITOR_PG_URL"):  # Postgres ja de pe (ex.: maquina onde o teste roda como root)
        yield os.environ["LEITOR_PG_URL"]
        return
    b = _pg_bin()
    if not b:
        pytest.skip("Postgres nao instalado")
    pasta = tempfile.mkdtemp()
    if os.geteuid() == 0:
        pytest.skip("initdb nao roda como root")
    subprocess.run([f"{b}/initdb", "-D", pasta, "-U", "t", "--auth=trust", "-E", "UTF8"], check=True, capture_output=True)
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        porta = so.getsockname()[1]
    proc = subprocess.Popen([f"{b}/postgres", "-D", pasta, "-p", str(porta), "-k", pasta, "-h", "127.0.0.1"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"postgresql://t@127.0.0.1:{porta}/postgres"
    import psycopg
    for _ in range(50):
        try:
            psycopg.connect(url).close()
            break
        except Exception:
            time.sleep(0.2)
    yield url
    proc.terminate()
    proc.wait()
    shutil.rmtree(pasta, ignore_errors=True)


def test_gravacao_no_postgres(pg_url):
    import psycopg
    with psycopg.connect(pg_url) as con:  # comeca limpo
        con.execute("DROP TABLE IF EXISTS conexao_agenda, conexao_profissionais, conexao_clientes, "
                    "conexao_turnos, conexao_execucoes")
    banco = s.Banco(pg_url)
    banco.criar()
    banco.criar()  # idempotente
    api = ApiFalsa(clientes=3)
    linhas, turnos = s.coletar_agenda(api, HOJE, 30)
    banco.gravar_agenda(linhas, turnos, HOJE, 30)
    banco.gravar_profissionais(s.coletar_profissionais(api, HOJE, pausa=0))
    banco.gravar_clientes(s.coletar_clientes(api, pausa=0), completo=True)
    inicio = datetime.now(BR)
    banco.registrar("agenda", inicio, True, contagens={"atendimentos": 3})
    with psycopg.connect(pg_url) as con:
        # a OS de fevereiro (fora dos 30 dias) nao entra
        assert sorted(r[0] for r in con.execute("SELECT os_id FROM conexao_agenda")) == [1, 2, 4]
        r = con.execute("SELECT aba FROM conexao_agenda WHERE '98765432' = ANY(cliente_finais) AND os_id=4").fetchone()
        assert r == ("pendentes",)
        disp = con.execute("SELECT disponibilidade->'seg', habilidades FROM conexao_profissionais").fetchone()
        assert disp == ([1, 2], ["Passadeira"])
        assert con.execute("SELECT count(*) FROM conexao_clientes WHERE '98810001' = ANY(finais)").fetchone()[0] == 1
    # nova carga sem a OS 2: ela some; cliente que saiu do Conexao some na carga completa
    banco.gravar_agenda([l for l in linhas if l["os_id"] != 2], {}, HOJE, 30)
    banco.gravar_clientes(s.coletar_clientes(ApiFalsa(clientes=2), pausa=0), completo=True)
    with psycopg.connect(pg_url) as con:
        assert sorted(r[0] for r in con.execute("SELECT os_id FROM conexao_agenda")) == [1, 4]
        assert con.execute("SELECT count(*) FROM conexao_clientes").fetchone()[0] == 2
    sit = banco.situacao()
    assert sit["conexao_agenda"] == 2 and sit["execucoes"][0]["tipo"] == "agenda"
    assert banco.ultima_ok("agenda") is not None and banco.ultima_ok("cadastro") is None


def test_para_depois_de_3_falhas_de_login(monkeypatch):
    monkeypatch.setenv("CONEXAO_ROTINAS", "1")
    class LoginFalhou(RuntimeError):
        pass

    tentativas = []

    def abrir():
        tentativas.append(1)
        raise LoginFalhou("senha")

    relogio = [datetime(2026, 12, 10, 10, 0, tzinfo=BR)]
    banco = BancoFalso()
    r = Rotina(banco, abrir, agora=lambda: relogio[0])
    for _ in range(12):
        r.passo()
        relogio[0] += timedelta(hours=3)
    assert r.falhas_login == 3 and len(tentativas) == 3
    assert "PARADO" in r.estado["login"]


def test_falha_de_login_segura_cadastro_e_agenda(monkeypatch):
    monkeypatch.setenv("CONEXAO_ROTINAS", "1")
    class LoginFalhou(RuntimeError):
        pass

    tentativas = []

    def abrir():
        tentativas.append(1)
        raise LoginFalhou("x")

    relogio = [datetime(2026, 12, 10, 10, 0, tzinfo=BR)]
    r = Rotina(BancoFalso(), abrir, agora=lambda: relogio[0])
    for _ in range(6):  # 6 passos em 1 minuto: so 1 tentativa
        r.passo()
        relogio[0] += timedelta(seconds=10)
    assert len(tentativas) == 1


def test_agenda_ignora_pendentes_antigos(pg_url):
    banco = s.Banco(pg_url)
    banco.criar()
    velho = s.linha_agenda(_os(900, 2, data="2026-10-01"), 2)
    novo = s.linha_agenda(_os(901, 2, data="2026-12-12"), 2)
    velho.pop("_turnos"); novo.pop("_turnos")
    banco.gravar_agenda([velho, novo], {}, HOJE, 30)
    import psycopg
    with psycopg.connect(pg_url) as con:
        ids = [r[0] for r in con.execute("SELECT os_id FROM conexao_agenda WHERE os_id >= 900")]
    assert ids == [901]


def test_agenda_so_das_7_as_20(monkeypatch):
    monkeypatch.setattr(s.time, "sleep", lambda *_: None)
    r = Rotina(BancoFalso(), lambda: (ApiFalsa(), lambda: None))
    assert not r.agenda_devida(datetime(2026, 12, 10, 20, 30, tzinfo=BR))
    assert not r.agenda_devida(datetime(2026, 12, 11, 6, 59, tzinfo=BR))
    assert r.agenda_devida(datetime(2026, 12, 11, 7, 0, tzinfo=BR))
    assert r.agenda_devida(datetime(2026, 12, 12, 10, 0, tzinfo=BR))  # sabado tambem


def test_tentar_login_libera_uma_tentativa(monkeypatch):
    monkeypatch.setenv("CONEXAO_ROTINAS", "1")
    class LoginFalhou(RuntimeError):
        pass

    tentativas = []

    def abrir():
        tentativas.append(1)
        raise LoginFalhou("POST /auth_api/business_unit/login 401")

    relogio = [datetime(2026, 12, 10, 10, 0, tzinfo=BR)]
    r = Rotina(BancoFalso(), abrir, agora=lambda: relogio[0])
    r.falhas_login = 3
    r.passo()
    assert tentativas == []
    assert r.liberar_login().startswith("ok")
    r.passo()
    r.passo()
    assert len(tentativas) == 1 and r.falhas_login == 3  # 401 de novo: parado outra vez


def test_teste_de_um_dia_pela_fila(pg_url):
    import threading
    api = ApiFalsa()
    r = Rotina(s.Banco(pg_url), lambda: (api, lambda: None))
    r.banco.criar()
    r.falhas_login = 3  # parado: o teste manual ainda funciona
    resp = {}
    t = threading.Thread(target=lambda: resp.update(r.pedir_dia("2026-12-11", limite=10)))
    t.start()
    for _ in range(100):
        r.atender_fila()
        if not t.is_alive():
            break
        time.sleep(0.05)
    t.join()
    assert resp["atendimentos"] == 2 and resp["lista"][0]["profissionais"] == ["Ana"]
    assert r.falhas_login == 0
    assert all(p.get("filter[start_date]") == "2026-12-11" == p.get("filter[end_date]")
               for c, p in api.chamadas if c.endswith("order_services"))
    assert sum(1 for c, _ in api.chamadas if c.endswith("weekly_schedule")) == 1


def test_sem_rotinas_automaticas_por_padrao(monkeypatch):
    monkeypatch.delenv("CONEXAO_ROTINAS", raising=False)
    monkeypatch.setenv("CONEXAO_SEMANAL", "0")  # a semanal de sabado tem teste proprio
    aberturas = []
    r = Rotina(BancoFalso(), lambda: aberturas.append(1) or (ApiFalsa(), lambda: None))
    r.passo()
    assert aberturas == []


def test_historico_do_cliente_resume_e_confere_filtro():
    from datetime import date as _d
    os_ = lambda i, data, cli, turno, prof: {"id": i, "date_attendance": data, "client": {"id": cli}, "hour": 6,
                                             "shifts": [{"id": 2, "name": turno}], "service": {"name": "Faxina"},
                                             "providers": [{"provider_id": 1, "provider": {"name": prof}}]}
    itens = [os_(1, "2026-11-03", 9, "Tarde", "Ana Souza"), os_(2, "2026-11-10", 9, "Tarde", "Ana Souza"),
             os_(3, "2026-11-20", 9, "Manhã", "Rita Lima")]
    get = lambda url, params=None: (200, {"order_services": itens})
    h = s.historico_do_cliente(get, 9, _d(2026, 12, 11))
    assert h["atendimentos"] == 3 and h["turno"] == "Tarde" and h["dia_semana"] == "terça" and h["profissional"] == "Ana"
    assert h["ultimo"] == "2026-11-20" and h["ultima_profissional"] == "Rita" and h["duracao_h"] == "6"
    itens.append(os_(4, "2026-11-21", 7, "Tarde", "X"))  # filtro ignorado pelo Conexao: nao usa
    assert s.historico_do_cliente(get, 9, _d(2026, 12, 11)) is None


def test_fichas_pela_fila():
    import threading

    class Banco(BancoFalso):
        def __init__(self):
            super().__init__()
            self.fichas = []

        def gravar_ficha(self, p):
            self.fichas.append(p)

    api = ApiFalsa(clientes=0)
    banco = Banco()
    r = Rotina(banco, lambda: (api, lambda: None))
    resposta = {}
    t = threading.Thread(target=lambda: resposta.update(r.pedir_fichas([1, 2, 3, 4], limite=5)))
    t.start()
    for _ in range(50):
        r.atender_fila()
        if not t.is_alive():
            break
        time.sleep(0.05)
    t.join()
    assert "lidas" in resposta and len(banco.fichas) <= 3


def test_ficha_com_nomes_de_campo_diferentes():
    from datetime import date as _d
    ficha = {"id": 5, "name": "Vanusa", "service_preference": 2, "service_preference_name": "Comercial",
             "provider_considerations": "faz somente empresa", "cpf": "123", "observation": "x"}
    l = s.linha_profissional({"id": 5}, None, ficha, _d(2026, 12, 14))
    assert l["consideracoes"] == "faz somente empresa" and l["observacoes"] == "x" and l["preferencia_id"] == 2 and l["preferencia"] == "Comercial"
    c = s.campos_da_ficha(ficha)
    assert c["cpf"] == "str" and "somente empresa" in c["provider_considerations"]


def test_ficha_aninhada_em_provider_e_business_unit_provider():
    from datetime import date as _d
    corpo = {"provider": {"id": 93711, "name": "Vanusa", "cpf": "123", "service_preference": {"id": 2, "name": "Comercial"},
                          "address": {"street": "Rua X"}, "skills": [{"name": "Passadeira"}]},
             "business_unit_provider": {"considerations": "faz somente empresa, atende ate as 14 h",
                                        "professional_observations": "", "observations": "Pontual"},
             "meta": {"total": 1}}
    f = s.achatar_ficha(corpo)
    l = s.linha_profissional({"id": 93711}, None, f, _d(2026, 12, 14))
    assert l["preferencia"] == "Comercial" and l["preferencia_id"] == 2
    assert l["consideracoes"] == "faz somente empresa, atende ate as 14 h" and l["observacoes"] == "Pontual"
    assert l["habilidades"] == ["Passadeira"]
    c = s.campos_da_ficha(f)
    assert c["provider.cpf"] == "str" and c["provider.address.street"] == "str"
    assert "somente empresa" in c["business_unit_provider.considerations"]
    assert "Comercial" in c["provider.service_preference.name"]
    assert not any(k.startswith("meta") for k in c)


def test_atualizacao_semanal_de_sabado(monkeypatch):
    monkeypatch.setenv("CONEXAO_SEMANAL_INTERVALO_S", "0")
    monkeypatch.setenv("CONEXAO_INTERVALO_S", "0")
    api = ApiFalsa(clientes=3)
    for i, c in enumerate(api.clientes):
        c["updated_at"] = f"2026-12-0{i + 1}"

    class Banco(BancoFalso):
        def __init__(self):
            super().__init__()
            self.conhecidos = {100: "2026-12-01", 101: "velho"}  # 100 igual, 101 mudou, 102 novo
            self.gravados = []

        def clientes_conhecidos(self):
            return dict(self.conhecidos)

        def gravar_clientes(self, l, completo):
            assert completo is False
            self.gravados += l

    relogio = [datetime(2026, 12, 18, 10, 0, tzinfo=BR)]  # sexta: nao roda
    banco = Banco()
    r = Rotina(banco, lambda: (api, lambda: None), agora=lambda: relogio[0])
    assert not r.semanal_devida(relogio[0])
    relogio[0] = datetime(2026, 12, 19, 5, 0, tzinfo=BR)  # sabado antes das 6h
    assert not r.semanal_devida(relogio[0])
    relogio[0] = datetime(2026, 12, 19, 6, 30, tzinfo=BR)
    r.passo()
    tipo, ok, _, cont = banco.reg[-1]
    assert tipo == "semanal" and ok, banco.reg
    assert cont["profissionais"] == 1 and cont["novos"] == 1 and cont["alterados"] == 1 and cont["sem_mudanca"] == 1
    assert sorted(c["id"] for c in banco.gravados) == [101, 102] and banco.gravados[0]["alterado"]
    enderecos = [c for c, _ in api.chamadas if c.endswith("/addresses")]
    assert len(enderecos) == 2  # quem nao mudou nao e consultado de novo
    relogio[0] += timedelta(hours=3)
    assert not r.semanal_devida(relogio[0])  # 1x por sabado
    assert r.intervalo_minimo == 0.0


def test_semanal_limite_de_clientes(monkeypatch):
    api = ApiFalsa(clientes=5)
    gravados = []
    cont = s.atualizar_clientes(api, {}, gravados.extend, max_pedidos=2)
    assert cont["parcial"] and cont["novos"] == 2 and len(gravados) == 2
