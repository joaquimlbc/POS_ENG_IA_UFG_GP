"""Agente 2: lê o Kanban e atualiza as colunas de EXECUÇÃO do cronograma de trabalho.

Ordem de decisão do progresso (regras primeiro, LLM só para o que sobra):
  1. Progresso_Manual preenchido (GP)           -> prevalece sobre tudo
  2. Status Concluído / card fechado            -> 100
  3. A Fazer                                    -> 0
  4. percentual explícito no comentário recente -> usa o valor (máx. 99)
  5. Em Andamento/Bloqueado com comentários novos -> LLM (0-99, regressão só com justificativa)
  6. nada novo                                  -> mantém o que já estava
Nunca escreve em colunas de planejamento nem de vínculo (garantido por `gravar_colunas`).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from adapters.board_base import BoardBase, Card, Comentario
from agentes.agente1_importar import PlanoDesatualizado, _id_do_titulo
from core.config import agora, hoje as hoje_ref
from core.llm import ClienteLLM, ErroLLM, carregar_prompt, delimitar_dado, pedir_json
from core.modelo import Dono, Status, Tarefa
from core.planilha import (
    Caminhos, ErroCronograma, gravar_colunas, ler_cronograma, sha256, verificar_baseline,
)

_PCT = re.compile(r"(?<![\d.])(\d{1,3})\s*%")


class SemCronogramaDeTrabalho(Exception):
    pass


class Risco(BaseModel):
    existe: bool = False
    descricao: str = ""


class EstimativaLLM(BaseModel):
    id_tarefa: str
    progresso_percentual: int = Field(ge=0, le=100)
    resumo_observacoes: str = ""
    risco: Risco = Risco()
    justificativa: str = ""
    regressao: bool = False


class Mudanca(BaseModel):
    id_tarefa: str
    campos: dict[str, list[Any]] = {}      # coluna -> [antes, depois] (só para exibição)
    valores: dict[str, Any] = {}           # coluna -> valor a gravar (inclui Sync_Execucao_Em)
    origem: str = ""                       # manual | status | comentario | llm | sync
    justificativa: str = ""


class Orfao(BaseModel):
    numero: int
    titulo: str
    coluna: str


class PlanoExecucao(BaseModel):
    mudancas: list[Mudanca] = []
    orfaos: list[Orfao] = []
    avisos: list[str] = []
    chamadas_llm: int = 0
    impressao: str = ""

    @property
    def vazio(self) -> bool:
        return not self.mudancas

    def resumo(self) -> str:
        reais = [m for m in self.mudancas if m.campos]
        return (f"{len(reais)} tarefas com mudança de execução, {len(self.orfaos)} cards não planejados, "
                f"{self.chamadas_llm} estimativas da IA")


# --- utilitários -------------------------------------------------------------------------
def impressao(c: Caminhos, board: BoardBase) -> str:
    """Identifica o estado do cronograma de trabalho + board no momento do plano."""
    cards = json.dumps([k.model_dump(mode="json") for k in sorted(board.listar_cards(), key=lambda k: k.numero)],
                       sort_keys=True)
    h = hashlib.sha256((sha256(c.trabalho_xlsx) + cards).encode("utf-8"))
    return h.hexdigest()


def percentual_explicito(comentarios: list[Comentario]) -> int | None:
    """Percentual do comentário mais recente que traga um número explícito."""
    for com in sorted(comentarios, key=lambda x: x.criado_em, reverse=True):
        achados = [int(x) for x in _PCT.findall(com.texto) if int(x) <= 100]
        if achados:
            return achados[-1]
    return None


def status_do_card(card: Card) -> Status:
    if card.cancelado:
        return Status.CANCELADA
    if not card.aberto:
        return Status.CONCLUIDO
    return Status(card.coluna)


def _fmt(v):
    return v.isoformat(sep=" ") if isinstance(v, datetime) else v


def _comentarios_para_prompt(coms: list[Comentario]) -> str:
    return "\n".join(
        f"[{k.criado_em:%Y-%m-%d %H:%M}] {delimitar_dado(k.autor)}: {delimitar_dado(k.texto)}"
        for k in sorted(coms, key=lambda x: x.criado_em)
    )


def estimar(cliente: ClienteLLM, t: Tarefa, card: Card, novos: list[Comentario], hoje) -> EstimativaLLM:
    user = (carregar_prompt("agente2_usuario")
            .replace("{{ID}}", t.id_tarefa).replace("{{TITULO}}", t.titulo)
            .replace("{{RESPONSAVEL}}", t.responsavel)
            .replace("{{INICIO}}", t.data_inicio.isoformat()).replace("{{FIM}}", t.data_fim.isoformat())
            .replace("{{COLUNA}}", card.coluna).replace("{{PROGRESSO_ATUAL}}", str(t.progresso))
            .replace("{{OBSERVACOES}}", delimitar_dado(t.observacoes or "(nenhuma)"))
            .replace("{{HOJE}}", hoje.isoformat())
            .replace("{{COMENTARIOS}}", _comentarios_para_prompt(novos)))
    est = pedir_json(cliente, carregar_prompt("agente2_sistema"), user, EstimativaLLM)
    if est.id_tarefa != t.id_tarefa:
        raise ErroLLM(f"o modelo respondeu para {est.id_tarefa}, não para {t.id_tarefa}")
    return est


# --- plano -------------------------------------------------------------------------------
def planejar(c: Caminhos, board: BoardBase, cliente: ClienteLLM | None = None,
             quando: datetime | None = None) -> PlanoExecucao:
    verificar_baseline(c)
    if not c.trabalho_xlsx.exists():
        raise SemCronogramaDeTrabalho("Cronograma de trabalho inexistente: rode o botão 1 primeiro.")
    quando = quando or agora()
    tarefas = ler_cronograma(c.trabalho_xlsx)
    cards = board.listar_cards()
    por_numero = {k.numero: k for k in cards}
    ids = {t.id_tarefa for t in tarefas}
    plano = PlanoExecucao(impressao=impressao(c, board))

    for t in tarefas:
        card = por_numero.get(t.issue_number) if t.issue_number else None
        if card is None:
            if t.situacao == "Ativa":
                plano.avisos.append(f"{t.id_tarefa}: sem card no board (rode o botão 1)")
            continue
        novos = [k for k in card.comentarios if t.sync_execucao_em is None or k.criado_em > t.sync_execucao_em]
        m = _avaliar(t, card, novos, cliente, plano, quando)
        if m:
            plano.mudancas.append(m)

    for k in cards:
        if not k.cancelado and _id_do_titulo(k.titulo) not in ids:
            plano.orfaos.append(Orfao(numero=k.numero, titulo=k.titulo, coluna=k.coluna))
    return plano


def _avaliar(t: Tarefa, card: Card, novos: list[Comentario], cliente: ClienteLLM | None,
             plano: PlanoExecucao, quando: datetime) -> Mudanca | None:
    status = Status.CANCELADA if t.situacao == "Cancelada" else status_do_card(card)
    novo: dict[str, Any] = {"Status": status.value}
    origem, justificativa = "status", ""

    if status == Status.CANCELADA:
        prog = t.progresso
    elif t.progresso_manual is not None:
        prog, origem = t.progresso_manual, "manual"
    elif status == Status.CONCLUIDO:
        prog = 100
    elif status == Status.A_FAZER:
        prog = 0
    else:  # Em Andamento ou Bloqueado
        prog = min(t.progresso, 99)          # mantém o que havia (reaberto nunca fica em 100)
        explicito = percentual_explicito(novos)
        estimativa = None
        if novos and cliente is not None:
            try:
                estimativa = estimar(cliente, t, card, novos, hoje_ref())
                plano.chamadas_llm += 1
            except ErroLLM as e:
                plano.avisos.append(f"{t.id_tarefa}: estimativa da IA indisponível ({e})")
        elif novos and explicito is None:
            plano.avisos.append(f"{t.id_tarefa}: comentários novos sem percentual e sem IA ativa")

        if explicito is not None:
            prog, origem = min(explicito, 99), "comentario"
        elif estimativa is not None:
            est = min(estimativa.progresso_percentual, 99)
            if est < t.progresso and not (estimativa.regressao and estimativa.justificativa.strip()):
                plano.avisos.append(f"{t.id_tarefa}: IA propôs regressão ({t.progresso}% → {est}%) sem "
                                    "justificativa; mantido")
            else:
                prog, origem, justificativa = est, "llm", estimativa.justificativa
        if estimativa is not None:
            novo["Observacoes"] = estimativa.resumo_observacoes or None
            novo["Risco"] = estimativa.risco.descricao if estimativa.risco.existe else None
            justificativa = justificativa or estimativa.justificativa

    novo["Progresso_%"] = prog
    atual = {"Status": t.status.value, "Progresso_%": t.progresso,
             "Observacoes": t.observacoes, "Risco": t.risco}
    campos = {k: [atual[k], v] for k, v in novo.items() if v != atual[k]}
    if not campos and not novos:
        return None
    valores = {k: novo[k] for k in campos}
    valores["Sync_Execucao_Em"] = quando
    return Mudanca(id_tarefa=t.id_tarefa, campos=campos, valores=valores,
                   origem=origem if campos else "sync", justificativa=justificativa)


# --- aplicação ---------------------------------------------------------------------------
def aplicar(c: Caminhos, board: BoardBase, plano: PlanoExecucao) -> Any:
    """Grava o plano confirmado. Só toca em colunas de execução (Dono.AGENTE2)."""
    verificar_baseline(c)
    if impressao(c, board) != plano.impressao:
        raise PlanoDesatualizado("O cronograma ou o board mudou desde a prévia. Gere o plano de novo.")
    if plano.vazio:
        return None
    return gravar_colunas(c, Dono.AGENTE2, {m.id_tarefa: m.valores for m in plano.mudancas})
