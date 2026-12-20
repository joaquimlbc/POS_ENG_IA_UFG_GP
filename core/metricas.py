"""Métricas do status report: tudo em código determinístico (o LLM só redige o texto).

Convenções:
- "ativas" = Situacao Ativa (tarefas e marcos). Canceladas ficam fora de todos os cálculos.
- % geral ponderado por Esforco_h (marcos pesam 0).
- Desvio de tarefa = Data_Fim (trabalho) - Data_Fim (oficial), em dias.
- Desvio de marco usa o fim PROJETADO: um marco não anda sozinho, mas é empurrado pelas
  predecessoras que se atrasam (e por tarefas vencidas e não concluídas, que só terminam a partir de hoje).
"""
from __future__ import annotations

from datetime import date, timedelta

from pydantic import BaseModel

from core.modelo import Status, Tarefa


class Risco(BaseModel):
    id_tarefa: str
    motivos: list[str]


class MarcoInfo(BaseModel):
    id_tarefa: str
    titulo: str
    fim_oficial: date | None
    fim_atual: date
    fim_projetado: date
    desvio_dias: int | None
    status: str


class Metricas(BaseModel):
    hoje: date
    total_ativas: int
    por_status: dict[str, int]
    pct_geral: float
    pct_planejado: float
    atrasadas: list[str]
    atrasadas_pct: float
    bloqueadas: list[str]
    em_risco: list[Risco]
    desvio_tarefas: dict[str, int | None]
    marcos: list[MarcoInfo]
    incluidas: list[str]
    canceladas: list[str]
    semaforo: str                      # verde | amarelo | vermelho
    motivos_semaforo: list[str]


# --- progresso ---------------------------------------------------------------------------
def progresso_efetivo(t: Tarefa) -> int:
    if t.progresso_manual is not None:
        return t.progresso_manual
    return 100 if t.status == Status.CONCLUIDO else t.progresso


def esperado_linear(t: Tarefa, hoje: date) -> float:
    """% que a tarefa deveria ter hoje, supondo avanço linear entre início e fim (dias corridos)."""
    if hoje < t.data_inicio:
        return 0.0
    if hoje >= t.data_fim:
        return 100.0
    dias = (t.data_fim - t.data_inicio).days + 1
    return 100.0 * ((hoje - t.data_inicio).days + 1) / dias


def pct_ponderado(tarefas: list[Tarefa], fn) -> float:
    ativas = [t for t in tarefas if t.situacao == "Ativa"]
    peso = sum(t.esforco_h for t in ativas)
    if peso == 0:
        return 0.0
    return sum(t.esforco_h * fn(t) for t in ativas) / peso


def pct_planejado(oficial: list[Tarefa], hoje: date) -> float:
    return pct_ponderado(oficial, lambda t: esperado_linear(t, hoje))


# --- prazos ------------------------------------------------------------------------------
def fim_projetado(tarefas: list[Tarefa], hoje: date) -> dict[str, date]:
    """Data de fim realista de cada tarefa.

    - Tarefa vencida e não concluída só termina a partir de hoje.
    - Atraso de predecessora (fim projetado além do próprio Data_Fim) é repassado, dia a dia,
      às sucessoras (suposição conservadora: sem folga).
    - Marco não tem duração: fica no maior fim projetado entre ele e suas predecessoras.
    """
    por_id = {t.id_tarefa: t for t in tarefas}
    memo: dict[str, date] = {}

    def f(id_: str, visitando: frozenset = frozenset()) -> date:
        if id_ in memo:
            return memo[id_]
        t = por_id[id_]
        fim = t.data_fim
        if t.status != Status.CONCLUIDO and t.situacao == "Ativa" and id_ not in visitando:
            preds = [p for p in t.predecessora if p in por_id and por_id[p].situacao == "Ativa"]
            if t.marco:
                fim = max([fim] + [f(p, visitando | {id_}) for p in preds])
            else:
                atraso = max([0] + [(f(p, visitando | {id_}) - por_id[p].data_fim).days for p in preds])
                fim = t.data_fim + timedelta(days=atraso)
            if hoje > t.data_fim:
                fim = max(fim, hoje)
        memo[id_] = fim
        return fim

    return {i: f(i) for i in por_id}


def atrasada(t: Tarefa, hoje: date) -> bool:
    return t.situacao == "Ativa" and t.data_fim < hoje and t.status != Status.CONCLUIDO


