"""Subgraph terpisah: ganti SATU bahan dengan alasan "lebih murah", "food safety", atau "nutrisi".

Alur:
  START → sub_kandidat → sub_evaluasi → sub_terapkan
        → [gagal]  END
        → [ok]     nutrisi → (pantry-only: nilai_pantry | belanja: budget) → sub_cek → food_safety → shopping_list → END

Bagian resep lain (bahan lain, langkah lain) tidak diubah; hanya bahan target dan
penyebutannya di langkah memasak yang diganti.
"""
import copy
import logging
import re
from functools import lru_cache
from typing import Callable

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from agents import nodes
from agents.graph import LLM_NODE_RETRY, make_context, stream_graph
from agents.schemas import SubstituteCandidates
from agents.state import KitchenState, PipelineContext
from services.llm import invoke_structured
from tools import ToolContext
from tools.budget_planner import BudgetPlanner
from tools.food_safety import ALLERGEN_LABELS, FoodSafetyChecker, detect_allergens, detect_pantangan, parse_pantangan
from tools.nutritionist import Nutritionist
from tools.pantry import USABLE_STATUSES, PantryTool
from tools.recipe_generator import diet_violations
from utils.config import KATEGORI_BUMBU, KATEGORI_LABEL
from utils.ingredient_map import get_ingredient_map, normalize_name
from utils.prompts import SUBSTITUTE_PROMPT
from utils.units import convert, format_number, format_qty, format_rupiah

logger = logging.getLogger(__name__)

REASONS = ("lebih murah", "food safety", "nutrisi")

LOCAL_SUBSTITUTES: dict[str, list[str]] = {
    "protein": ["tahu", "tempe", "telur ayam", "dada ayam", "ikan lele", "ikan nila", "kacang merah"],
    "sayur_buah": ["kangkung", "bayam", "sawi hijau", "kol", "buncis", "wortel", "labu siam", "tauge"],
    "karbohidrat": ["kentang", "ubi jalar", "nasi putih", "mie telur", "bihun", "jagung manis"],
    "bumbu_rempah": ["bawang merah", "bawang putih", "jahe", "kunyit", "ketumbar", "merica"],
    "pelengkap_saus": ["minyak goreng", "kecap manis", "saus tomat", "santan", "margarin"],
}


def _same_amount(target: dict, nama: str) -> tuple[float, str]:
    """Jumlah setara (berat sama) untuk bahan pengganti."""
    imap = get_ingredient_map()
    grams = convert(float(target["jumlah"]), target["satuan"], "g", target["nama"], imap)
    if grams:
        return round(grams, 1), "g"
    return float(target["jumlah"]), target["satuan"]


