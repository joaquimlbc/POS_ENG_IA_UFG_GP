"""Cenário de demonstração (F6): simula o time (passo 2) e o replanejamento do GP (passo 4).

Existe só para demonstrar o ciclo sem depender de pessoas: faz exatamente o que o time faria no
kanban e o que o GP faria no Excel. Requer o projeto importado com o cronograma de teste.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from adapters.board_base import BoardBase
from core.config import agora
from core.modelo import Dono
from core.planilha import Caminhos, ErroCronograma, gravar_colunas, incluir_tarefa, ler_cronograma

DATA_DEMO = "2026-12-30"          # a Construção começou em 23/12: T-13 e T-14 estão no meio
MARCA = "[demo]"


def _card(board: BoardBase, id_: str):
    k = next((x for x in board.listar_cards() if x.titulo.startswith(f"[{id_}]")), None)
    if k is None:
        raise ValueError(f"card [{id_}] não existe: importe o cronograma de teste primeiro (botão 1)")
    return k


def passo2_time(board: BoardBase) -> list[str]:
    """O time move cards e comenta: T-13 em andamento (60%) e T-14 bloqueada, sem percentual no texto."""
    t13, t14 = _card(board, "T-13"), _card(board, "T-14")
    if any(MARCA in c.texto for c in t13.comentarios):
        raise ValueError("o passo 2 da demonstração já foi aplicado")
    quando = agora()
    board.mover_card(t13.numero, "Em Andamento")
    board.comentar(t13.numero, "desenvolvedor1", f"{MARCA} 60%, aguardando acesso à base de testes", quando - timedelta(hours=3))
    board.mover_card(t14.numero, "Bloqueado")
    board.comentar(t14.numero, "analista-de-testes",
                   f"{MARCA} Casos de teste prontos para 2 dos 4 módulos; o restante está parado sem o ambiente de homologação.",
                   quando - timedelta(hours=2))
    return ["T-13 → Em Andamento, comentário '60%, aguardando acesso à base de testes'",
            "T-14 → Bloqueado, comentário sobre o ambiente de homologação"]


def passo4_gp(c: Caminhos) -> list[str]:
    """O GP replaneja no Excel: adia a T-17 em 3 dias, inclui a T-26 e cancela a T-23."""
    tarefas = {t.id_tarefa: t for t in ler_cronograma(c.trabalho_xlsx)}
    if "T-26" in tarefas:
        raise ValueError("o passo 4 da demonstração já foi aplicado")
    for id_ in ("T-17", "T-22", "T-23"):
        if id_ not in tarefas:
            raise ErroCronograma([f"{id_} não existe: o passo 4 usa o cronograma de teste"])
    novo_fim = datetime.combine(tarefas["T-17"].data_fim + timedelta(days=3), datetime.min.time())
    gravar_colunas(c, Dono.GP, {"T-17": {"Data_Fim": novo_fim}, "T-23": {"Situacao": "Cancelada"}})
    ini = tarefas["T-22"].data_fim + timedelta(days=1)
    incluir_tarefa(c, {
        "ID_Tarefa": "T-26", "Fase": "Transição", "Titulo": "Plano de contingência de implantação",
        "Descricao": "Trabalho não previsto na baseline, incluído pelo GP.", "Responsavel": "gerente-de-projetos",
        "Data_Inicio": datetime.combine(ini, datetime.min.time()),
        "Data_Fim": datetime.combine(ini + timedelta(days=2), datetime.min.time()),
        "Marco": "Não", "Predecessora": "T-22", "Esforco_h": 12, "Situacao": "Ativa"})
    return [f"T-17: Data_Fim adiada 3 dias (agora {novo_fim:%d/%m/%Y})", "T-26 incluída (Plano de contingência)",
            "T-23 marcada como Cancelada"]
