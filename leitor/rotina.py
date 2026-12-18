"""Agenda das rotinas do leitor e a sessao no Conexao (um navegador so, nesta thread).

- Cadastro (profissionais + clientes): 1x por dia, a partir de CONEXAO_HORA_CARGA (3h de Brasilia).
  Na primeira vez que o servico sobe sem carga recente, roda logo.
- Agenda: de hora em hora das 7h as 20h, todos os dias (pedido do De 10/12); nada de 20h as 7h.
- Consulta pontual por telefone (cliente novo do dia): pedida pela pagina /cliente, atendida
  entre uma pagina e outra das cargas, com limite de 10 s para quem pediu.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import reativacao as r
import pos_servico as ps
import sincronizar as s

log = logging.getLogger("leitor.rotina")
BR = ZoneInfo("America/Sao_Paulo")

Abrir = Callable[[], tuple[Callable[[str, dict], tuple[int, Any]], Callable[[], None]]]


def _env_int(nome: str, padrao: int) -> int:
    try:
        return int(os.environ.get(nome, padrao))
    except ValueError:
        return padrao


class Rotina:
    def __init__(self, banco: s.Banco, abrir: Abrir, agora: Callable[[], datetime] | None = None):
        self.banco = banco
        self.abrir = abrir
        self.agora = agora or (lambda: datetime.now(BR))
        self.hora_carga = _env_int("CONEXAO_HORA_CARGA", 3)
        self.min_agenda = _env_int("CONEXAO_MIN_AGENDA", 60)
        self.min_agenda_fora = _env_int("CONEXAO_MIN_AGENDA_FORA", 60)
        self.dias = _env_int("CONEXAO_DIAS_AGENDA", 30)
        self._get = None
        self._fechar = None
        self.fila: queue.Queue = queue.Queue()
        self.tentou: dict[str, datetime] = {}
        self.estado: dict[str, Any] = {"rodando": None}
        self._negativos: dict[str, float] = {}
        self._consultas: list[float] = []
        self.falhas_login = 0
        self._ultimo_pedido = 0.0
        self._dias_lidos: dict[str, tuple[float, dict]] = {}
        self._semana_em = -1e9
        self.ultima_falha: datetime | None = None
        self.intervalo_minimo = 0.0

    # ------------------------------------------------------------------ sessao
    def _entrar(self) -> None:
        self._sair()
        s.progresso("entrando no Conexao")
        self._get, self._fechar = self.abrir()

    def _sair(self) -> None:
        if self._fechar:
            try:
                self._fechar()
            except Exception:
                pass
        self._get = self._fechar = None

    def get(self, caminho: str, params: dict) -> tuple[int, Any]:
        # ritmo leve: no maximo 1 pedido a cada CONEXAO_INTERVALO_S (1,5 s), para nao disparar a protecao
        # do Conexao contra volume (o bloqueio de 10-11/12 veio durante a carga)
        try:
            intervalo = float(os.environ.get("CONEXAO_INTERVALO_S", "1.5"))
        except ValueError:
            intervalo = 1.5
        intervalo = max(intervalo, self.intervalo_minimo)  # atualizacao de sabado: bem mais devagar
        espera = self._ultimo_pedido + intervalo - time.monotonic()
        if espera > 0:
            time.sleep(espera)
        self._ultimo_pedido = time.monotonic()
        for tentativa in (1, 2):
            if not self._get:
                self._entrar()
            try:
                status, corpo = self._get(caminho, params)
            except Exception:
                if tentativa == 2:
                    raise
                self._sair()  # navegador caiu: abre de novo
                continue
            if status in (401, 403) and tentativa == 1:
                log.info("sessao expirou; entrando de novo")
                self._sair()
                continue
            return status, corpo
        raise s.SessaoCaiu("nao consegui entrar de novo")

    # ------------------------------------------------------------------ agenda das rotinas
    def _marco_carga(self, agora: datetime) -> datetime:
        hoje = agora.replace(hour=self.hora_carga, minute=0, second=0, microsecond=0)
        return hoje if agora >= hoje else hoje - timedelta(days=1)

    def no_horario(self, agora: datetime) -> bool:
        return agora.weekday() < 5 and 7 <= agora.hour < 19

    def cadastro_devido(self, agora: datetime) -> bool:
        t = self.tentou.get("cadastro")
        if t and agora - t < timedelta(minutes=30 if not self.falhas_login else 60 * self.falhas_login):
            return False
        ult = self.banco.ultima_ok("cadastro")
        return ult is None or ult < self._marco_carga(agora)

    def agenda_devida(self, agora: datetime) -> bool:
        # so das 7h as 20h (pedido do De 10/12); de noite nao consulta (a carga das 3h continua)
        if not (_env_int("CONEXAO_AGENDA_INICIO", 7) <= agora.hour < _env_int("CONEXAO_AGENDA_FIM", 20)):
            return False
        t = self.tentou.get("agenda")
        if t is None:
            return True
        if self.falhas_login and agora - t < timedelta(minutes=60 * self.falhas_login):
            return False  # depois de falha de login, espera mais antes de tentar de novo
        minutos = self.min_agenda if self.no_horario(agora) else self.min_agenda_fora
        return agora - t >= timedelta(minutes=minutos)

    def semanal_devida(self, agora: datetime) -> bool:
        """Atualizacao semanal do cadastro (De 18/12): sabado a partir das 6h, devagar, 1x por semana.
        CONEXAO_SEMANAL=0 desliga; CONEXAO_SEMANAL_DIA (0=segunda ... 5=sabado) e CONEXAO_SEMANAL_HORA mudam."""
        if os.environ.get("CONEXAO_SEMANAL", "1") == "0" or self.falhas_login >= 3:
            return False
        if agora.weekday() != _env_int("CONEXAO_SEMANAL_DIA", 5):
            return False
        if not (_env_int("CONEXAO_SEMANAL_HORA", 6) <= agora.hour < _env_int("CONEXAO_SEMANAL_FIM", 20)):
            return False
        t = self.tentou.get("semanal")
        if t and agora - t < timedelta(hours=2):
            return False  # falhou ha pouco: tenta de novo so 2 h depois (no maximo umas 6 vezes no sabado)
        ult = self.banco.ultima_ok("semanal")
        return ult is None or (ult.astimezone(BR) if ult.tzinfo else ult).date() < agora.date()

    def rodar_semanal(self) -> dict:
        inicio = self.agora()
        self.tentou["semanal"] = inicio
        self.estado["rodando"] = "atualizacao semanal do cadastro"
        try:
            self.intervalo_minimo = float(os.environ.get("CONEXAO_SEMANAL_INTERVALO_S", "6"))
        except ValueError:
            self.intervalo_minimo = 6.0
        cont: dict = {}
        try:
            profs = s.coletar_profissionais(self.get, inicio.date(), entre=self.atender_fila)
            if not profs:
                raise s.FalhaLeitura("lista de profissionais vazia")
            self.banco.gravar_profissionais(profs)
            cont["profissionais"] = len(profs)
            cont.update(s.atualizar_clientes(self.get, self.banco.clientes_conhecidos(),
                                             lambda l: self.banco.gravar_clientes(l, completo=False),
                                             max_pedidos=_env_int("CONEXAO_SEMANAL_MAX_CLIENTES", 1500),
                                             entre=self.atender_fila))
            self.banco.registrar("semanal", inicio, True, contagens=cont)
            self.falhas_login = 0
            log.info("semanal ok: %s", cont)
        except Exception as e:  # noqa: BLE001
            erro = f"{type(e).__name__}: {str(e)[:500]}"
            log.warning("semanal falhou: %s", erro)
            cont["erro"] = erro
            try:
                self.banco.registrar("semanal", inicio, False, erro, contagens=cont)
            except Exception:
                log.exception("nem consegui registrar a falha")
            if isinstance(e, s.SessaoCaiu):
                self._sair()
            if type(e).__name__ == "LoginFalhou":
                self.falhas_login += 1
                self.ultima_falha = self.agora()
                if "login 401" in str(e):
                    self.falhas_login = 3
        finally:
            self.intervalo_minimo = 0.0
            self.estado["rodando"] = None
            s.PROGRESSO.clear()
        return cont

    def reativacao_devida(self, agora: datetime) -> bool:
        """REATIVACAO=1 liga. 1x por dia, a partir de REATIVACAO_HORA (21h), fora do horario da agenda."""
        if os.environ.get("REATIVACAO", "0") != "1":
            return False
        if agora.hour < _env_int("REATIVACAO_HORA", 21):
            return False
        t = self.tentou.get("reativacao")
        return t is None or t.date() < agora.date()

    def rodar_reativacao(self, dia: str = "") -> dict:
        """Le os dias da reativacao (ou so `dia`, no teste pela pagina) e grava os candidatos."""
        inicio = self.agora()
        self.tentou["reativacao"] = inicio
        self.estado["rodando"] = "reativacao"
        hoje = inicio.date()
        try:
            with self.banco._con() as con:
                r.criar(con)
                lidos = r.dias_lidos(con)
            dias = [datetime.fromisoformat(dia).date()] if dia else r.dias_alvo(hoje, lidos)
            candidatos, resumo = r.varrer(self.get, hoje, dias, entre=self.atender_fila)
            with self.banco._con() as con, con.transaction():
                r.gravar(con, candidatos, resumo)
            cont = {"dias": len(dias), "clientes": sum(x["clientes"] for x in resumo), "candidatos": len(candidatos),
                    "filtro_ignorado": sum(x["filtro_ignorado"] for x in resumo)}
            self.banco.registrar("reativacao", inicio, True, contagens=cont)
            self.falhas_login = 0
            return {**cont, "por_dia": [{**x, "data": x["data"].isoformat()} for x in resumo]}
        except Exception as e:
            erro = f"{type(e).__name__}: {str(e)[:400]}"
            log.warning("reativacao falhou: %s", erro)
            try:
                self.banco.registrar("reativacao", inicio, False, erro)
            except Exception:
                pass
            if type(e).__name__ == "LoginFalhou":
                self.falhas_login, self.ultima_falha = 3, self.agora()
                self.estado["login"] = "reativacao: login falhou; PARADO"
            self._sair()
            return {"erro": erro}
        finally:
            self.estado["rodando"] = None
            s.PROGRESSO.clear()

    def pos_servico_devida(self, agora: datetime) -> bool:
        """POS_SERVICO=1 liga. 1x por dia, a partir de POS_SERVICO_HORA (20h): le os atendimentos do dia."""
        if os.environ.get("POS_SERVICO", "0") != "1" or agora.hour < _env_int("POS_SERVICO_HORA", 20):
            return False
        t = self.tentou.get("pos_servico")
        return t is None or t.date() < agora.date()

    def rodar_pos_servico(self, dia: str = "") -> dict:
        inicio = self.agora()
        self.tentou["pos_servico"] = inicio
        self.estado["rodando"] = "pos_servico"
        d = datetime.fromisoformat(dia).date() if dia else inicio.date()
        try:
            clientes = ps.ler(self.get, d)
            with self.banco._con() as con, con.transaction():
                ps.gravar(con, clientes)
            self.banco.registrar("pos_servico", inicio, True, contagens={"clientes": len(clientes)})
            return {"data": d.isoformat(), "clientes": len(clientes)}
        except Exception as e:
            erro = f"{type(e).__name__}: {str(e)[:400]}"
            log.warning("pos_servico falhou: %s", erro)
            try:
                self.banco.registrar("pos_servico", inicio, False, erro)
            except Exception:
                pass
            if type(e).__name__ == "LoginFalhou":
                self.falhas_login, self.ultima_falha = 3, self.agora()
                self.estado["login"] = "pos_servico: login falhou; PARADO"
            self._sair()
            return {"erro": erro}
        finally:
            self.estado["rodando"] = None
            s.PROGRESSO.clear()

    def pedir_pos_servico(self, dia: str, limite: float = 180.0) -> dict:
        pronto, resultado = threading.Event(), {}
        self.fila.put((("pos_servico", dia), pronto, resultado))
        if not pronto.wait(limite):
            return {"erro": f"passou de {int(limite)} s (continua rodando; veja o painel depois)"}
        return resultado

    def pedir_reativacao(self, dia: str, limite: float = 240.0) -> dict:
        """Teste pela pagina /tentar-reativacao: le UM dia passado e mostra so contagens."""
        pronto, resultado = threading.Event(), {}
        self.fila.put((("reativacao", dia), pronto, resultado))
        if not pronto.wait(limite):
            return {"erro": f"passou de {int(limite)} s (continua rodando; veja o painel depois)"}
        return resultado

    def passo(self) -> None:
        if self.semanal_devida(self.agora()):
            self.rodar_semanal()
        if self.falhas_login < 3 and self.reativacao_devida(self.agora()):
            self.rodar_reativacao()
        if self.falhas_login < 3 and self.pos_servico_devida(self.agora()):
            self.rodar_pos_servico()
        if os.environ.get("CONEXAO_ROTINAS", "0") != "1":
            return  # modo pontual (De 11/12): sem cargas automaticas; so testes e consultas pedidas
        if self.falhas_login >= 3:
            return  # para de tentar: senha errada repetida pode bloquear o usuario no Conexao
        agora = self.agora()
        if self.falhas_login and self.ultima_falha and \
                agora - self.ultima_falha < timedelta(minutes=60 * self.falhas_login):
            self.atender_fila()
            return  # depois de falha de login, nenhuma rotina tenta entrar antes de 1h (2h na 2a)
        if self.cadastro_devido(agora):
            antes = self.falhas_login
            self.rodar("cadastro")
            if self.falhas_login > antes:
                return  # login falhou: nao tenta de novo logo em seguida
            agora = self.agora()
        if self.agenda_devida(agora):
            self.rodar("agenda")
        self.atender_fila()

    def rodar(self, tipo: str) -> None:
        inicio = self.agora()
        self.tentou[tipo] = inicio
        self.estado["rodando"] = tipo
        hoje = inicio.date()
        try:
            if tipo == "agenda":
                linhas, turnos = s.coletar_agenda(self.get, hoje, self.dias, entre=self.atender_fila)
                self.banco.gravar_agenda(linhas, turnos, hoje, self.dias)
                cont = {"atendimentos": len(linhas), **{a: sum(1 for l in linhas if l["aba"] == a)
                                                        for a in s.ABAS.values()}}
            else:
                profs = s.coletar_profissionais(self.get, hoje, entre=self.atender_fila)
                self.banco.gravar_profissionais(profs)
                # clientes: por padrao so sob demanda (pelo telefone, quando o agente pede), para pesar
                # pouco no Conexao (pedido do De 11/12). CONEXAO_CARGA_CLIENTES=1 volta a carga completa.
                carga_clientes = os.environ.get("CONEXAO_CARGA_CLIENTES", "0") == "1"
                clis = s.coletar_clientes(self.get, entre=self.atender_fila) if carga_clientes else []
                if (carga_clientes and not clis) or not profs:  # lista vazia e erro de leitura, nao "zero clientes": tenta de novo em 30 min
                    raise s.FalhaLeitura(f"lista vazia (profissionais {len(profs)}, clientes {len(clis)}); formatos: "
                                         + json.dumps(s.FORMATOS, ensure_ascii=False)[:250])
                if carga_clientes:
                    self.banco.gravar_clientes(clis, completo=True)
                cont = {"profissionais": len(profs), "clientes": len(clis)}
            if not all(cont.values()):  # algo veio vazio: guarda a "cara" das respostas (sem valores)
                cont["formatos"] = {k: v for k, v in s.FORMATOS.items()}
            self.banco.registrar(tipo, inicio, True, contagens=cont)
            self.falhas_login = 0
            log.info("%s ok: %s", tipo, cont)
        except Exception as e:
            erro = f"{type(e).__name__}: {str(e)[:500]}"
            log.warning("%s falhou: %s", tipo, erro)
            try:
                self.banco.registrar(tipo, inicio, False, erro)
            except Exception:
                log.exception("nem consegui registrar a falha")
            if isinstance(e, s.SessaoCaiu):
                self._sair()
            if type(e).__name__ == "LoginFalhou":
                self.falhas_login += 1
                self.ultima_falha = self.agora()
                if "login 401" in str(e):  # o Conexao recusou usuario/senha: nao insiste
                    self.falhas_login = 3
                self.estado["login"] = (f"falhou {self.falhas_login}x" + (
                    "; PARADO ate novo deploy (confira CONEXAO_USUARIO/CONEXAO_SENHA)" if self.falhas_login >= 3 else ""))
        finally:
            self.estado["rodando"] = None
            s.PROGRESSO.clear()

    # ------------------------------------------------------------------ consulta pontual
    def liberar_login(self) -> str:
        """Pedido da pessoa (pagina /tentar-login): libera UMA tentativa de login agora."""
        if self.estado.get("rodando"):
            return "ja esta rodando; espere terminar"
        self.falhas_login, self.ultima_falha = 2, None  # se falhar de novo, para outra vez
        self.tentou.pop("cadastro", None)
        self.estado["login"] = "1 tentativa liberada pela pagina /tentar-login"
        return "ok: 1 tentativa de login nos proximos segundos; veja o /resumo em 5 minutos"

    def pedir_dia(self, dia: str, limite: float = 180.0) -> dict:
        """Teste leve pedido pela pessoa: entra (se preciso) e le so os atendimentos de um dia."""
        pronto, resultado = threading.Event(), {}
        self.fila.put((("dia", dia), pronto, resultado))  # entra na fila mesmo com outra leitura rodando
        if not pronto.wait(limite):
            resultado["cancelado"] = True
            return {"erro": f"passou de {int(limite)} s"}
        return resultado

    def _ler_dia(self, dia: str, resultado: dict) -> None:
        lido = self._dias_lidos.get(dia)
        if lido and time.monotonic() - lido[0] < 15 * 60 and not resultado.get("forcar"):
            resultado.update(lido[1])  # lido ha menos de 15 min: nao incomoda o Conexao de novo
            return
        inicio = self.agora()
        self.estado["rodando"] = f"teste: atendimentos de {dia}"
        try:
            d = datetime.fromisoformat(dia).date()
            # grade semanal e folgas das profissionais: 1 consulta, no maximo a cada 6 h
            if time.monotonic() - self._semana_em > 6 * 3600:
                semana = s.dados(s._chamar(self.get, f"{s.API}/weekly_schedule"))
                if semana:
                    self.banco.atualizar_disponibilidade(semana, self.agora().date())
                    self._semana_em = time.monotonic()
            linhas, turnos = s.coletar_agenda(self.get, d, 0, max_paginas=3)  # leve: no maximo 3 paginas por aba
            linhas = [l for l in linhas if l["data"] == d.isoformat()]
            self.banco.gravar_dia(linhas, turnos, d)
            profs = sorted({p.get("nome") or "?" for l in linhas for p in l["profissionais"]})
            cont = {"dia": dia, "atendimentos": len(linhas), "profissionais": len(profs)}
            self.banco.registrar("dia", inicio, True, contagens=cont)
            self.falhas_login = 0
            self.estado["login"] = "ok"
            resultado.update({**cont, "lista": [
                {"turno": "/".join(l["turnos"]) or "-", "hora": l["hora"], "duracao": l.get("duracao_h"),
                 "servico": l["servico"],
                 "cliente": (l["cliente_nome"] or "?").split()[0],
                 "profissionais": [(p.get("nome") or "?").split()[0] for p in l["profissionais"]]}
                for l in linhas]})
            self._dias_lidos[dia] = (time.monotonic(), dict(resultado))
        except Exception as e:
            erro = f"{type(e).__name__}: {str(e)[:400]}"
            resultado["erro"] = erro
            try:
                self.banco.registrar("dia", inicio, False, erro)
            except Exception:
                pass
            if type(e).__name__ == "LoginFalhou":
                self.falhas_login, self.ultima_falha = 3, self.agora()
                self.estado["login"] = "teste de 1 dia: login falhou; PARADO"
            self._sair()
        finally:
            self.estado["rodando"] = None
            s.PROGRESSO.clear()

    def pedir_fichas(self, ids: list[int], limite: float = 10.0, mostrar: bool = False) -> dict:
        """Fichas de ate 3 profissionais (antes de o agente sugerir/confirmar): 1 consulta leve por ficha."""
        ids = [int(i) for i in ids][:3]
        if not ids:
            return {"lidas": 0}
        pronto, resultado = threading.Event(), {"mostrar": mostrar}
        self.fila.put((("fichas", ids), pronto, resultado))
        if not pronto.wait(limite):
            return {"erro": f"passou de {int(limite)} s"}
        return resultado

    def _ler_fichas(self, ids: list[int], resultado: dict) -> None:
        lidas = 0
        try:
            hoje = self.agora().date()
            for pid in ids:
                ficha = s.achatar_ficha(s._chamar(self.get, f"{s.API}/providers/{int(pid)}"))
                if ficha:
                    linha = s.linha_profissional({"id": pid}, None, ficha, hoje)
                    self.banco.gravar_ficha(linha)
                    lidas += 1
                    if resultado.get("mostrar"):  # pagina de teste: campos (sem dados sensiveis) e o que foi entendido
                        resultado.setdefault("fichas", []).append({
                            "id": pid, "campos": s.campos_da_ficha(ficha),
                            "entendido": {k: linha.get(k) for k in ("preferencia", "preferencia_id", "consideracoes",
                                                                     "observacoes", "habilidades")}})
            resultado["lidas"] = lidas
        except Exception as e:  # noqa: BLE001
            resultado.update({"lidas": lidas, "erro": type(e).__name__})
            if type(e).__name__ == "LoginFalhou":
                self.falhas_login, self.ultima_falha = 3, self.agora()

    def pedir_cliente(self, telefone: str, limite: float = 10.0) -> dict:
        """Chamado pela thread da pagina. Espera ate `limite` segundos."""
        final = s.final_tel(telefone)
        if len(final) < 8:
            return {"encontrado": False, "motivo": "telefone invalido"}
        agora = time.monotonic()
        if self._negativos.get(final, 0) > agora:
            return {"encontrado": False, "motivo": "consultado ha pouco"}
        self._consultas = [t for t in self._consultas if agora - t < 3600]
        if len(self._consultas) >= _env_int("CONEXAO_CONSULTAS_HORA", 60):
            return {"encontrado": False, "motivo": "limite de consultas por hora"}
        self._consultas.append(agora)
        pronto = threading.Event()
        resultado: dict = {}
        self.fila.put((telefone, pronto, resultado))
        if not pronto.wait(limite):
            resultado["cancelado"] = True
            return {"encontrado": False, "motivo": "demorou mais de %ds" % limite}
        return resultado

    def atender_fila(self) -> None:
        while True:
            try:
                telefone, pronto, resultado = self.fila.get_nowait()
            except queue.Empty:
                return
            if isinstance(telefone, tuple) and telefone[0] == "pos_servico":
                resultado.update(self.rodar_pos_servico(telefone[1]))
                pronto.set()
                continue
            if isinstance(telefone, tuple) and telefone[0] == "reativacao":
                resultado.update(self.rodar_reativacao(telefone[1]))
                pronto.set()
                continue
            if isinstance(telefone, tuple) and telefone[0] == "fichas":
                self._ler_fichas(telefone[1], resultado)  # le e grava mesmo se o agente desistiu de esperar
                pronto.set()
                continue
            if isinstance(telefone, tuple) and telefone[0] == "dia":
                # mesmo se quem pediu desistiu de esperar: le e grava, a proxima pergunta ja acha o dia
                self._ler_dia(telefone[1], resultado)
                pronto.set()
                continue
            # mesmo se o agente desistiu de esperar: busca e grava, a proxima mensagem ja acha
            try:
                achados = s.buscar_cliente_por_telefone(self.get, telefone)
                if achados:
                    self.banco.gravar_clientes(achados, completo=False)
                    if os.environ.get("CONEXAO_HISTORICO", "1") != "0":
                        try:  # preferencias do cliente (1 consulta): turno, dia, carga, servico, profissional
                            h = s.historico_do_cliente(self.get, achados[0]["id"], self.agora().date())
                            if h is not None:
                                self.banco.gravar_historico(achados[0]["id"], h)
                            resultado["historico"] = None if h is None else h.get("atendimentos")
                        except Exception as e:  # noqa: BLE001
                            resultado["historico"] = type(e).__name__
                else:
                    self._negativos[s.final_tel(telefone)] = time.monotonic() + 600
                resultado.update({"encontrado": bool(achados), "clientes": len(achados)})
            except Exception as e:
                resultado.update({"encontrado": False, "motivo": type(e).__name__})
            pronto.set()

    def laco(self, parar: threading.Event | None = None) -> None:
        self.banco.criar()
        try:  # falhas de login de antes do deploy continuam valendo (o deploy nao zera a espera)
            n, quando, recusado = self.banco.falhas_login_recentes()
            if n >= 3:
                # muitas falhas seguidas: nenhum deploy tenta sozinho; so a pagina /tentar-login libera
                self.falhas_login, self.ultima_falha = 3, quando
                self.estado["login"] = (f"falhou {n}x seguidas; PARADO. Confira o login numa janela anonima e "
                                        "abra /tentar-login (com a PAINEL_SENHA) para 1 tentativa")
            elif n and recusado:
                # a ultima foi recusa de usuario/senha: um deploy novo (ex.: variavel corrigida) tenta 1 vez ja
                self.falhas_login, self.ultima_falha = 2, None
                self.estado["login"] = "usuario/senha recusados antes do deploy; 1 tentativa agora"
            elif n:
                self.falhas_login, self.ultima_falha = min(n, 2), quando  # depois do deploy: so mais 1 tentativa, 2h apos a ultima falha
                self.estado["login"] = f"falhou {n}x antes do deploy; proxima tentativa 2h apos a ultima"
        except Exception:
            log.exception("nao li as falhas de login anteriores")
        # no deploy o Railway deixa o servico antigo de pe por um tempo: espera ele sair antes de
        # entrar no Conexao, para nao ter duas sessoes do mesmo usuario ao mesmo tempo
        espera = _env_int("CONEXAO_ESPERA_INICIO", 120)
        if espera > 0:
            self.estado["rodando"] = f"aguardando {espera}s apos o deploy"
            time.sleep(espera)
            self.estado["rodando"] = None
        while not (parar and parar.is_set()):
            try:
                self.passo()
            except Exception:
                log.exception("erro no passo")
            for _ in range(20):  # 10 s, atendendo a fila
                self.atender_fila()
                time.sleep(0.5)