# ======================================================================= node: kandidat
def sub_kandidat(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    recipe = state["recipe"]
    idx = int(state["sub_target_index"])
    reason = state.get("sub_reason", "lebih murah")
    target = recipe["bahan"][idx]
    constraints = state.get("constraints", {})
    profile = state.get("profile", {})
    pantry_items = state.get("pantry_items", [])
    pantry_tool = PantryTool()
    usable = state.get("pantry_usable") or pantry_tool.usable_for_pantry_only(pantry_items)
    imap = get_ingredient_map()
    pantry_only = bool(constraints.get("pantry_only"))

    pantry_text = "\n".join(
        f"- {p['nama']} [{KATEGORI_LABEL.get(p['kategori'], p['kategori'])}] "
        + (f"status {p.get('status_bumbu')}" if p["kategori"] in KATEGORI_BUMBU else f"stok {format_qty(p.get('jumlah'), p.get('satuan'))}")
        for p in usable
    ) or "(kosong)"
    nutrition = state.get("nutrition") or {}
    per = (nutrition.get("per_porsi") or {})
    variables = {
        "resep": f"{recipe['nama_resep']} ({recipe['porsi']} porsi)",
        "semua_bahan": ", ".join(f"{b['nama']} {format_qty(b['jumlah'], b['satuan'])}" for b in recipe["bahan"]),
        "langkah": " | ".join(recipe["langkah"])[:900],
        "target": f"{target['nama']} {format_qty(target['jumlah'], target['satuan'])} (kategori {target['kategori']})",
        "alasan": reason,
        "diet": ", ".join(constraints.get("diet") or []) or "tidak ada",
        "alergi": ", ".join(ALLERGEN_LABELS.get(a, a) for a in profile.get("alergi") or []) or "tidak ada",
        "pantangan": profile.get("pantangan") or "tidak ada",
        "nutrisi": f"{format_number(per.get('kalori_kkal'))} kkal; target: "
                   + (f"{format_number(constraints.get('target_kalori'))} kkal" if constraints.get("target_kalori") else "tidak ada"),
        "aturan_pantry": ("MODE HANYA DARI PANTRY: kandidat WAJIB dipilih dari daftar pantry berikut." if pantry_only
                          else "Utamakan bahan yang ada di pantry bila cocok."),
        "pantry": pantry_text,
    }

    candidates: list[dict] = []
    source = "LLM"
    try:
        result = invoke_structured(SubstituteCandidates, SUBSTITUTE_PROMPT, variables, temperature=0.5)
        candidates = [c.model_dump() for c in result.kandidat]
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM substitusi gagal, memakai daftar lokal: %s", exc)
    if not candidates:
        source = "daftar lokal"
        pool = (
            [p["nama"] for p in usable if (p["kategori"] in KATEGORI_BUMBU) == (target["kategori"] in KATEGORI_BUMBU)]
            if pantry_only else LOCAL_SUBSTITUTES.get(target["kategori"], [])
        )
        for nama in pool:
            jumlah, satuan = _same_amount(target, nama)
            info = imap.lookup(nama)
            candidates.append({
                "nama": nama, "nama_en": info.nama_en if info else "", "jumlah": jumlah, "satuan": satuan,
                "ukuran_rumah_tangga": None, "kategori": info.kategori if info else target["kategori"],
                "alasan": f"Alternatif {KATEGORI_LABEL.get(target['kategori'], '')} umum", "penyesuaian_langkah": None,
            })

    # --- filter deterministik
    others = [b["nama"] for i, b in enumerate(recipe["bahan"]) if i != idx]
    alergi = profile.get("alergi") or []
    pantangan = parse_pantangan(profile.get("pantangan"))
    filtered: list[dict] = []
    for cand in candidates:
        if imap.same_ingredient(cand["nama"], target["nama"]) or any(imap.same_ingredient(cand["nama"], o) for o in others):
            continue
        if detect_allergens([cand], alergi, imap) or detect_pantangan([cand], pantangan, imap):
            continue
        if diet_violations([cand], constraints.get("diet") or []):
            continue
        if pantry_only:
            check = pantry_tool.match_recipe([cand], pantry_items)[0]
            if check["status"] == "kurang" and (check.get("stok") or 0) > 0:
                cand["jumlah"] = round(float(check["stok"]), 1)
            elif check["status"] not in USABLE_STATUSES:
                continue
        if not any(normalize_name(f["nama"]) == normalize_name(cand["nama"]) for f in filtered):
            filtered.append(cand)
    message = f"Kandidat pengganti '{target['nama']}' ({reason}): {len(filtered)} lolos filter (sumber {source})"
    _emit(runtime, "sub_kandidat", message)
    return {"sub_candidates": filtered[:4], "warnings": []}


def _emit(runtime: Runtime[PipelineContext], node: str, message: str) -> None:
    runtime.stream_writer({"node": node, "pesan": message})


# ======================================================================= node: evaluasi kandidat
def sub_evaluasi(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    recipe = state["recipe"]
    target = recipe["bahan"][int(state["sub_target_index"])]
    reason = state.get("sub_reason", "lebih murah")
    constraints = state.get("constraints", {})
    pantry_items = state.get("pantry_items", [])
    pantry_only = bool(constraints.get("pantry_only"))

    planner = BudgetPlanner(runtime.context.client, allow_firecrawl=False, user_id=runtime.context.user_id)  # hemat kuota Firecrawl
    nutritionist = Nutritionist(use_llm=False)
    checker = FoodSafetyChecker(use_llm=False)
    pantry_tool = PantryTool()

    def metrics(item: dict) -> dict:
        cost, source = planner.item_cost(item)
        values = nutritionist.nutrients_for(item).model_dump()
        risk = len(checker.local_risks([item]))
        check = pantry_tool.match_recipe([item], pantry_items)[0]
        if pantry_only or check["status"] in USABLE_STATUSES:
            spend = 0.0
        elif check["status"] == "kurang":
            spend = cost * float(check.get("kurang") or 0) / float(item["jumlah"])
        else:
            spend = cost
        return {"biaya_rp": round(cost), "sumber_harga": source, "belanja_rp": round(spend), "nutrisi": values,
                "risiko": risk, "di_pantry": check["status"] in USABLE_STATUSES, "status_pantry": check.get("label")}

    planner.prefetch([target, *state.get("sub_candidates", [])])
    original = metrics(target)
    nutrition = state.get("nutrition") or {}
    per_kcal = (nutrition.get("per_porsi") or {}).get("kalori_kkal", 0)
    rentang = constraints.get("rentang_kalori")

    def nutrition_score(values: dict) -> float:
        score = values["protein_g"] * 2 + values["serat_g"] * 3 - values["lemak_g"] * 1.5 - values["kalori_kkal"] / 50
        if rentang and per_kcal > rentang[1]:
            score -= values["kalori_kkal"] / 10
        elif rentang and per_kcal < rentang[0]:
            score += values["kalori_kkal"] / 20
        return score

    evaluations = []
    for cand in state.get("sub_candidates", []):
        try:
            evaluations.append({**cand, **metrics(cand)})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Evaluasi kandidat %s gagal: %s", cand.get("nama"), exc)

    if reason == "lebih murah":
        key = (lambda e: (e["biaya_rp"], 0)) if pantry_only else (lambda e: (e["belanja_rp"], e["biaya_rp"]))
    elif reason == "food safety":
        key = lambda e: (e["risiko"], 0 if e["di_pantry"] else 1, e["biaya_rp"])  # noqa: E731
    else:
        key = lambda e: -nutrition_score(e["nutrisi"])  # noqa: E731
    evaluations.sort(key=key)
    message = f"{len(evaluations)} kandidat dinilai berdasarkan alasan '{reason}'"
    _emit(runtime, "sub_evaluasi", message)
    return {"sub_evaluations": evaluations, "sub_result": {"original": original}}


# ======================================================================= node: terapkan
def _replace_in_steps(steps: list[str], old: str, new: str) -> tuple[list[str], int]:
    pattern = re.compile(rf"(?<![A-Za-z]){re.escape(old)}(?![A-Za-z])", re.IGNORECASE)
    count = 0
    result = []
    for step in steps:
        replaced, n = pattern.subn(new, step)
        count += n
        result.append(replaced)
    return result, count


def sub_terapkan(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    evaluations = state.get("sub_evaluations", [])
    recipe = copy.deepcopy(state["recipe"])
    idx = int(state["sub_target_index"])
    target = recipe["bahan"][idx]
    reason = state.get("sub_reason", "lebih murah")
    original = (state.get("sub_result") or {}).get("original", {})
    if not evaluations:
        result = {"berhasil": False, "pesan": f"Tidak ada bahan pengganti yang cocok untuk '{target['nama']}' "
                  f"(alasan: {reason}) sesuai profil, diet, dan mode bahan Anda."}
        _emit(runtime, "sub_terapkan", "Tidak ada kandidat yang memenuhi syarat")
        return {"sub_result": result}

    chosen = evaluations[0]
    new_item = {
        "nama": chosen["nama"], "nama_en": chosen.get("nama_en", ""), "jumlah": chosen["jumlah"], "satuan": chosen["satuan"],
        "ukuran_rumah_tangga": chosen.get("ukuran_rumah_tangga"), "kategori": chosen["kategori"], "catatan": target.get("catatan"),
    }
    recipe["bahan"][idx] = new_item

    imap = get_ingredient_map()
    steps, count = _replace_in_steps(recipe["langkah"], target["nama"], chosen["nama"])
    canonical_old = imap.canonical(target["nama"])
    if count == 0 and canonical_old and canonical_old != normalize_name(target["nama"]) and len(canonical_old) > 3:
        steps, count = _replace_in_steps(recipe["langkah"], canonical_old, chosen["nama"])
    recipe["langkah"] = steps
    tips = list(recipe.get("tips", []))
    if count == 0:
        tips.append(f"Gunakan {chosen['nama']} sebagai pengganti {target['nama']} pada langkah yang relevan.")
    if chosen.get("penyesuaian_langkah"):
        pattern = re.compile(re.escape(chosen["nama"]), re.IGNORECASE)
        for i, step in enumerate(recipe["langkah"]):
            if pattern.search(step):
                recipe["langkah"][i] = f"{step} (Penyesuaian: {chosen['penyesuaian_langkah']})"
                break
        else:
            tips.append(f"Penyesuaian untuk {chosen['nama']}: {chosen['penyesuaian_langkah']}")
    recipe["tips"] = tips

    pantry = nodes._tool(runtime, "pantry")
    check = pantry.invoke({"action": "match_recipe", "payload": {"bahan": recipe["bahan"], "pantry_items": state.get("pantry_items", [])}})

    if reason == "lebih murah":
        detail = f"Biaya bahan {format_rupiah(original.get('biaya_rp'))} → {format_rupiah(chosen['biaya_rp'])}"
    elif reason == "nutrisi":
        old_n, new_n = original.get("nutrisi", {}), chosen["nutrisi"]
        detail = (f"Kalori {format_number(old_n.get('kalori_kkal'))} → {format_number(new_n['kalori_kkal'])} kkal, "
                  f"protein {format_number(old_n.get('protein_g'), 1)} → {format_number(new_n['protein_g'], 1)} g, "
                  f"serat {format_number(old_n.get('serat_g'), 1)} → {format_number(new_n['serat_g'], 1)} g")
    else:
        detail = (f"Bebas alergen & pantangan profil; catatan risiko {original.get('risiko', 0)} → {chosen['risiko']}")
    result = {
        "berhasil": True,
        "lama": target,
        "baru": new_item,
        "alasan": reason,
        "penjelasan": chosen.get("alasan", ""),
        "perbandingan": detail,
        "kandidat_lain": [e["nama"] for e in evaluations[1:]],
        "original": original,
    }
    message = f"'{target['nama']}' diganti '{chosen['nama']}'"
    _emit(runtime, "sub_terapkan", message)
    return {"recipe": recipe, "pantry_check": check, "sub_result": result}


def sub_cek(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    problems = nodes.evaluate_problems(state)
    warnings = [f"Setelah substitusi: {p}" for p in problems]
    message = "Biaya & kalori dicek ulang" + (" — ada peringatan" if problems else " — sesuai target")
    _emit(runtime, "sub_cek", message)
    return {"warnings": warnings}


# ======================================================================= router & graph
def route_after_terapkan(state: KitchenState) -> str:
    return "ok" if (state.get("sub_result") or {}).get("berhasil") else "gagal"


def route_cost(state: KitchenState) -> str:
    return "nilai_pantry" if state.get("constraints", {}).get("pantry_only") else "budget"


@lru_cache(maxsize=1)
def build_substitution_graph():
    graph = StateGraph(KitchenState, context_schema=PipelineContext)
    graph.add_node("sub_kandidat", sub_kandidat, retry_policy=LLM_NODE_RETRY)
    graph.add_node("sub_evaluasi", sub_evaluasi)
    graph.add_node("sub_terapkan", sub_terapkan)
    graph.add_node("nutrisi", nodes.nutrisi, retry_policy=LLM_NODE_RETRY)
    graph.add_node("budget", nodes.budget, retry_policy=LLM_NODE_RETRY)
    graph.add_node("nilai_pantry", nodes.nilai_pantry, retry_policy=LLM_NODE_RETRY)
    graph.add_node("sub_cek", sub_cek)
    graph.add_node("food_safety", nodes.food_safety, retry_policy=LLM_NODE_RETRY)
    graph.add_node("shopping_list", nodes.shopping_list)

    graph.add_edge(START, "sub_kandidat")
    graph.add_edge("sub_kandidat", "sub_evaluasi")
    graph.add_edge("sub_evaluasi", "sub_terapkan")
    graph.add_conditional_edges("sub_terapkan", route_after_terapkan, {"ok": "nutrisi", "gagal": END})
    graph.add_conditional_edges("nutrisi", route_cost, {"budget": "budget", "nilai_pantry": "nilai_pantry"})
    graph.add_edge("budget", "sub_cek")
    graph.add_edge("nilai_pantry", "sub_cek")
    graph.add_edge("sub_cek", "food_safety")
    graph.add_edge("food_safety", "shopping_list")
    graph.add_edge("shopping_list", END)
    return graph.compile(name="ganti_bahan", checkpointer=False)


def run_substitution(state: dict, index: int, reason: str, ctx: ToolContext,
                     on_update: Callable[[str, str], None] | None = None) -> dict:
    if reason not in REASONS:
        raise ValueError(f"Alasan tidak valid: {reason}")
    if not (0 <= index < len(state.get("recipe", {}).get("bahan", []))):
        raise ValueError("Bahan yang dipilih tidak valid")
    initial = {**state, "sub_target_index": index, "sub_reason": reason, "sub_candidates": [],
               "sub_evaluations": [], "sub_result": {}}
    context = make_context(ctx)
    if "pantry_items" not in state and context.toolkit:  # resep dibuka dari database: ambil isi pantry terbaru
        try:
            initial["pantry_items"] = context.toolkit["pantry"].invoke({"action": "list"})
        except Exception:  # noqa: BLE001
            initial["pantry_items"] = []
    return stream_graph(build_substitution_graph(), initial, context, on_update)
