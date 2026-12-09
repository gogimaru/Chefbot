"""Toolkit agent: lima tool LangChain (dibuat dengan dekorator `@tool`), satu file per tool.

Tool dipakai node-node LangGraph lewat runtime context (`PipelineContext.toolkit`).

Setiap tool memakai minimal satu API eksternal gratis dan punya fallback ke LLM/data lokal:
- recipe_generator : TheMealDB  -> fallback LLM (dan sebaliknya)
- nutritionist     : USDA FoodData Central -> fallback LLM -> data lokal
- budget_planner   : CSV lokal -> price_cache -> Firecrawl -> estimasi LLM -> estimasi kasar lokal
- pantry           : Supabase (CRUD) + Open Food Facts -> fallback kamus lokal/LLM
- food_safety      : aturan lokal + openFDA (recall) -> LLM untuk catatan, fallback aturan lokal
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class ToolContext:
    client: Any | None = None
    user_id: str | None = None
    allow_firecrawl: bool = True


def build_toolkit(ctx: ToolContext) -> dict[str, Any]:
    """Bangun semua tool LangChain yang terikat ke konteks pengguna (client Supabase + user_id)."""
    from tools import budget_planner, food_safety, nutritionist, pantry, recipe_generator

    tools = [
        recipe_generator.build_tool(ctx),
        nutritionist.build_tool(ctx),
        budget_planner.build_tool(ctx),
        pantry.build_tool(ctx),
        food_safety.build_tool(ctx),
    ]
    return {tool.name: tool for tool in tools}
