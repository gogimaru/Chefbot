"""Akses LLM Groq dengan LangChain (LCEL).

Setiap pemanggilan terstruktur dibangun sebagai rantai Runnable:

    prompt | llm.with_structured_output(Schema)            # cara utama (tool calling)
        .with_retry(...)                                     # gangguan sementara (429/5xx/timeout)
        .with_fallbacks([prompt+format | llm(json) | PydanticOutputParser])   # bila tool calling gagal
    -> .with_fallbacks([rantai yang sama untuk model cadangan])

Bila semua gagal (atau GROQ_API_KEY kosong) -> LLMUnavailableError, dan tool pemanggil memakai
fallback berikutnya (web search / data lokal / aturan lokal).
"""
from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any, TypeVar

from langchain_core.output_parsers import PydanticOutputParser, StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import Runnable
from pydantic import BaseModel

from utils.config import get_settings
from utils.retry import is_retryable

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

REASONING_MODEL_HINTS = ("gpt-oss", "qwen3", "qwen-qwq", "deepseek-r1")


class LLMUnavailableError(RuntimeError):
    """LLM tidak bisa dipakai (API key kosong, rate limit habis, atau output tidak valid)."""


def _supports_reasoning_effort(model: str) -> bool:
    return any(hint in model.lower() for hint in REASONING_MODEL_HINTS)


def llm_available() -> bool:
    return get_settings().groq_ready


def model_chain() -> list[str]:
    """Model utama lalu model cadangan (kuota free tier Groq dihitung per model)."""
    settings = get_settings()
    models = [settings.groq_model]
    if settings.groq_fallback_model and settings.groq_fallback_model not in models:
        models.append(settings.groq_fallback_model)
    return models


@lru_cache(maxsize=16)
def get_llm(temperature: float | None = None, model: str | None = None):
    """ChatGroq (di-cache per model + temperature)."""
    from langchain_groq import ChatGroq

    settings = get_settings()
    if not settings.groq_ready:
        raise LLMUnavailableError("GROQ_API_KEY belum diisi di file .env")
    model_name = model or settings.groq_model
    kwargs: dict[str, Any] = {
        "model": model_name,
        "api_key": settings.groq_api_key,
        "temperature": settings.llm_temperature if temperature is None else temperature,
        "max_tokens": settings.llm_max_tokens,
        "max_retries": 0,  # retry diatur oleh .with_retry() / middleware
        "timeout": 90,
    }
    if settings.llm_reasoning_effort and _supports_reasoning_effort(model_name):
        kwargs["reasoning_effort"] = settings.llm_reasoning_effort
    return ChatGroq(**kwargs)


def _retry(runnable: Runnable, attempts: int = 3) -> Runnable:
    return runnable.with_retry(
        retry_if_exception_type=lambda exc: is_retryable(exc),
        wait_exponential_jitter=True,
        stop_after_attempt=attempts,
    )


def _chain_for_model(schema: type[T], prompt: ChatPromptTemplate, model: str, temperature: float | None) -> Runnable:
    """Rantai untuk SATU model: tool calling, lalu JSON mode + PydanticOutputParser sebagai cadangan."""
    llm = get_llm(temperature, model)
    tool_calling = _retry(prompt | llm.with_structured_output(schema, method="function_calling"))

    parser = PydanticOutputParser(pydantic_object=schema)
    json_prompt = ChatPromptTemplate.from_messages(
        [*prompt.messages, ("system", "Balas HANYA dengan JSON valid, tanpa teks lain.\n{format_instructions}")]
    ).partial(format_instructions=parser.get_format_instructions())
    # OutputParserException ikut di-retry: model diminta menjawab ulang bila JSON-nya rusak
    json_mode = json_prompt | llm.bind(response_format={"type": "json_object"}) | parser
    json_mode = json_mode.with_retry(stop_after_attempt=2, wait_exponential_jitter=True)
    return tool_calling.with_fallbacks([json_mode])


def structured_chain(schema: type[T], prompt: ChatPromptTemplate, temperature: float | None = None) -> Runnable:
    """prompt -> Schema, dengan model utama lalu model cadangan (.with_fallbacks)."""
    chains = [_chain_for_model(schema, prompt, model, temperature) for model in model_chain()]
    return chains[0].with_fallbacks(chains[1:]) if len(chains) > 1 else chains[0]


def invoke_structured(schema: type[T], prompt: ChatPromptTemplate, variables: dict[str, Any],
                      temperature: float | None = None) -> T:
    """Jalankan rantai terstruktur. Semua kegagalan diseragamkan menjadi LLMUnavailableError."""
    try:
        result = structured_chain(schema, prompt, temperature).invoke(variables)
    except LLMUnavailableError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LLMUnavailableError(f"Semua model LLM gagal: {str(exc)[:300]}") from exc
    if isinstance(result, dict):
        result = schema.model_validate(result)
    if not isinstance(result, schema):
        raise LLMUnavailableError("Output LLM kosong")
    return result


def ping_model(model: str) -> str:
    """Uji satu model (halaman Pengaturan)."""
    prompt = ChatPromptTemplate.from_messages([("system", "Jawab sangat singkat."), ("human", "Balas dengan kata: OK")])
    return (prompt | get_llm(0, model) | StrOutputParser()).invoke({}).strip()
