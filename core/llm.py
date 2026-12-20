"""Camada de LLM: cliente trocável, prompts em arquivo e saída sempre em JSON validado."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from core.config import RAIZ, carregar_config

T = TypeVar("T", bound=BaseModel)


class ErroLLM(Exception):
    """O modelo não devolveu um JSON válido dentro do número de tentativas."""


class ClienteLLM(Protocol):
    def completar(self, system: str, user: str, max_tokens: int = 1024) -> str: ...


class ClienteAnthropic:
    def __init__(self, modelo: str | None = None):
        from dotenv import load_dotenv
        import anthropic

        load_dotenv(RAIZ / ".env")
        self.modelo = modelo or carregar_config()["modelo_llm"]
        self._client = anthropic.Anthropic()

    def completar(self, system: str, user: str, max_tokens: int = 1024) -> str:
        r = self._client.messages.create(
            model=self.modelo, max_tokens=max_tokens, system=system,
            messages=[{"role": "user", "content": user}],
        )
        return "".join(b.text for b in r.content if getattr(b, "type", "") == "text")


def carregar_prompt(nome: str) -> str:
    return (RAIZ / "prompts" / f"{nome}.md").read_text(encoding="utf-8").strip()


def delimitar_dado(texto: str) -> str:
    """Neutraliza qualquer tentativa de fechar/abrir as tags de dado dentro do texto do usuário."""
    return re.sub(r"<(/?)\s*(dado|comentario|comentarios)", r"‹\1\2", texto, flags=re.I)


def extrair_json(texto: str) -> dict:
    ini, fim = texto.find("{"), texto.rfind("}")
    if ini < 0 or fim <= ini:
        raise ValueError("a resposta não contém um objeto JSON")
    return json.loads(texto[ini:fim + 1])


def pedir_json(cliente: ClienteLLM, system: str, user: str, esquema: type[T],
               tentativas: int = 2, max_tokens: int = 1024) -> T:
    """Chama o modelo e valida a saída no esquema Pydantic. O modelo nunca executa ação alguma."""
    pedido, erro = user, ""
    for _ in range(tentativas):
        bruto = cliente.completar(system, pedido, max_tokens)
        try:
            return esquema.model_validate(extrair_json(bruto))
        except (ValueError, ValidationError) as e:
            erro = str(e)[:300]
            pedido = user + f"\n\nSua resposta anterior era inválida ({erro}). Responda SOMENTE com o JSON do esquema."
    raise ErroLLM(f"saída inválida após {tentativas} tentativas: {erro}")
