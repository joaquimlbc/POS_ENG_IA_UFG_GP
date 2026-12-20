"""Agente 3: gera o status report (HTML offline) a partir do cronograma de trabalho + oficial.

Métricas e semáforo vêm do código (core/metricas.py). O LLM só redige o texto da síntese e
nunca altera a cor do semáforo; se o LLM falhar ou não houver chave, usa-se um texto por regras.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel

from adapters.board_base import BoardBase
from agentes.agente1_importar import _id_do_titulo
from core.config import RAIZ, agora, agora_real, carregar_config, hoje as hoje_ref
from core.llm import ClienteLLM, ErroLLM, carregar_prompt, delimitar_dado, pedir_json
from core.metricas import (
    Metricas, calcular_metricas, curva_planejada, esperado_linear, progresso_efetivo, atrasada,
)
from core.modelo import Status, Tarefa
from core.planilha import Caminhos, ler_cronograma, verificar_baseline

CSV_COLUNAS = ["data", "gerado_em", "pct_geral", "pct_planejado", "total", "a_fazer", "em_andamento",
               "bloqueadas", "concluidas", "atrasadas", "em_risco", "semaforo"]
EMOJI = {"verde": "🟢", "amarelo": "🟡", "vermelho": "🔴"}


class Sintese(BaseModel):
    justificativa_semaforo: str = ""
    resumo_executivo: str = ""
    destaques: list[str] = []
    riscos_e_bloqueios: list[str] = []
    proximos_passos: list[str] = []
    recomendacoes_gp: list[str] = []


@dataclass
class ResultadoStatus:
    caminho: Path
    metricas: Metricas
    sintese: Sintese
    origem_sintese: str       # "llm" | "regras"
    orfaos: list[dict]


def d(x: date | None) -> str:
    return x.strftime("%d/%m/%Y") if x else "—"


# --- síntese -----------------------------------------------------------------------------
def sintese_por_regras(m: Metricas, trabalho: list[Tarefa]) -> Sintese:
    por_id = {t.id_tarefa: t for t in trabalho}
    concl = [t for t in trabalho if t.status == Status.CONCLUIDO and t.situacao == "Ativa" and not t.marco]
    return Sintese(
        justificativa_semaforo="Semáforo " + m.semaforo + ": " + "; ".join(m.motivos_semaforo) + ".",
        resumo_executivo=(f"Em {d(m.hoje)}, o projeto está com {m.pct_geral:.0f}% de conclusão ponderada "
                          f"(planejado: {m.pct_planejado:.0f}%). Das {m.total_ativas} atividades ativas, "
                          f"{m.por_status['Concluído']} estão concluídas, {m.por_status['Em Andamento']} em andamento, "
                          f"{m.por_status['Bloqueado']} bloqueadas e {len(m.atrasadas)} atrasadas."),
        destaques=[f"{t.id_tarefa} concluída: {t.titulo}" for t in concl[-5:]],
        riscos_e_bloqueios=(
            [f"{i} bloqueada: {por_id[i].titulo}" for i in m.bloqueadas]
            + [f"{i} atrasada (prazo {d(por_id[i].data_fim)}): {por_id[i].titulo}" for i in m.atrasadas]
            + [f"{r.id_tarefa} em risco: {'; '.join(r.motivos)}" for r in m.em_risco]),
        proximos_passos=[f"{t.id_tarefa} {t.titulo} ({t.responsavel}, até {d(t.data_fim)})"
                         for t in trabalho if t.situacao == "Ativa" and t.status == Status.EM_ANDAMENTO][:6],
        recomendacoes_gp=[f"Revisar o prazo da {i} ou o escopo do marco afetado." for i in m.atrasadas[:3]],
    )


def _comentarios_relevantes(m: Metricas, trabalho: list[Tarefa], board: BoardBase) -> str:
    foco = set(m.atrasadas) | set(m.bloqueadas) | {r.id_tarefa for r in m.em_risco}
    num = {t.id_tarefa: t.issue_number for t in trabalho}
    cards = {k.numero: k for k in board.listar_cards()}
    linhas = []
    for i in sorted(foco):
        k = cards.get(num.get(i) or -1)
        if not k:
            continue
        for com in sorted(k.comentarios, key=lambda x: x.criado_em)[-3:]:
            linhas.append(f"{i} [{com.criado_em:%Y-%m-%d}] {delimitar_dado(com.autor)}: {delimitar_dado(com.texto)}")
    return "\n".join(linhas) or "(nenhum comentário relevante)"


def sintetizar(cliente: ClienteLLM | None, m: Metricas, trabalho: list[Tarefa], board: BoardBase,
               nome_projeto: str) -> tuple[Sintese, str]:
    if cliente is None:
        return sintese_por_regras(m, trabalho), "regras"
    resumo = m.model_dump(mode="json", exclude={"desvio_tarefas"})
    user = (carregar_prompt("agente3_usuario").replace("{{HOJE}}", m.hoje.isoformat())
            .replace("{{PROJETO}}", nome_projeto).replace("{{SEMAFORO}}", m.semaforo)
            .replace("{{METRICAS}}", json.dumps(resumo, ensure_ascii=False, indent=1))
            .replace("{{COMENTARIOS}}", _comentarios_relevantes(m, trabalho, board)))
    try:
        return pedir_json(cliente, carregar_prompt("agente3_sistema"), user, Sintese, max_tokens=2000), "llm"
    except ErroLLM:
        return sintese_por_regras(m, trabalho), "regras"


# --- histórico e gráfico -----------------------------------------------------------------
def registrar_historico(c: Caminhos, m: Metricas, quando: datetime) -> list[dict]:
    c.status_dir.mkdir(parents=True, exist_ok=True)
    arq = c.status_dir / "historico_metricas.csv"
    novo = not arq.exists()
    with open(arq, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUNAS)
        if novo:
            w.writeheader()
        w.writerow({
            "data": m.hoje.isoformat(), "gerado_em": quando.isoformat(), "pct_geral": m.pct_geral,
            "pct_planejado": m.pct_planejado, "total": m.total_ativas, "a_fazer": m.por_status["A Fazer"],
            "em_andamento": m.por_status["Em Andamento"], "bloqueadas": m.por_status["Bloqueado"],
            "concluidas": m.por_status["Concluído"], "atrasadas": len(m.atrasadas),
            "em_risco": len(m.em_risco), "semaforo": m.semaforo})
    with open(arq, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def svg_burnup(planejado: list[tuple[date, float]], historico: list[dict], hoje: date) -> str:
    W, H, ml, mr, mt, mb = 760, 280, 46, 16, 14, 40
    x0, x1 = planejado[0][0], planejado[-1][0]
    span = max((x1 - x0).days, 1)
    X = lambda dt: ml + (dt - x0).days / span * (W - ml - mr)
    Y = lambda v: mt + (1 - v / 100) * (H - mt - mb)
    p = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Burn-up planejado versus realizado" '
         f'style="width:100%;height:auto">']
    for v in (0, 25, 50, 75, 100):
        p.append(f'<line x1="{ml}" x2="{W - mr}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#e5e7eb"/>'
                 f'<text x="{ml - 6}" y="{Y(v) + 4:.1f}" text-anchor="end" font-size="11" fill="#6b7280">{v}%</text>')
    dt = x0
    while dt <= x1:
        p.append(f'<text x="{X(dt):.1f}" y="{H - 20}" text-anchor="middle" font-size="11" fill="#6b7280">'
                 f'{dt:%d/%m}</text>')
        dt = date.fromordinal(dt.toordinal() + 14)
    p.append('<polyline fill="none" stroke="#9ca3af" stroke-width="2" stroke-dasharray="5 4" points="'
             + " ".join(f"{X(a):.1f},{Y(b):.1f}" for a, b in planejado) + '"/>')
    if x0 <= hoje <= x1:
        p.append(f'<line x1="{X(hoje):.1f}" x2="{X(hoje):.1f}" y1="{mt}" y2="{H - mb}" stroke="#f59e0b" '
                 f'stroke-dasharray="3 3"/><text x="{X(hoje) + 4:.1f}" y="{mt + 10}" font-size="11" '
                 f'fill="#b45309">hoje</text>')
    por_dia: dict[date, float] = {}
    for r in historico:                       # uma linha por dia: vale a última geração
        por_dia[date.fromisoformat(r["data"])] = float(r["pct_geral"])
    pts = sorted((a, b) for a, b in por_dia.items() if x0 <= a <= x1)
    if pts:
        p.append('<polyline fill="none" stroke="#2563eb" stroke-width="2.5" points="'
                 + " ".join(f"{X(a):.1f},{Y(b):.1f}" for a, b in pts) + '"/>')
        p += [f'<circle cx="{X(a):.1f}" cy="{Y(b):.1f}" r="3.5" fill="#2563eb"><title>{a:%d/%m}: {b:.0f}%</title></circle>'
              for a, b in pts]
    p.append(f'<g font-size="12"><line x1="{ml + 10}" x2="{ml + 34}" y1="{mt + 6}" y2="{mt + 6}" stroke="#9ca3af" '
             f'stroke-width="2" stroke-dasharray="5 4"/><text x="{ml + 40}" y="{mt + 10}" fill="#374151">Planejado (baseline)</text>'
             f'<line x1="{ml + 190}" x2="{ml + 214}" y1="{mt + 6}" y2="{mt + 6}" stroke="#2563eb" stroke-width="2.5"/>'
             f'<text x="{ml + 220}" y="{mt + 10}" fill="#374151">Realizado</text></g></svg>')
    return "".join(p)


# --- geração -----------------------------------------------------------------------------
def _linhas_tabela(trabalho: list[Tarefa], m: Metricas) -> list[dict]:
    risco = {r.id_tarefa: r.motivos for r in m.em_risco}
    linhas = []
    for t in trabalho:
        dv = m.desvio_tarefas.get(t.id_tarefa)
        if t.situacao == "Cancelada":
            estado = "cancelada"
        elif t.id_tarefa in m.atrasadas:
            estado = "atrasada"
        elif t.status == Status.BLOQUEADO:
            estado = "bloqueada"
        elif t.id_tarefa in risco:
            estado = "risco"
        elif t.status == Status.CONCLUIDO:
            estado = "concluida"
        else:
            estado = ""
        obs = " · ".join(x for x in (t.observacoes, f"Risco: {t.risco}" if t.risco else None) if x)
        linhas.append({
            "id": t.id_tarefa, "titulo": t.titulo, "responsavel": t.responsavel, "marco": t.marco,
            "prazo": d(t.data_fim), "desvio": "—" if dv is None else (f"{dv:+d} d" if dv else "0"),
            "desvio_cls": "" if not dv else ("pos" if dv > 0 else "neg"),
            "status": "Cancelada" if t.situacao == "Cancelada" else t.status.value,
            "progresso": progresso_efetivo(t) if t.situacao == "Ativa" else None,
            "obs": obs, "estado": estado, "alertas": risco.get(t.id_tarefa, []),
        })
    return linhas


def gerar(c: Caminhos, board: BoardBase, cliente: ClienteLLM | None = None,
          hoje: date | None = None, quando: datetime | None = None) -> ResultadoStatus:
    verificar_baseline(c)
    cfg = carregar_config()
    hoje = hoje or hoje_ref(cfg)
    quando = quando or agora()
    trabalho, oficial = ler_cronograma(c.trabalho_xlsx), ler_cronograma(c.oficial_xlsx)
    m = calcular_metricas(trabalho, oficial, hoje, cfg)
    sintese, origem = sintetizar(cliente, m, trabalho, board, cfg["nome_projeto"])

    ids = {t.id_tarefa for t in trabalho}
    orfaos = [{"numero": k.numero, "titulo": k.titulo, "coluna": k.coluna, "responsavel": k.responsavel or "—"}
              for k in board.listar_cards() if not k.cancelado and _id_do_titulo(k.titulo) not in ids]
    historico = registrar_historico(c, m, quando)
    por_id = {t.id_tarefa: t for t in trabalho}

    env = Environment(loader=FileSystemLoader(RAIZ / "templates"), autoescape=select_autoescape(["html", "j2"]))
    html = env.get_template("status.html.j2").render(
        projeto=cfg["nome_projeto"], hoje=d(m.hoje), gerado_em=quando.strftime("%d/%m/%Y %H:%M"),
        m=m, emoji=EMOJI[m.semaforo], sintese=sintese, origem=origem, orfaos=orfaos,
        linhas=_linhas_tabela(trabalho, m), burnup=svg_burnup(curva_planejada(oficial), historico, m.hoje),
        marcos=[{"id": x.id_tarefa, "titulo": x.titulo, "oficial": d(x.fim_oficial), "atual": d(x.fim_projetado),
                 "desvio": x.desvio_dias, "status": x.status} for x in m.marcos],
        incluidas=[{"id": i, "titulo": por_id[i].titulo} for i in m.incluidas],
        canceladas=[{"id": i, "titulo": por_id[i].titulo} for i in m.canceladas],
        concluidas=m.por_status["Concluído"], d=d,
    )
    c.status_dir.mkdir(parents=True, exist_ok=True)
    base = f"status_{m.hoje:%Y-%m-%d}_{agora_real():%H%M%S}"
    destino, n = c.status_dir / f"{base}.html", 1
    while destino.exists():                    # nunca sobrescreve
        destino = c.status_dir / f"{base}_{n}.html"; n += 1
    destino.write_text(html, encoding="utf-8")
    return ResultadoStatus(destino, m, sintese, origem, orfaos)