def _riscos(tarefas: list[Tarefa], hoje: date, limite_pontos: float) -> list[Risco]:
    por_id = {t.id_tarefa: t for t in tarefas}
    saida: list[Risco] = []
    for t in tarefas:
        if t.situacao != "Ativa" or t.status == Status.CONCLUIDO or atrasada(t, hoje):
            continue
        motivos = []
        if t.data_inicio < hoje and t.status == Status.A_FAZER:
            motivos.append("início previsto já passou e a tarefa não começou")
        esperado = esperado_linear(t, hoje)
        if t.status != Status.A_FAZER and esperado - progresso_efetivo(t) > limite_pontos:
            motivos.append(f"progresso {progresso_efetivo(t)}% está mais de {limite_pontos:g} pontos "
                           f"abaixo do esperado ({esperado:.0f}%)")
        if hoje >= t.data_inicio:
            pend = [p for p in t.predecessora if p in por_id and por_id[p].situacao == "Ativa"
                    and por_id[p].status != Status.CONCLUIDO]
            if pend:
                motivos.append("predecessora não concluída: " + ", ".join(pend))
        if motivos:
            saida.append(Risco(id_tarefa=t.id_tarefa, motivos=motivos))
    return saida


# --- cálculo principal -------------------------------------------------------------------
def calcular_metricas(trabalho: list[Tarefa], oficial: list[Tarefa], hoje: date, cfg: dict) -> Metricas:
    sem = cfg["semaforo"]
    ativas = [t for t in trabalho if t.situacao == "Ativa"]
    of = {t.id_tarefa: t for t in oficial}
    proj = fim_projetado(trabalho, hoje)

    por_status = {s.value: 0 for s in Status if s != Status.CANCELADA}
    for t in ativas:
        por_status[t.status.value] += 1
    atrasadas = [t.id_tarefa for t in ativas if atrasada(t, hoje)]
    bloqueadas = [t.id_tarefa for t in ativas if t.status == Status.BLOQUEADO]
    total = len(ativas)
    atrasadas_pct = 100.0 * len(atrasadas) / total if total else 0.0

    desvio = {t.id_tarefa: ((t.data_fim - of[t.id_tarefa].data_fim).days if t.id_tarefa in of else None)
              for t in ativas}
    marcos = []
    for t in ativas:
        if not t.marco:
            continue
        o = of.get(t.id_tarefa)
        marcos.append(MarcoInfo(
            id_tarefa=t.id_tarefa, titulo=t.titulo, fim_oficial=o.data_fim if o else None,
            fim_atual=t.data_fim, fim_projetado=proj[t.id_tarefa],
            desvio_dias=(proj[t.id_tarefa] - o.data_fim).days if o else None, status=t.status.value))

    incluidas = [t.id_tarefa for t in trabalho if t.id_tarefa not in of]
    canceladas = [t.id_tarefa for t in trabalho if t.situacao == "Cancelada"]

    motivos, cor = [], "verde"
    maior = max([m.desvio_dias for m in marcos if m.desvio_dias is not None], default=0)
    if maior > sem["vermelho_desvio_marco_dias"]:
        cor = "vermelho"; motivos.append(f"marco com desvio de {maior} dias (limite {sem['vermelho_desvio_marco_dias']})")
    if atrasadas_pct > sem["vermelho_atrasadas_pct"]:
        cor = "vermelho"; motivos.append(f"{atrasadas_pct:.0f}% das tarefas ativas atrasadas (limite {sem['vermelho_atrasadas_pct']}%)")
    if cor != "vermelho":
        if bloqueadas:
            cor = "amarelo"; motivos.append("há tarefas bloqueadas: " + ", ".join(bloqueadas))
        if maior > 0:
            cor = "amarelo"; motivos.append(f"marco com desvio de {maior} dia(s)")
        if atrasadas_pct > sem["amarelo_atrasadas_pct"]:
            cor = "amarelo"; motivos.append(f"{atrasadas_pct:.0f}% das tarefas ativas atrasadas (limite {sem['amarelo_atrasadas_pct']}%)")
    if cor == "verde":
        motivos.append("nenhum marco com desvio, sem bloqueios e atrasos dentro do limite")

    return Metricas(
        hoje=hoje, total_ativas=total, por_status=por_status,
        pct_geral=round(pct_ponderado(trabalho, progresso_efetivo), 1),
        pct_planejado=round(pct_planejado(oficial, hoje), 1),
        atrasadas=atrasadas, atrasadas_pct=round(atrasadas_pct, 1), bloqueadas=bloqueadas,
        em_risco=_riscos(trabalho, hoje, cfg["risco"]["progresso_abaixo_esperado_pontos"]),
        desvio_tarefas=desvio, marcos=marcos, incluidas=incluidas, canceladas=canceladas,
        semaforo=cor, motivos_semaforo=motivos,
    )


def curva_planejada(oficial: list[Tarefa], passo_dias: int = 1) -> list[tuple[date, float]]:
    ini = min(t.data_inicio for t in oficial) - timedelta(days=1)
    fim = max(t.data_fim for t in oficial)
    pts, d = [], ini
    while d <= fim:
        pts.append((d, pct_planejado(oficial, d)))
        d += timedelta(days=passo_dias)
    if pts[-1][0] != fim:
        pts.append((fim, pct_planejado(oficial, fim)))
    return pts
