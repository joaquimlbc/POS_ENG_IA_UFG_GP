"""Leitura e escrita do Excel, baseline com hash, snapshot e dono de coluna."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import ValidationError

from core.config import agora, agora_real
from core.modelo import (
    COLUNA_ATRIBUTO,
    COLUNAS_PLANEJAMENTO,
    COLUNAS_TRABALHO,
    DONO_DA_COLUNA,
    Dono,
    Tarefa,
)

ABA = "Cronograma"


# --- erros -------------------------------------------------------------------------------
class ErroCronograma(Exception):
    """O arquivo não segue o formato esperado. A mensagem lista todos os problemas."""

    def __init__(self, problemas: list[str]):
        self.problemas = problemas
        super().__init__("\n".join(problemas))


class BaselineAusente(Exception):
    pass


class BaselineAlterada(Exception):
    pass


class ErroProjetoJaIniciado(Exception):
    pass


class ErroDono(Exception):
    """Tentativa de escrever numa coluna que pertence a outro dono."""


class ArquivoEmUso(Exception):
    """O Excel (ou LibreOffice) está com o arquivo aberto."""


# --- caminhos ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Caminhos:
    raiz: Path  # pasta data/

    @property
    def oficial_xlsx(self) -> Path:
        return self.raiz / "oficial" / "cronograma_oficial.xlsx"

    @property
    def lock(self) -> Path:
        return self.raiz / "oficial" / "baseline.lock"

    @property
    def trabalho_xlsx(self) -> Path:
        return self.raiz / "trabalho" / "cronograma_trabalho.xlsx"

    @property
    def historico(self) -> Path:
        return self.raiz / "trabalho" / "historico"

    @property
    def status_dir(self) -> Path:
        return self.raiz / "status"

    @property
    def board_json(self) -> Path:
        return self.raiz / "board.json"


# --- leitura -----------------------------------------------------------------------------
def _limpa(v):
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def _linha_para_dict(cabecalho: list[str], valores: tuple) -> dict:
    d: dict = {}
    for col, v in zip(cabecalho, valores):
        attr = COLUNA_ATRIBUTO.get(col)
        if attr is None:
            continue
        v = _limpa(v)
        if v is None and attr in ("status", "progresso", "marco", "situacao", "esforco_h", "predecessora"):
            continue  # usa o padrão do modelo
        if attr == "marco":
            v = {"Sim": True, "Não": False, "Nao": False}.get(v, v)
        elif attr == "predecessora":
            v = [p.strip() for p in str(v).split(",") if p.strip()]
        elif attr in ("apoio", "iteracao", "id_tarefa") and v is not None:
            v = str(v)
        d[attr] = v
    return d


def ler_cronograma(caminho: Path | str) -> list[Tarefa]:
    """Lê a aba Cronograma e devolve as tarefas validadas.

    Aceita o cronograma oficial (só planejamento, ou com Status/Progresso_%) e o de trabalho.
    Levanta ErroCronograma com todos os problemas encontrados, linha a linha.
    """
    caminho = Path(caminho)
    wb = openpyxl.load_workbook(caminho, data_only=True)
    try:
        if ABA not in wb.sheetnames:
            raise ErroCronograma([f"{caminho.name}: não há a aba '{ABA}'"])
        ws = wb[ABA]
        cabecalho = [str(c.value).strip() if c.value is not None else "" for c in ws[1]]
        ausentes = [c for c in COLUNAS_PLANEJAMENTO if c not in cabecalho]
        if ausentes:
            raise ErroCronograma([f"{caminho.name}: colunas ausentes: {', '.join(ausentes)}"])
        idx_id = cabecalho.index("ID_Tarefa")
        problemas: list[str] = []
        tarefas: list[Tarefa] = []
        for n, linha in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            bruto = _limpa(linha[idx_id]) if idx_id < len(linha) else None
            # linhas de total/observações (texto solto na coluna A) não são tarefas
            if bruto is None or not str(bruto)[:2] in ("T-", "M-"):
                continue
            try:
                tarefas.append(Tarefa.model_validate(_linha_para_dict(cabecalho, linha)))
            except ValidationError as e:
                for err in e.errors():
                    campo = ".".join(str(x) for x in err["loc"]) or "linha"
                    problemas.append(f"linha {n} ({bruto}) {campo}: {err['msg']}")
        problemas += _problemas_de_relacao(tarefas)
        if problemas:
            raise ErroCronograma(problemas)
        if not tarefas:
            raise ErroCronograma([f"{caminho.name}: nenhuma tarefa encontrada"])
        return tarefas
    finally:
        wb.close()


def _problemas_de_relacao(tarefas: list[Tarefa]) -> list[str]:
    problemas: list[str] = []
    ids: set[str] = set()
    for t in tarefas:
        if t.id_tarefa in ids:
            problemas.append(f"{t.id_tarefa}: ID duplicado")
        ids.add(t.id_tarefa)
    for t in tarefas:
        for p in t.predecessora:
            if p not in ids:
                problemas.append(f"{t.id_tarefa}: predecessora {p} não existe")
            if p == t.id_tarefa:
                problemas.append(f"{t.id_tarefa}: predecessora de si mesma")
    return problemas


# --- baseline ----------------------------------------------------------------------------
def sha256(caminho: Path) -> str:
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1 << 16), b""):
            h.update(bloco)
    return h.hexdigest()


def projeto_iniciado(c: Caminhos) -> bool:
    return c.lock.exists()


def iniciar_projeto(origem: Path | str, c: Caminhos) -> dict:
    """Valida o cronograma escolhido, copia para data/oficial/ e grava o baseline.lock."""
    origem = Path(origem)
    if projeto_iniciado(c):
        raise ErroProjetoJaIniciado(
            "Já existe um projeto ativo (data/oficial/baseline.lock). Reinicie o projeto para trocar."
        )
    tarefas = ler_cronograma(origem)  # levanta ErroCronograma se algo estiver errado
    c.oficial_xlsx.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(origem, c.oficial_xlsx)
    lock = {
        "sha256": sha256(c.oficial_xlsx),
        "arquivo_origem": origem.name,
        "criado_em": agora().isoformat(),
        "tarefas": len(tarefas),
    }
    c.lock.write_text(json.dumps(lock, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(c.oficial_xlsx, stat.S_IREAD)  # defesa extra: a baseline é somente leitura
    return lock


def verificar_baseline(c: Caminhos) -> dict:
    """Toda execução chama isto antes de qualquer coisa. Recusa rodar se o hash não confere."""
    if not c.lock.exists() or not c.oficial_xlsx.exists():
        raise BaselineAusente("Nenhum projeto iniciado: use o botão 1 para escolher o cronograma.")
    lock = json.loads(c.lock.read_text(encoding="utf-8"))
    atual = sha256(c.oficial_xlsx)
    if atual != lock["sha256"]:
        raise BaselineAlterada(
            "O cronograma oficial foi alterado depois de congelado "
            f"(esperado {lock['sha256'][:12]}…, atual {atual[:12]}…). Execução recusada."
        )
    return lock


# --- cronograma de trabalho --------------------------------------------------------------
def _valor_celula(t: Tarefa, coluna: str):
    v = getattr(t, COLUNA_ATRIBUTO[coluna])
    if coluna == "Marco":
        return "Sim" if v else "Não"
    if coluna == "Predecessora":
        return ", ".join(v) or None
    if coluna == "Status":
        return v.value
    return v


def criar_trabalho_v0(c: Caminhos) -> bool:
    """Cria a v0 do cronograma de trabalho como cópia da baseline. Devolve False se já existia."""
    verificar_baseline(c)
    if c.trabalho_xlsx.exists():
        return False
    tarefas = ler_cronograma(c.oficial_xlsx)
    c.trabalho_xlsx.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = ABA
    ws.append(COLUNAS_TRABALHO)
    for col in range(1, len(COLUNAS_TRABALHO) + 1):
        cel = ws.cell(row=1, column=col)
        cel.font = Font(bold=True, color="FFFFFF")
        cel.fill = PatternFill("solid", fgColor={Dono.GP: "1F4E78", Dono.AGENTE1: "7F6000", Dono.AGENTE2: "375623"}[
            DONO_DA_COLUNA[COLUNAS_TRABALHO[col - 1]]])
        cel.alignment = Alignment(vertical="center", wrap_text=True)
    for t in tarefas:
        ws.append([_valor_celula(t, col) for col in COLUNAS_TRABALHO])
    for row in ws.iter_rows(min_row=2):
        for cel in row:
            nome = COLUNAS_TRABALHO[cel.column - 1]
            if nome in ("Data_Inicio", "Data_Fim"):
                cel.number_format = "yyyy-mm-dd"
            elif nome in ("Sync_Plano_Em", "Sync_Execucao_Em"):
                cel.number_format = "yyyy-mm-dd hh:mm"
    larguras = {"Titulo": 44, "Descricao": 50, "Apoio": 30, "Observacoes": 40, "Risco": 30, "Issue_URL": 36}
    for i, nome in enumerate(COLUNAS_TRABALHO, start=1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = larguras.get(nome, 14)
    ws.freeze_panes = "B2"
    wb.save(c.trabalho_xlsx)
    return True


def arquivo_em_uso(caminho: Path | str) -> bool:
    """True se o Excel/LibreOffice estiver com o arquivo aberto."""
    caminho = Path(caminho)
    if (caminho.parent / f"~${caminho.name}").exists():
        return True
    if (caminho.parent / f".~lock.{caminho.name}#").exists():
        return True
    try:
        with open(caminho, "r+b"):
            return False
    except PermissionError:
        return True


def snapshot(caminho: Path, c: Caminhos) -> Path:
    quando = agora_real()
    c.historico.mkdir(parents=True, exist_ok=True)
    destino = c.historico / f"{caminho.stem}_{quando:%Y-%m-%d_%H%M%S}.xlsx"
    shutil.copy2(caminho, destino)
    return destino


def gravar_colunas(
    c: Caminhos,
    dono: Dono,
    alteracoes: dict[str, dict[str, object]],
    quando: datetime | None = None,
) -> Path | None:
    """Única porta de escrita no cronograma de trabalho.

    alteracoes: {id_tarefa: {coluna: valor}}. Só aceita colunas do `dono`.
    Confere a baseline, recusa se o arquivo estiver aberto e tira snapshot antes de gravar.
    Devolve o caminho do snapshot (ou None se não havia nada a gravar).
    """
    verificar_baseline(c)
    for id_, cols in alteracoes.items():
        for col in cols:
            if col not in DONO_DA_COLUNA:
                raise ErroDono(f"Coluna desconhecida: {col}")
            if DONO_DA_COLUNA[col] != dono:
                raise ErroDono(
                    f"{dono.value} não pode escrever em '{col}' (dono: {DONO_DA_COLUNA[col].value})"
                )
    if not alteracoes:
        return None
    if arquivo_em_uso(c.trabalho_xlsx):
        raise ArquivoEmUso(
            f"{c.trabalho_xlsx.name} está aberto no Excel/LibreOffice. Feche o arquivo e tente de novo."
        )
    copia = snapshot(c.trabalho_xlsx, c)
    wb = openpyxl.load_workbook(c.trabalho_xlsx)
    try:
        ws = wb[ABA]
        cabecalho = [str(x.value) if x.value is not None else "" for x in ws[1]]
        linhas = {str(ws.cell(row=r, column=1).value): r for r in range(2, ws.max_row + 1)}
        for id_, cols in alteracoes.items():
            if id_ not in linhas:
                raise ErroCronograma([f"{id_}: tarefa não existe no cronograma de trabalho"])
            for col, valor in cols.items():
                if col not in cabecalho:
                    raise ErroCronograma([f"coluna '{col}' não existe no cronograma de trabalho"])
                ws.cell(row=linhas[id_], column=cabecalho.index(col) + 1).value = _para_celula(valor)
        wb.save(c.trabalho_xlsx)
    finally:
        wb.close()
    return copia


def _para_celula(valor):
    if hasattr(valor, "value") and not isinstance(valor, (datetime, date)):
        return valor.value  # enums
    return valor


def incluir_tarefa(c: Caminhos, valores: dict[str, object]) -> Path:
    """O GP inclui uma tarefa nova no cronograma de trabalho (só colunas de planejamento/ajuste)."""
    verificar_baseline(c)
    for col in valores:
        if DONO_DA_COLUNA.get(col) != Dono.GP:
            raise ErroDono(f"'{col}' não é coluna do GP: não pode ser preenchida ao incluir uma tarefa")
    if arquivo_em_uso(c.trabalho_xlsx):
        raise ArquivoEmUso(f"{c.trabalho_xlsx.name} está aberto no Excel/LibreOffice. Feche e tente de novo.")
    copia = snapshot(c.trabalho_xlsx, c)
    wb = openpyxl.load_workbook(c.trabalho_xlsx)
    try:
        ws = wb[ABA]
        cabecalho = [str(x.value) if x.value is not None else "" for x in ws[1]]
        if str(valores.get("ID_Tarefa")) in {str(ws.cell(row=r, column=1).value) for r in range(2, ws.max_row + 1)}:
            raise ErroCronograma([f"{valores.get('ID_Tarefa')}: já existe no cronograma de trabalho"])
        ws.append([_para_celula(valores.get(col)) for col in cabecalho])
        for i, col in enumerate(cabecalho, start=1):
            if col in ("Data_Inicio", "Data_Fim"):
                ws.cell(row=ws.max_row, column=i).number_format = "yyyy-mm-dd"
        wb.save(c.trabalho_xlsx)
    finally:
        wb.close()
    return copia
