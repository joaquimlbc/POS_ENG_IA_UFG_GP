"""Configuração do sistema (config.yaml) e relógio simulável."""
from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path

import yaml

RAIZ = Path(__file__).resolve().parent.parent
CONFIG_PADRAO = {
    "pasta_cronogramas": "CRON_Projeto_Mod_09_Trabalho",
    "pasta_dados": "data",
    "data_referencia": None,  # AAAA-MM-DD; vazio = data real
    "nome_projeto": "Projeto Módulo 9 · Pós UFG",
    "modelo_llm": "claude-sonnet-5-5",
    "semaforo": {
        "vermelho_desvio_marco_dias": 5,
        "vermelho_atrasadas_pct": 20,
        "amarelo_atrasadas_pct": 10,
    },
    "risco": {"progresso_abaixo_esperado_pontos": 25},
}


def carregar_config(caminho: Path | None = None) -> dict:
    caminho = caminho or RAIZ / "config.yaml"
    cfg = dict(CONFIG_PADRAO)
    if caminho.exists():
        cfg.update(yaml.safe_load(caminho.read_text(encoding="utf-8")) or {})
    return cfg


def hoje(cfg: dict | None = None) -> date:
    """Data de referência: --hoje / variável HOJE / config.yaml; senão, a data real."""
    valor = os.environ.get("HOJE") or (cfg or carregar_config()).get("data_referencia")
    if valor:
        return date.fromisoformat(str(valor))
    return date.today()


def agora_real() -> datetime:
    """Hora real: só para nomes de snapshot e logs (nunca sobrescrever arquivos)."""
    return datetime.now().replace(microsecond=0)


def agora(cfg: dict | None = None) -> datetime:
    """Carimbo de negócio (comentários, Sync_*): data de referência + hora real do dia.

    Sem data de referência, é a hora real. Com ela, os carimbos seguem a data simulada.
    """
    real = agora_real()
    ref = os.environ.get("HOJE") or (cfg or carregar_config()).get("data_referencia")
    if ref:
        return datetime.combine(date.fromisoformat(str(ref)), real.time())
    return real
