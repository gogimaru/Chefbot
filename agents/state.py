"""State & runtime context LangGraph untuk alur generate resep dan ganti satu bahan."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypedDict


@dataclass
class PipelineContext:
    """Runtime context (StateGraph(context_schema=...)): objek per pengguna yang tidak masuk state."""

    toolkit: dict[str, Any] = field(default_factory=dict)  # 5 tool LangChain (@tool)
    client: Any = None                                      # client Supabase milik pengguna
    user_id: str = ""


class KitchenState(TypedDict, total=False):
    # identitas & input
    user_id: str
    inputs: dict                 # 8 input pengguna + catatan tambahan
    profile: dict                # alergi, pantangan, keterbatasan
    constraints: dict            # hasil parse_input (batasan yang sudah dinormalisasi)

    # pantry
    pantry_items: list[dict]     # semua item pantry pengguna
    pantry_usable: list[dict]    # item yang boleh dipakai (stok cukup / bumbu ada & hampir habis)
    pantry_check: list[dict]     # status tiap bahan resep vs pantry (sejajar recipe["bahan"])

    # hasil
    recipe: dict
    recipe_meta: dict            # sumber resep, referensi TheMealDB, peringatan generator
    nutrition: dict
    cost: dict
    safety_report: dict         # hasil node food_safety (nama key beda dari nama node)
    shopping_items: list[dict]   # hasil node shopping_list

    # kontrol loop
    retry_count: int
    retry_feedback: list[str]
    needs_retry: bool
    avoid_names: list[str]
    warnings: list[str]

    # subgraph ganti satu bahan
    sub_target_index: int
    sub_reason: str              # "lebih murah" | "food safety" | "nutrisi"
    sub_candidates: list[dict]
    sub_evaluations: list[dict]
    sub_result: dict
