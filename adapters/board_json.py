"""Board local em JSON (data/board.json). É o kanban do projeto e também usado nos testes."""
from __future__ import annotations

import json
import os
from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel

from adapters.board_base import (
    CAMPOS_EDITAVEIS, COLUNAS_BOARD, LABEL_CANCELADA, BoardBase, Card, Comentario,
)
from core.config import agora


class _Dados(BaseModel):
    proximo_numero: int = 1
    cards: list[Card] = []


class BoardJson(BoardBase):
    def __init__(self, caminho: Path | str):
        self.caminho = Path(caminho)

    # --- persistência (gravação atômica) ---
    def _ler(self) -> _Dados:
        if not self.caminho.exists():
            return _Dados()
        return _Dados.model_validate_json(self.caminho.read_text(encoding="utf-8"))

    def _gravar(self, d: _Dados) -> None:
        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.caminho.with_suffix(".tmp")
        tmp.write_text(d.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, self.caminho)

    @staticmethod
    def _achar(d: _Dados, numero: int) -> Card:
        for c in d.cards:
            if c.numero == numero:
                return c
        raise KeyError(f"card #{numero} não existe")

    # --- BoardBase ---
    def listar_cards(self) -> list[Card]:
        return self._ler().cards

    def criar_card(self, titulo, descricao, responsavel, data_inicio, data_fim, coluna="A Fazer") -> Card:
        if coluna not in COLUNAS_BOARD:
            raise ValueError(f"coluna inválida: {coluna}")
        d = self._ler()
        n = d.proximo_numero
        d.proximo_numero += 1
        card = Card(numero=n, titulo=titulo, descricao=descricao, responsavel=responsavel,
                    data_inicio=data_inicio, data_fim=data_fim, coluna=coluna,
                    aberto=coluna != "Concluído", url=f"board://card/{n}")
        d.cards.append(card)
        self._gravar(d)
        return card

    def atualizar_card(self, numero: int, campos: dict) -> Card:
        invalidos = set(campos) - set(CAMPOS_EDITAVEIS)
        if invalidos:
            raise ValueError(f"campos não editáveis pelo agente: {sorted(invalidos)}")
        d = self._ler()
        card = self._achar(d, numero)
        for k, v in campos.items():
            setattr(card, k, v)
        self._gravar(d)
        return card

    def cancelar_card(self, numero: int) -> Card:
        d = self._ler()
        card = self._achar(d, numero)
        card.aberto = False
        if LABEL_CANCELADA not in card.labels:
            card.labels.append(LABEL_CANCELADA)
        self._gravar(d)
        return card

    # --- operações do time (a página do kanban): não fazem parte do contrato dos agentes ---
    def mover_card(self, numero: int, coluna: str, antes_de: int | None = None) -> Card:
        """Move o card para `coluna`. Sem `antes_de` ele vai para o fim da coluna; com `antes_de`
        ele fica logo acima desse card (que precisa estar na coluna de destino)."""
        if coluna not in COLUNAS_BOARD:
            raise ValueError(f"coluna inválida: {coluna}")
        d = self._ler()
        card = self._achar(d, numero)
        if card.cancelado:
            raise ValueError("card cancelado não pode ser movido")
        if antes_de == numero:
            raise ValueError("um card não pode ser posicionado antes de si mesmo")
        d.cards = [x for x in d.cards if x.numero != numero]
        pos = len(d.cards)
        if antes_de is not None:
            pos = next((i for i, x in enumerate(d.cards)
                        if x.numero == antes_de and x.coluna == coluna and not x.cancelado), None)
            if pos is None:
                raise ValueError("o card de referência não está na coluna de destino")
        card.coluna = coluna
        card.aberto = coluna != "Concluído"
        d.cards.insert(pos, card)
        self._gravar(d)
        return card

    def comentar(self, numero: int, autor: str, texto: str, quando: datetime | None = None) -> Card:
        d = self._ler()
        card = self._achar(d, numero)
        card.comentarios.append(Comentario(autor=autor, texto=texto, criado_em=quando or agora()))
        self._gravar(d)
        return card
