"""Página local: 3 botões (agentes) + kanban com arrastar e soltar. FastAPI + um HTML único.

Executar:  .venv\\Scripts\\python.exe -m uvicorn app:app --port 8000
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from dotenv import dotenv_values
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from adapters.board_base import COLUNAS_BOARD
from adapters.board_json import BoardJson
from agentes import agente1_importar as a1, agente2_atualizar as a2, agente3_status as a3
from core import demo
from core.config import RAIZ, agora, agora_real, carregar_config, hoje as hoje_ref
from core.llm import ClienteAnthropic, ClienteLLM
from core.planilha import (
    ArquivoEmUso, BaselineAlterada, BaselineAusente, Caminhos, ErroCronograma, ErroProjetoJaIniciado,
    iniciar_projeto, ler_cronograma, projeto_iniciado, verificar_baseline,
)

_NOME_STATUS = re.compile(r"^status_[\d-]+_\d+(_\d+)?\.html$")


def tem_chave() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or dotenv_values(RAIZ / ".env").get("ANTHROPIC_API_KEY"))


def fabrica_padrao() -> ClienteLLM | None:
    return ClienteAnthropic() if tem_chave() else None


class Estado:
    def __init__(self, raiz_dados: Path, pasta_cron: Path, fabrica_cliente: Callable[[], ClienteLLM | None]):
        self.c = Caminhos(raiz_dados)
        self.board = BoardJson(self.c.board_json)
        self.cron = pasta_cron
        self.fabrica = fabrica_cliente
        self.planos: dict[str, dict] = {}

    # --- log de execuções (rodapé da página) ---
    @property
    def arq_log(self) -> Path:
        return self.c.raiz / "log.jsonl"

    def log(self, agente: str, texto: str, ok: bool = True) -> None:
        self.c.raiz.mkdir(parents=True, exist_ok=True)
        reg = {"quando": agora_real().isoformat(), "negocio": agora().isoformat(), "agente": agente,
               "texto": texto, "ok": ok}
        with open(self.arq_log, "a", encoding="utf-8") as f:
            f.write(json.dumps(reg, ensure_ascii=False) + "\n")

    def ler_log(self) -> list[dict]:
        if not self.arq_log.exists():
            return []
        return [json.loads(x) for x in self.arq_log.read_text(encoding="utf-8").splitlines() if x.strip()]

    def cliente(self, usar_ia: bool) -> ClienteLLM | None:
        return self.fabrica() if usar_ia else None


# --- requisições -------------------------------------------------------------------------
class ReqPlano1(BaseModel):
    arquivo: str | None = None


class ReqIA(BaseModel):
    usar_ia: bool = False


class ReqConfirmar(BaseModel):
    plano_id: str


class ReqMover(BaseModel):
    numero: int
    coluna: str
    antes_de: int | None = None      # posiciona logo acima deste card; vazio = fim da coluna


class ReqComentar(BaseModel):
    numero: int
    autor: str
    texto: str


class ReqOrfao(BaseModel):
    titulo: str
    responsavel: str | None = None


class ReqData(BaseModel):
    data: str | None = None


class ReqReiniciar(BaseModel):
    confirmar: bool = False


def criar_app(raiz_dados: Path | None = None, pasta_cron: Path | None = None,
              fabrica_cliente: Callable[[], ClienteLLM | None] = fabrica_padrao) -> FastAPI:
    cfg = carregar_config()
    est = Estado(raiz_dados or RAIZ / cfg["pasta_dados"], pasta_cron or RAIZ / cfg["pasta_cronogramas"],
                 fabrica_cliente)
    app = FastAPI(title="Gestão de projeto com agentes de IA")
    app.state.est = est

    # --- erros -> JSON legível pela página ---
    def erro(status: int, e: Exception, **extra):
        return JSONResponse(status_code=status, content={"erro": str(e), "tipo": type(e).__name__, **extra})

    @app.exception_handler(BaselineAlterada)
    @app.exception_handler(BaselineAusente)
    @app.exception_handler(a1.PlanoDesatualizado)
    @app.exception_handler(ErroProjetoJaIniciado)
    @app.exception_handler(a2.SemCronogramaDeTrabalho)
    async def _conflito(_: Request, e: Exception):
        return erro(409, e)

    @app.exception_handler(ArquivoEmUso)
    async def _em_uso(_: Request, e: Exception):
        return erro(423, e)

    @app.exception_handler(ErroCronograma)
    async def _cron(_: Request, e: ErroCronograma):
        return erro(422, e, problemas=e.problemas)

    @app.exception_handler(KeyError)
    @app.exception_handler(ValueError)
    async def _invalido(_: Request, e: Exception):
        return erro(400, e)

    # --- páginas ---
    @app.get("/")
    def pagina():
        return FileResponse(RAIZ / "templates" / "app.html", media_type="text/html; charset=utf-8")

    @app.get("/status/{nome}")
    def ver_status(nome: str):
        if not _NOME_STATUS.match(nome) or not (est.c.status_dir / nome).exists():
            return JSONResponse(status_code=404, content={"erro": "relatório não encontrado"})
        return FileResponse(est.c.status_dir / nome, media_type="text/html; charset=utf-8")

    # --- estado ---
    def cronogramas() -> list[str]:
        return sorted(p.name for p in est.cron.glob("*.xlsx") if not p.name.startswith("~$")) if est.cron.exists() else []

    def titulos() -> dict[str, str]:
        base = est.c.trabalho_xlsx if est.c.trabalho_xlsx.exists() else est.c.oficial_xlsx
        return {t.id_tarefa: t.titulo for t in ler_cronograma(base)} if base.exists() else {}

    @app.get("/api/estado")
    def estado():
        ativo = projeto_iniciado(est.c)
        baseline: dict = {"ok": None, "erro": None}
        autores: set[str] = set()
        if ativo:
            try:
                lock = verificar_baseline(est.c)
                baseline = {"ok": True, "erro": None, "arquivo_origem": lock["arquivo_origem"],
                            "criado_em": lock["criado_em"], "tarefas": lock["tarefas"]}
            except (BaselineAlterada, BaselineAusente) as e:
                baseline = {"ok": False, "erro": str(e)}
            base = est.c.trabalho_xlsx if est.c.trabalho_xlsx.exists() else est.c.oficial_xlsx
            if base.exists():
                try:
                    for t in ler_cronograma(base):
                        autores.add(t.responsavel)
                        autores.update(x.strip() for x in (t.apoio or "").split(",") if x.strip())
                except ErroCronograma:
                    pass
        log = est.ler_log()
        ultimas = {f"agente{i}": next((r["negocio"] for r in reversed(log) if r["agente"] == f"agente{i}" and r["ok"]), None)
                   for i in (1, 2, 3)}
        relatorios = sorted((p.name for p in est.c.status_dir.glob("status_*.html")), reverse=True)[:10] \
            if est.c.status_dir.exists() else []
        return {
            "projeto": cfg["nome_projeto"], "ativo": ativo, "baseline": baseline, "modo": "board local",
            "data_referencia": os.environ.get("HOJE") or None, "hoje": hoje_ref(cfg).isoformat(),
            "cronogramas": cronogramas(), "colunas": COLUNAS_BOARD,
            "cards": [k.model_dump(mode="json") for k in est.board.listar_cards()],
            "autores": sorted(autores), "ultimas": ultimas, "log": log[-15:][::-1],
            "ia_disponivel": tem_chave() and est.fabrica is not None, "relatorios": relatorios,
        }

    # --- botão 1 ---
    def _arquivo_cron(nome: str) -> Path:
        p = (est.cron / Path(nome).name)
        if p.suffix.lower() != ".xlsx" or not p.exists():
            raise ValueError(f"cronograma não encontrado na pasta {est.cron.name}: {nome}")
        return p

    @app.post("/api/agente1/plano")
    def plano1(req: ReqPlano1):
        origem = None
        if projeto_iniciado(est.c):
            plano = a1.planejar(est.c, est.board)
            tit = titulos()
        else:
            if not req.arquivo:
                raise ValueError("escolha o cronograma a importar")
            origem = _arquivo_cron(req.arquivo)
            with tempfile.TemporaryDirectory() as tmp:       # prévia exata, sem escrever em data/
                tc = Caminhos(Path(tmp) / "data")
                iniciar_projeto(origem, tc)
                plano = a1.planejar(tc, est.board)
            tit = {t.id_tarefa: t.titulo for t in ler_cronograma(origem)}
        pid = uuid.uuid4().hex
        est.planos[pid] = {"agente": 1, "plano": plano, "origem": origem}
        return {"plano_id": pid, "modo": plano.modo, "resumo": plano.resumo(), "avisos": plano.avisos,
                "arquivo": origem.name if origem else None,
                "acoes": [{**a.model_dump(), "titulo": tit.get(a.id_tarefa, "")} for a in plano.acoes]}

    @app.post("/api/agente1/confirmar")
    def confirmar1(req: ReqConfirmar):
        item = est.planos.pop(req.plano_id, None)
        if not item or item["agente"] != 1:
            raise ValueError("plano não encontrado ou já usado: gere o plano de novo")
        try:
            if item["origem"] and not projeto_iniciado(est.c):
                iniciar_projeto(item["origem"], est.c)
            res = a1.aplicar(est.c, est.board, item["plano"])
        except Exception as e:
            est.log("agente1", f"falhou: {e}", ok=False)
            raise
        est.log("agente1", res.plano.resumo())
        return {"resumo": res.plano.resumo(), "log": res.log}

    # --- botão 2 ---
    @app.post("/api/agente2/plano")
    def plano2(req: ReqIA):
        plano = a2.planejar(est.c, est.board, est.cliente(req.usar_ia))
        tit = titulos()
        pid = uuid.uuid4().hex
        est.planos[pid] = {"agente": 2, "plano": plano}
        return {"plano_id": pid, "resumo": plano.resumo(), "avisos": plano.avisos,
                "chamadas_llm": plano.chamadas_llm, "orfaos": [o.model_dump() for o in plano.orfaos],
                "mudancas": [{"id_tarefa": m.id_tarefa, "titulo": tit.get(m.id_tarefa, ""), "campos": m.campos,
                              "origem": m.origem, "justificativa": m.justificativa}
                             for m in plano.mudancas if m.campos],
                "so_sincronia": sum(1 for m in plano.mudancas if not m.campos)}

    @app.post("/api/agente2/confirmar")
    def confirmar2(req: ReqConfirmar):
        item = est.planos.pop(req.plano_id, None)
        if not item or item["agente"] != 2:
            raise ValueError("plano não encontrado ou já usado: gere o plano de novo")
        try:
            a2.aplicar(est.c, est.board, item["plano"])
        except Exception as e:
            est.log("agente2", f"falhou: {e}", ok=False)
            raise
        est.log("agente2", item["plano"].resumo())
        return {"resumo": item["plano"].resumo()}

    # --- botão 3 ---
    @app.post("/api/agente3/gerar")
    def gerar3(req: ReqIA):
        if not est.c.trabalho_xlsx.exists():
            raise a2.SemCronogramaDeTrabalho("Cronograma de trabalho inexistente: rode o botão 1 primeiro.")
        try:
            r = a3.gerar(est.c, est.board, est.cliente(req.usar_ia))
        except Exception as e:
            est.log("agente3", f"falhou: {e}", ok=False)
            raise
        m = r.metricas
        est.log("agente3", f"status {m.semaforo} · {m.pct_geral:.0f}% concluído · {r.caminho.name}")
        return {"url": f"/status/{r.caminho.name}", "semaforo": m.semaforo, "pct_geral": m.pct_geral,
                "pct_planejado": m.pct_planejado, "motivos": m.motivos_semaforo, "origem_sintese": r.origem_sintese,
                "resumo": r.sintese.resumo_executivo}

    # --- kanban ---
    @app.post("/api/board/mover")
    def mover(req: ReqMover):
        antes = next((x for x in est.board.listar_cards() if x.numero == req.numero), None)
        k = est.board.mover_card(req.numero, req.coluna, req.antes_de)
        mudou = antes is None or antes.coluna != k.coluna
        est.log("kanban", f"#{k.numero} movido para {k.coluna}" if mudou else f"#{k.numero} reordenado em {k.coluna}")
        return k.model_dump(mode="json")

    @app.post("/api/board/comentar")
    def comentar(req: ReqComentar):
        if not req.texto.strip():
            raise ValueError("comentário vazio")
        k = est.board.comentar(req.numero, req.autor.strip() or "anônimo", req.texto.strip(), agora())
        est.log("kanban", f"comentário em #{k.numero}")
        return k.model_dump(mode="json")

    @app.post("/api/board/orfao")
    def orfao(req: ReqOrfao):
        if not req.titulo.strip():
            raise ValueError("título vazio")
        k = est.board.criar_card(req.titulo.strip(), "", req.responsavel or None, None, None)
        est.log("kanban", f"card não planejado #{k.numero}")
        return k.model_dump(mode="json")

    # --- cenário de demonstração (F6) ---
    @app.post("/api/demo/{passo}")
    def demonstracao(passo: str):
        if passo not in ("passo2", "passo4"):
            raise ValueError("passo desconhecido")
        if not est.c.trabalho_xlsx.exists():
            raise a2.SemCronogramaDeTrabalho("Importe o cronograma de teste primeiro (botão 1).")
        verificar_baseline(est.c)
        os.environ["HOJE"] = demo.DATA_DEMO
        feito = demo.passo2_time(est.board) if passo == "passo2" else demo.passo4_gp(est.c)
        est.log("demo", f"{'passo 2 (time)' if passo == 'passo2' else 'passo 4 (GP)'}: " + "; ".join(feito))
        return {"feito": feito, "data_referencia": demo.DATA_DEMO}

    # --- configuração e ciclo de vida do projeto ---
    @app.post("/api/data-referencia")
    def data_referencia(req: ReqData):
        if req.data:
            date.fromisoformat(req.data)            # valida
            os.environ["HOJE"] = req.data
        else:
            os.environ.pop("HOJE", None)
        est.log("config", f"data de referência: {req.data or 'data real'}")
        return {"data_referencia": os.environ.get("HOJE")}

    @app.post("/api/projeto/reiniciar")
    def reiniciar(req: ReqReiniciar):
        if not req.confirmar:
            raise ValueError("confirmação obrigatória")
        if not est.c.raiz.exists():
            return {"arquivado_em": None}
        destino = est.c.raiz.parent / "arquivo_data" / f"data_{agora_real():%Y-%m-%d_%H%M%S}"
        destino.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(est.c.raiz), str(destino))
        est.planos.clear()
        return {"arquivado_em": str(destino)}

    return app


app = criar_app()
