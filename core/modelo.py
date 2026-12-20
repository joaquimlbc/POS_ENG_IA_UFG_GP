"""Schemas Pydantic e dono de cada coluna do cronograma.

O dono de cada coluna é a regra central do desenho: ninguém escreve na coluna do outro.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from enum import Enum

from pydantic import BaseModel, field_validator, model_validator


class Status(str, Enum):
    A_FAZER = "A Fazer"
    EM_ANDAMENTO = "Em Andamento"
    BLOQUEADO = "Bloqueado"
    CONCLUIDO = "Concluído"
    CANCELADA = "Cancelada"


class Dono(str, Enum):
    GP = "GP"
    AGENTE1 = "AGENTE1"
    AGENTE2 = "AGENTE2"


# --- colunas, na ordem em que aparecem no cronograma de trabalho ----------------------
COLUNAS_PLANEJAMENTO = [
    "ID_Tarefa", "Fase", "Iteracao", "Titulo", "Descricao", "Responsavel", "Apoio",
    "Data_Inicio", "Data_Fim", "Marco", "Predecessora", "Esforco_h", "Situacao",
]
COLUNAS_VINCULO = ["Issue_Number", "Issue_URL", "Sync_Plano_Em"]
COLUNAS_EXECUCAO = ["Status", "Progresso_%", "Observacoes", "Risco", "Sync_Execucao_Em"]
COLUNAS_AJUSTE = ["Progresso_Manual"]
COLUNAS_TRABALHO = COLUNAS_PLANEJAMENTO + COLUNAS_VINCULO + COLUNAS_EXECUCAO + COLUNAS_AJUSTE

# Quem pode escrever em cada coluna do cronograma de trabalho.
DONO_DA_COLUNA: dict[str, Dono] = {
    **{c: Dono.GP for c in COLUNAS_PLANEJAMENTO},
    **{c: Dono.AGENTE1 for c in COLUNAS_VINCULO},
    **{c: Dono.AGENTE2 for c in COLUNAS_EXECUCAO},
    **{c: Dono.GP for c in COLUNAS_AJUSTE},
}

# Nome da coluna na planilha -> atributo do modelo.
COLUNA_ATRIBUTO = {
    "ID_Tarefa": "id_tarefa", "Fase": "fase", "Iteracao": "iteracao", "Titulo": "titulo",
    "Descricao": "descricao", "Responsavel": "responsavel", "Apoio": "apoio",
    "Data_Inicio": "data_inicio", "Data_Fim": "data_fim", "Marco": "marco",
    "Predecessora": "predecessora", "Esforco_h": "esforco_h", "Situacao": "situacao",
    "Issue_Number": "issue_number", "Issue_URL": "issue_url", "Sync_Plano_Em": "sync_plano_em",
    "Status": "status", "Progresso_%": "progresso", "Observacoes": "observacoes",
    "Risco": "risco", "Sync_Execucao_Em": "sync_execucao_em",
    "Progresso_Manual": "progresso_manual",
}

FASES = ("Concepção", "Elaboração", "Construção", "Transição")
_ID_RE = re.compile(r"^[TM]-\d{2,}$")


class Tarefa(BaseModel):
    # planejamento
    id_tarefa: str
    fase: str
    iteracao: str | None = None
    titulo: str
    descricao: str | None = None
    responsavel: str
    apoio: str | None = None
    data_inicio: date
    data_fim: date
    marco: bool = False
    predecessora: list[str] = []
    esforco_h: float = 0
    situacao: str = "Ativa"
    # vínculo (Agente 1)
    issue_number: int | None = None
    issue_url: str | None = None
    sync_plano_em: datetime | None = None
    # execução (Agente 2)
    status: Status = Status.A_FAZER
    progresso: int = 0
    observacoes: str | None = None
    risco: str | None = None
    sync_execucao_em: datetime | None = None
    # ajuste humano
    progresso_manual: int | None = None

    @field_validator("id_tarefa")
    @classmethod
    def _id(cls, v: str) -> str:
        if not _ID_RE.match(v):
            raise ValueError(f"ID_Tarefa inválido: {v!r} (use T-01 ou M-01)")
        return v

    @field_validator("fase")
    @classmethod
    def _fase(cls, v: str) -> str:
        if v not in FASES:
            raise ValueError(f"Fase inválida: {v!r} (use {', '.join(FASES)})")
        return v

    @field_validator("data_inicio", "data_fim", mode="before")
    @classmethod
    def _data(cls, v):
        if isinstance(v, datetime):
            return v.date()
        if isinstance(v, date):
            return v
        raise ValueError(f"a célula deve ser do tipo data, não texto ou vazia (veio {v!r})")

    @field_validator("situacao")
    @classmethod
    def _situacao(cls, v: str) -> str:
        if v not in ("Ativa", "Cancelada"):
            raise ValueError(f"Situacao inválida: {v!r} (use Ativa ou Cancelada)")
        return v

    @field_validator("progresso", "progresso_manual")
    @classmethod
    def _pct(cls, v):
        if v is not None and not 0 <= v <= 100:
            raise ValueError(f"progresso fora de 0 a 100: {v}")
        return v

    @model_validator(mode="after")
    def _coerencia(self) -> "Tarefa":
        if self.data_fim < self.data_inicio:
            raise ValueError("Data_Fim anterior à Data_Inicio")
        if self.marco != self.id_tarefa.startswith("M-"):
            raise ValueError("Marco deve ser 'Sim' exatamente nos IDs M-xx")
        return self
