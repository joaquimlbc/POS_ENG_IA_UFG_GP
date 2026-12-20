"""Agente 1: sincroniza Cronograma de trabalho -> Kanban.

Fluxo: planejar() calcula o plano (código determinístico) -> o humano confirma -> aplicar().
Regras: cria, vincula, atualiza e cancela; nunca altera a coluna de um card existente;
idempotente (rodar duas vezes seguidas não gera mudança na segunda).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from adapters.board_base import BoardBase, Card
from core.modelo import Dono, Status, Tarefa
from core.planilha import (
    ArquivoEmUso, Caminhos, arquivo_em_uso, criar_trabalho_v0, gravar_colunas, ler_cronograma,
    verificar_baseline,
)
from pydantic import BaseModel

CRIAR, VINCULAR, ATUALIZAR, CANCELAR = "criar", "vincular", "atualizar", "cancelar"
CAMPOS_COMPARADOS = ("titulo", "descricao", "responsavel", "data_inicio", "data_fim")


class PlanoDesatualizado(Exception):
    """O cronograma ou o board mudou entre a prévia do plano e a confirmação."""


class Acao(BaseModel):
    tipo: str
    id_tarefa: str
    numero: int | None = None                      # card existente (vincular/atualizar/cancelar)
    mudancas: dict[str, list[str]] = {}            # campo -> [antes, depois], para exibição
    coluna_inicial: str | None = None              # só para "criar"


class Plano(BaseModel):
    modo: str                                      # "inicial" | "sincronizacao"
    acoes: list[Acao] = []
    avisos: list[str] = []

    @property
    def vazio(self) -> bool:
        return not self.acoes

    def contagem(self) -> dict[str, int]:
        return {t: sum(a.tipo == t for a in self.acoes) for t in (CRIAR, VINCULAR, ATUALIZAR, CANCELAR)}

    def resumo(self) -> str:
        if self.vazio:
            return "Nenhuma mudança: o board já reflete o cronograma."
        n = self.contagem()
        return f"{len(self.acoes)} mudanças: {n[CRIAR]} criar, {n[VINCULAR]} vincular, " \
               f"{n[ATUALIZAR]} atualizar, {n[CANCELAR]} cancelar"


@dataclass
class Resultado:
    plano: Plano
    snapshot: object | None = None
    log: list[str] = field(default_factory=list)


# --- conteúdo do card --------------------------------------------------------------------
def titulo_card(t: Tarefa) -> str:
    return f"[{t.id_tarefa}] {t.titulo}"


def corpo_card(t: Tarefa) -> str:
    partes = [t.descricao or ""]
    fase = t.fase + (f" · {t.iteracao}" if t.iteracao else "")
    partes.append(f"Fase: {fase}" + (" · Marco do projeto" if t.marco else ""))
    if t.apoio:
        partes.append(f"Apoio: {t.apoio}")
    if t.predecessora:
        partes.append("Predecessoras: " + ", ".join(t.predecessora))
    return "\n\n".join(p for p in partes if p)


def _esperado(t: Tarefa) -> dict:
    return {"titulo": titulo_card(t), "descricao": corpo_card(t), "responsavel": t.responsavel,
            "data_inicio": t.data_inicio, "data_fim": t.data_fim}


def _id_do_titulo(titulo: str) -> str | None:
    if titulo.startswith("[") and "]" in titulo:
        return titulo[1:titulo.index("]")]
    return None


def _coluna_inicial(t: Tarefa) -> str:
    """Status inicial vindo do cronograma (ex.: fases já concluídas no cenário de teste)."""
    return t.status.value if t.status in (Status.EM_ANDAMENTO, Status.BLOQUEADO, Status.CONCLUIDO) else "A Fazer"


# --- plano -------------------------------------------------------------------------------
def planejar(c: Caminhos, board: BoardBase) -> Plano:
    verificar_baseline(c)
    inicial = not c.trabalho_xlsx.exists()
    tarefas = ler_cronograma(c.oficial_xlsx if inicial else c.trabalho_xlsx)
    cards = board.listar_cards()
    por_numero = {k.numero: k for k in cards}
    por_id: dict[str, Card] = {}
    for k in cards:
        i = _id_do_titulo(k.titulo)
        if i and i not in por_id:
            por_id[i] = k

    plano = Plano(modo="inicial" if inicial else "sincronizacao")
    for t in tarefas:
        card = por_numero.get(t.issue_number) if t.issue_number else None
        if card is None:
            card = por_id.get(t.id_tarefa)           # órfão adotado / recuperação de falha
        cancelada = t.situacao == "Cancelada"

        if card is None:
            if not cancelada:
                plano.acoes.append(Acao(tipo=CRIAR, id_tarefa=t.id_tarefa, coluna_inicial=_coluna_inicial(t)))
            continue
        if card.numero != t.issue_number:
            plano.acoes.append(Acao(tipo=VINCULAR, id_tarefa=t.id_tarefa, numero=card.numero))
        if cancelada:
            if not card.cancelado:
                plano.acoes.append(Acao(tipo=CANCELAR, id_tarefa=t.id_tarefa, numero=card.numero))
            continue
        if card.cancelado:
            plano.avisos.append(f"{t.id_tarefa}: tarefa ativa, mas o card #{card.numero} está cancelado")
            continue
        esp = _esperado(t)
        mud = {k: [str(getattr(card, k) or ""), str(v or "")] for k, v in esp.items()
               if getattr(card, k) != v and (getattr(card, k) or v)}
        if mud:
            plano.acoes.append(Acao(tipo=ATUALIZAR, id_tarefa=t.id_tarefa, numero=card.numero, mudancas=mud))
    return plano


# --- aplicação ---------------------------------------------------------------------------
def aplicar(c: Caminhos, board: BoardBase, plano: Plano | None = None,
            quando: datetime | None = None) -> Resultado:
    """Executa o plano. Se `plano` for dado (o que o humano viu), ele deve ainda ser o plano atual."""
    atual = planejar(c, board)
    if plano is not None and plano.acoes != atual.acoes:
        raise PlanoDesatualizado("O cronograma ou o board mudou desde a prévia. Gere o plano de novo.")
    res = Resultado(plano=atual)
    if atual.vazio:
        return res
    if c.trabalho_xlsx.exists() and arquivo_em_uso(c.trabalho_xlsx):
        raise ArquivoEmUso(f"{c.trabalho_xlsx.name} está aberto no Excel/LibreOffice. Feche e tente de novo.")

    criar_trabalho_v0(c)                       # modo inicial: baseline vira a v0 (idempotente)
    quando = quando or datetime.now().replace(microsecond=0)
    tarefas = {t.id_tarefa: t for t in ler_cronograma(c.trabalho_xlsx)}
    vinculos: dict[str, dict] = {}

    for a in atual.acoes:
        t = tarefas[a.id_tarefa]
        if a.tipo == CRIAR:
            k = board.criar_card(titulo_card(t), corpo_card(t), t.responsavel, t.data_inicio, t.data_fim,
                                 coluna=a.coluna_inicial or "A Fazer")
            res.log.append(f"criado #{k.numero} {k.titulo}")
        elif a.tipo == VINCULAR:
            k = next(x for x in board.listar_cards() if x.numero == a.numero)
            res.log.append(f"vinculado {a.id_tarefa} ao card #{k.numero}")
        elif a.tipo == ATUALIZAR:
            k = board.atualizar_card(a.numero, _esperado(t))
            res.log.append(f"atualizado #{k.numero} ({', '.join(a.mudancas)})")
        else:
            k = board.cancelar_card(a.numero)
            res.log.append(f"cancelado #{k.numero} {k.titulo}")
        v = vinculos.setdefault(a.id_tarefa, {})
        v.update({"Issue_Number": k.numero, "Issue_URL": k.url, "Sync_Plano_Em": quando})

    res.snapshot = gravar_colunas(c, Dono.AGENTE1, vinculos, quando=quando)
    return res
