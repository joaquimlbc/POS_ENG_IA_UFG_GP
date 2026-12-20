"""Contrato do board (kanban). Os agentes só conhecem esta interface."""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime

from pydantic import BaseModel

COLUNAS_BOARD = ["A Fazer", "Em Andamento", "Bloqueado", "Concluído"]
LABEL_CANCELADA = "cancelada"


class Comentario(BaseModel):
    autor: str
    texto: str
    criado_em: datetime


class Card(BaseModel):
    numero: int
    titulo: str
    descricao: str = ""
    responsavel: str | None = None
    data_inicio: date | None = None
    data_fim: date | None = None
    coluna: str = "A Fazer"
    aberto: bool = True
    labels: list[str] = []
    comentarios: list[Comentario] = []
    url: str = ""

    @property
    def cancelado(self) -> bool:
        return LABEL_CANCELADA in self.labels


CAMPOS_EDITAVEIS = ("titulo", "descricao", "responsavel", "data_inicio", "data_fim")


class BoardBase(ABC):
    """Operações que os agentes usam. O Agente 1 nunca altera a coluna de um card existente."""

    @abstractmethod
    def listar_cards(self) -> list[Card]: ...

    @abstractmethod
    def criar_card(self, titulo: str, descricao: str, responsavel: str | None,
                   data_inicio: date | None, data_fim: date | None, coluna: str = "A Fazer") -> Card: ...

    @abstractmethod
    def atualizar_card(self, numero: int, campos: dict) -> Card:
        """Atualiza só os campos de CAMPOS_EDITAVEIS (nunca a coluna)."""

    @abstractmethod
    def cancelar_card(self, numero: int) -> Card:
        """Fecha o card e aplica a label 'cancelada'. Nunca apaga."""
