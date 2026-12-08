"""StateGraph utama: generate resep (+ graph kecil untuk "masak ulang" dari riwayat).

Alur:
  START → load_profile → parse_input → cek_pantry → generate_resep → nutrisi
        → [mode belanja]  budget → evaluasi
        → [mode pantry]   (lewati budget) → evaluasi
  evaluasi → [biaya > budget ATAU kalori di luar ±10%, retry < 2] → generate_resep (loop)
           → [mode pantry] nilai_pantry → food_safety
           → [lainnya]     food_safety
  food_safety → shopping_list → END

Fitur LangGraph yang dipakai:
- context_schema=PipelineContext   : toolkit & client Supabase per pengguna (bukan di state)
- conditional edges                : lewati budget (mode pantry) & loop retry
- RetryPolicy pada node LLM         : ulangi node bila kena gangguan sementara (429/5xx/timeout)
- stream_mode "updates"+"custom"+"values": progres per node ke UI dan state akhir
- compile(checkpointer=False)       : saat dipanggil dari chatbot (tool buat_resep), graph ini tidak ikut
                                     menyimpan checkpoint ke riwayat chat
"""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from agents import nodes
from agents.state import KitchenState, PipelineContext
from tools import ToolContext, build_toolkit
from utils.retry import is_retryable

NODE_LABELS = {
    "load_profile": "Memuat profil pengguna",
    "parse_input": "Memproses input",
    "cek_pantry": "Mengecek pantry",
    "cek_pantry_refresh": "Mengecek ulang pantry",
    "generate_resep": "Membuat resep",
    "nutrisi": "Menghitung nutrisi",
    "budget": "Menghitung biaya & budget",
    "nilai_pantry": "Menghitung nilai bahan pantry",
    "evaluasi": "Mengevaluasi biaya & kalori",
    "food_safety": "Mengecek food safety",
    "shopping_list": "Menyusun daftar belanja",
    "sub_kandidat": "Mencari kandidat pengganti",
    "sub_evaluasi": "Menilai kandidat pengganti",
    "sub_terapkan": "Menerapkan bahan pengganti",
    "sub_cek": "Mengecek ulang biaya & kalori",
}

# Ulangi node yang memanggil LLM/API bila errornya sementara (rate limit, 5xx, timeout)
LLM_NODE_RETRY = RetryPolicy(max_attempts=2, initial_interval=2.0, retry_on=is_retryable)


@lru_cache(maxsize=1)
def build_recipe_graph():
    graph = StateGraph(KitchenState, context_schema=PipelineContext)
    graph.add_node("load_profile", nodes.load_profile)
    graph.add_node("parse_input", nodes.parse_input)
    graph.add_node("cek_pantry", nodes.cek_pantry)
    graph.add_node("generate_resep", nodes.generate_resep, retry_policy=LLM_NODE_RETRY)
    graph.add_node("nutrisi", nodes.nutrisi, retry_policy=LLM_NODE_RETRY)
    graph.add_node("budget", nodes.budget, retry_policy=LLM_NODE_RETRY)
    graph.add_node("evaluasi", nodes.evaluasi)
    graph.add_node("nilai_pantry", nodes.nilai_pantry, retry_policy=LLM_NODE_RETRY)
    graph.add_node("food_safety", nodes.food_safety, retry_policy=LLM_NODE_RETRY)
    graph.add_node("shopping_list", nodes.shopping_list)

    graph.add_edge(START, "load_profile")
    graph.add_edge("load_profile", "parse_input")
    graph.add_edge("parse_input", "cek_pantry")
    graph.add_edge("cek_pantry", "generate_resep")
    graph.add_edge("generate_resep", "nutrisi")
    graph.add_conditional_edges(
        "nutrisi", nodes.route_after_nutrisi, {"budget": "budget", "lewati_budget": "evaluasi"}
    )
    graph.add_edge("budget", "evaluasi")
    graph.add_conditional_edges(
        "evaluasi",
        nodes.route_after_evaluasi,
        {"retry": "generate_resep", "nilai_pantry": "nilai_pantry", "lanjut": "food_safety"},
    )
    graph.add_edge("nilai_pantry", "food_safety")
    graph.add_edge("food_safety", "shopping_list")
    graph.add_edge("shopping_list", END)
    return graph.compile(name="generate_resep", checkpointer=False)


@lru_cache(maxsize=1)
def build_refresh_graph():
    """"Masak ulang": cocokkan resep tersimpan dengan pantry terbaru, hitung ulang biaya & belanja (tanpa LLM resep)."""
    graph = StateGraph(KitchenState, context_schema=PipelineContext)
    graph.add_node("cek_pantry_refresh", nodes.cek_pantry_refresh)
    graph.add_node("budget", nodes.budget, retry_policy=LLM_NODE_RETRY)
    graph.add_node("nilai_pantry", nodes.nilai_pantry, retry_policy=LLM_NODE_RETRY)
    graph.add_node("shopping_list", nodes.shopping_list)
    graph.add_edge(START, "cek_pantry_refresh")
    graph.add_conditional_edges(
        "cek_pantry_refresh",
        lambda state: "nilai_pantry" if state.get("constraints", {}).get("pantry_only") else "budget",
        {"budget": "budget", "nilai_pantry": "nilai_pantry"},
    )
    graph.add_edge("budget", "shopping_list")
    graph.add_edge("nilai_pantry", "shopping_list")
    graph.add_edge("shopping_list", END)
    return graph.compile(name="masak_ulang", checkpointer=False)


def make_context(ctx: ToolContext) -> PipelineContext:
    return PipelineContext(toolkit=build_toolkit(ctx), client=ctx.client, user_id=ctx.user_id or "")


def stream_graph(graph: Any, initial: dict, context: PipelineContext,
                 on_update: Callable[[str, str], None] | None = None) -> dict:
    """Jalankan graph; laporkan progres (custom stream) per node; kembalikan state akhir."""
    final: dict = dict(initial)
    for mode, chunk in graph.stream(initial, context=context, stream_mode=["custom", "values"],
                                    config={"recursion_limit": 60}):
        if mode == "custom" and on_update and isinstance(chunk, dict):
            on_update(chunk.get("node", ""), chunk.get("pesan", ""))
        elif mode == "values":
            final = chunk
    return final


def run_generation(inputs: dict, ctx: ToolContext, avoid_names: list[str] | None = None,
                   on_update: Callable[[str, str], None] | None = None) -> dict:
    initial: KitchenState = {
        "user_id": ctx.user_id or "",
        "inputs": inputs,
        "retry_count": 0,
        "retry_feedback": [],
        "needs_retry": False,
        "avoid_names": list(avoid_names or []),
        "warnings": [],
    }
    return stream_graph(build_recipe_graph(), initial, make_context(ctx), on_update)


def refresh_for_current_pantry(saved: dict, ctx: ToolContext,
                               on_update: Callable[[str, str], None] | None = None) -> dict:
    """Dipakai "Masak ulang" dari riwayat."""
    state = {**saved, "warnings": list(saved.get("warnings", []))}
    return stream_graph(build_refresh_graph(), state, make_context(ctx), on_update)
