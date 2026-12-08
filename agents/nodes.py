"""Node-node LangGraph. Setiap node menerima (state, runtime) dan mengembalikan update state.

- Objek non-serializable (toolkit LangChain, client Supabase) dikirim lewat *runtime context*
  LangGraph (`StateGraph(..., context_schema=PipelineContext)` + `graph.stream(..., context=...)`).
- Progres tiap node dikirim lewat *custom stream* LangGraph (`runtime.stream_writer`) agar UI bisa
  menampilkannya di st.status tanpa menyimpan log di state.
"""
import logging
from typing import Any

from langgraph.runtime import Runtime

from agents.state import KitchenState, PipelineContext
from database.repositories import ProfileRepository
from utils.config import KATEGORI_BUMBU, MODE_PANTRY, TINGKAT_KESULITAN
from utils.units import format_number, format_rupiah, round_qty

logger = logging.getLogger(__name__)

MAX_RETRY = 2


# ======================================================================= helper
def _tool(runtime: Runtime[PipelineContext], name: str):
    toolkit = runtime.context.toolkit or {}
    if name not in toolkit:
        raise RuntimeError(f"Tool '{name}' tidak tersedia di context graph")
    return toolkit[name]


def _emit(runtime: Runtime[PipelineContext], node: str, message: str) -> None:
    """Kirim progres ke custom stream (diabaikan bila graph tidak di-stream dengan mode 'custom')."""
    runtime.stream_writer({"node": node, "pesan": message})


def _to_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


# ======================================================================= 1. load_profile
def load_profile(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    client, user_id = runtime.context.client, runtime.context.user_id or state.get("user_id")
    warnings = list(state.get("warnings", []))
    profile = {"alergi": [], "pantangan": "", "keterbatasan": []}
    if client is not None and user_id:
        try:
            profile = ProfileRepository(client, user_id).get()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Profil gagal dimuat: %s", exc)
            warnings.append("Profil tidak dapat dimuat dari database; memakai profil default.")
    else:
        warnings.append("Tidak ada koneksi database; memakai profil default.")
    profile = {k: profile.get(k) for k in ("alergi", "pantangan", "keterbatasan")}
    message = (
        f"Profil dimuat: {len(profile['alergi'] or [])} alergi, "
        f"{len(profile['keterbatasan'] or [])} keterbatasan memasak"
    )
    _emit(runtime, "load_profile", message)
    return {"profile": profile, "warnings": warnings}


# ======================================================================= 2. parse_input
def parse_input(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    raw = state.get("inputs", {})
    profile = state.get("profile", {})
    pantry_only = raw.get("mode") == MODE_PANTRY
    porsi = min(20, max(1, int(raw.get("porsi") or 1)))
    waktu = min(480, max(5, int(raw.get("waktu_maks") or 60)))
    kesulitan = raw.get("kesulitan") if raw.get("kesulitan") in TINGKAT_KESULITAN else "mudah"
    target = _to_float(raw.get("target_kalori"))
    budget = None if pantry_only else _to_float(raw.get("budget"))
    constraints = {
        "porsi": porsi,
        "budget": budget,
        "pantry_only": pantry_only,
        "mode": raw.get("mode"),
        "cuisine": raw.get("cuisine") or "Bebas",
        "waktu_maks": waktu,
        "kesulitan": kesulitan,
        "diet": [d.lower() for d in raw.get("diet") or []],
        "target_kalori": target,
        "rentang_kalori": [round(target * 0.9, 1), round(target * 1.1, 1)] if target else None,
        "catatan": (raw.get("catatan") or "").strip()[:500],
        "alergi": profile.get("alergi") or [],
        "pantangan": profile.get("pantangan") or "",
        "keterbatasan": profile.get("keterbatasan") or [],
    }
    mode_text = "hanya dari pantry" if pantry_only else f"boleh belanja (budget {format_rupiah(budget) if budget else 'bebas'})"
    message = f"Input diproses: {porsi} porsi, maks {waktu} menit, {kesulitan}, mode {mode_text}"
    _emit(runtime, "parse_input", message)
    return {"constraints": constraints}


# ======================================================================= 3. cek_pantry
def cek_pantry(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    pantry = _tool(runtime, "pantry")
    warnings = list(state.get("warnings", []))
    try:
        items = pantry.invoke({"action": "list"})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Pantry gagal dimuat: %s", exc)
        items = []
        warnings.append("Pantry tidak dapat dimuat; resep dibuat tanpa data pantry.")
    usable = pantry.invoke({"action": "usable", "payload": {"pantry_items": items}}) if items else []
    constraints = state.get("constraints", {})
    if constraints.get("pantry_only"):
        cooking = [i for i in usable if i.get("kategori") not in KATEGORI_BUMBU]
        if not cooking:
            raise ValueError(
                "Mode 'Hanya dari pantry' membutuhkan minimal satu bahan masak (protein/sayur & buah/karbohidrat) "
                "dengan stok tersedia di pantry. Tambahkan bahan di menu Pantry atau pilih mode 'Boleh belanja'."
            )
    message = f"Pantry dicek: {len(items)} item, {len(usable)} bisa dipakai"
    _emit(runtime, "cek_pantry", message)
    return {"pantry_items": items, "pantry_usable": usable, "warnings": warnings}


def cek_pantry_refresh(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    """Cocokkan ulang resep yang sudah ada dengan isi pantry terbaru (tanpa generate ulang)."""
    pantry = _tool(runtime, "pantry")
    try:
        items = pantry.invoke({"action": "list"})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Pantry gagal dimuat: %s", exc)
        items = []
    check = pantry.invoke(
        {"action": "match_recipe", "payload": {"bahan": state["recipe"]["bahan"], "pantry_items": items}}
    )
    usable = pantry.invoke({"action": "usable", "payload": {"pantry_items": items}}) if items else []
    message = f"Pantry dicek ulang: {len(items)} item"
    _emit(runtime, "cek_pantry_refresh", message)
    return {"pantry_items": items, "pantry_usable": usable, "pantry_check": check}


# ======================================================================= 4. generate_resep
def generate_resep(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    generator = _tool(runtime, "recipe_generator")
    pantry = _tool(runtime, "pantry")
    attempt = state.get("retry_count", 0)
    result = generator.invoke(
        {
            "constraints": state["constraints"],
            "pantry_items": state.get("pantry_usable", []),
            "feedback": state.get("retry_feedback", []) if attempt else [],
            "avoid_names": state.get("avoid_names", []),
        }
    )
    recipe = result["recipe"]
    check = pantry.invoke(
        {"action": "match_recipe", "payload": {"bahan": recipe["bahan"], "pantry_items": state.get("pantry_items", [])}}
    )
    meta = {"sumber": result.get("sumber"), "referensi": result.get("referensi", []), "peringatan": result.get("warnings", [])}
    label = f"percobaan ulang ke-{attempt}" if attempt else "percobaan pertama"
    message = f"Resep dibuat ({label}): {recipe['nama_resep']} — sumber {meta['sumber']}"
    _emit(runtime, "generate_resep", message)
    return {"recipe": recipe, "recipe_meta": meta, "pantry_check": check}


# ======================================================================= 5. nutrisi
def nutrisi(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    tool = _tool(runtime, "nutritionist")
    target = state.get("constraints", {}).get("target_kalori")
    nutrition = tool.invoke({"recipe": state["recipe"], "target_kalori": target})
    per = nutrition["per_porsi"]
    message = (
        f"Nutrisi dihitung: {format_number(per['kalori_kkal'])} kkal/porsi, protein {format_number(per['protein_g'], 1)} g "
        f"({nutrition.get('sumber_data')})"
    )
    _emit(runtime, "nutrisi", message)
    return {"nutrition": nutrition}


# ======================================================================= 6. budget
def budget(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    tool = _tool(runtime, "budget_planner")
    constraints = state.get("constraints", {})
    cost = tool.invoke(
        {"recipe": state["recipe"], "pantry_check": state.get("pantry_check", []), "budget": constraints.get("budget"),
         "mode": "belanja"}
    )
    status = ""
    if cost.get("budget_rp"):
        status = " — dalam budget" if cost.get("dalam_budget") else " — MELEBIHI budget"
    message = f"Biaya dihitung: belanja {format_rupiah(cost['total_belanja_rp'])}, total {format_rupiah(cost['total_rp'])}{status}"
    _emit(runtime, "budget", message)
    return {"cost": cost}


def nilai_pantry(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    """Mode pantry-only: tanpa cek budget, hanya estimasi nilai bahan pantry yang terpakai."""
    tool = _tool(runtime, "budget_planner")
    cost = tool.invoke({"recipe": state["recipe"], "pantry_check": state.get("pantry_check", []), "budget": None,
                        "mode": "pantry"})
    message = f"Budget dilewati (mode pantry). Estimasi nilai bahan pantry terpakai: {format_rupiah(cost['total_rp'])}"
    _emit(runtime, "nilai_pantry", message)
    return {"cost": cost}


# ======================================================================= evaluasi (loop retry)
def evaluate_problems(state: KitchenState) -> list[str]:
    """Masalah biaya > budget atau kalori di luar target ±10%."""
    constraints = state.get("constraints", {})
    problems: list[str] = []
    cost = state.get("cost") or {}
    if not constraints.get("pantry_only") and constraints.get("budget") and cost:
        spend = cost.get("total_belanja_rp", 0)
        if spend > constraints["budget"]:
            expensive = sorted(
                (c for c in cost.get("items", []) if c.get("biaya_belanja_rp", 0) > 0),
                key=lambda c: c["biaya_belanja_rp"], reverse=True,
            )[:3]
            detail = ", ".join(f"{c['nama']} ({format_rupiah(c['biaya_belanja_rp'])})" for c in expensive)
            problems.append(
                f"Biaya belanja {format_rupiah(spend)} melebihi budget {format_rupiah(constraints['budget'])}. "
                f"Bahan termahal: {detail}. Ganti dengan bahan lebih murah, kurangi takaran, atau maksimalkan bahan pantry."
            )
    nutrition = state.get("nutrition") or {}
    if constraints.get("target_kalori") and nutrition and nutrition.get("dalam_target") is False:
        kcal = nutrition["per_porsi"]["kalori_kkal"]
        low, high = constraints["rentang_kalori"]
        hint = ("kurangi minyak/santan/gula/lemak atau porsi karbohidrat" if kcal > high
                else "tambah sumber protein/karbohidrat kompleks atau perbesar takaran")
        problems.append(
            f"Kalori per porsi {format_number(kcal)} kkal di luar target {format_number(constraints['target_kalori'])} kkal "
            f"(rentang {format_number(low)}–{format_number(high)} kkal): {hint}."
        )
    return problems


def evaluasi(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    problems = evaluate_problems(state)
    retry = state.get("retry_count", 0)
    recipe_name = state.get("recipe", {}).get("nama_resep", "")
    if problems and retry < MAX_RETRY:
        feedback = [f"Resep sebelumnya '{recipe_name}' belum memenuhi target.", *problems]
        message = f"Evaluasi: belum sesuai target → generate ulang ({retry + 1}/{MAX_RETRY})"
        _emit(runtime, "evaluasi", message)
        return {"needs_retry": True, "retry_count": retry + 1, "retry_feedback": feedback}
    warnings = list(state.get("warnings", []))
    if problems:
        warnings.extend(f"Setelah {MAX_RETRY} kali percobaan ulang masih belum sesuai: {p}" for p in problems)
        message = "Evaluasi: target belum tercapai setelah batas percobaan ulang — peringatan ditampilkan"
    else:
        message = "Evaluasi: biaya dan kalori sesuai target"
    _emit(runtime, "evaluasi", message)
    return {"needs_retry": False, "warnings": warnings}


# ======================================================================= 7. food_safety
def food_safety(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    tool = _tool(runtime, "food_safety")
    report = tool.invoke(
        {"recipe": state["recipe"], "profile": state.get("profile", {}), "pantry_check": state.get("pantry_check", [])}
    )
    status = "aman untuk profil" if report.get("aman_untuk_profil") else "ADA ALERGEN/PANTANGAN"
    message = f"Food safety dicek: {status}"
    _emit(runtime, "food_safety", message)
    return {"safety_report": report}


# ======================================================================= 8. shopping_list
def build_shopping_list(recipe: dict, pantry_check: list[dict], cost: dict | None, pantry_only: bool,
                        client: Any = None) -> list[dict]:
    """Bahan yang perlu dibeli (tidak ada/kurang/kedaluwarsa di pantry), dibulatkan ke kemasan beli wajar.

    Jumlah & harga diambil dari hasil budget_planner (beli_jumlah, kemasan, biaya_belanja_rp).
    Mode hanya dari pantry: tidak ada yang dibeli.
    """
    if pantry_only:
        return []
    cost_by_name = {c["nama"]: c for c in (cost or {}).get("items", [])}
    items: list[dict] = []
    for ingredient, check in zip(recipe.get("bahan", []), pantry_check):
        status = check.get("status")
        if status not in ("tidak_ada", "kedaluwarsa", "bumbu_habis", "kurang"):
            continue
        nama = ingredient["nama"]
        cost_item = cost_by_name.get(nama, {})
        need = float(check.get("kurang") or ingredient["jumlah"])
        if cost_item.get("beli_jumlah"):
            qty, unit = cost_item["beli_jumlah"], cost_item.get("beli_satuan") or ingredient["satuan"]
            kebutuhan = cost_item.get("kebutuhan") or need
        else:  # data biaya lama / tanpa kemasan
            qty, unit, kebutuhan = round_qty(need, ingredient["satuan"]), ingredient["satuan"], need
        reason = {
            "tidak_ada": "belum ada di pantry",
            "kedaluwarsa": "stok pantry kedaluwarsa",
            "bumbu_habis": "bumbu habis",
            "kurang": "stok pantry kurang",
        }[status]
        items.append({
            "nama": nama, "kategori": ingredient["kategori"], "jumlah": qty, "satuan": unit,
            "kemasan": cost_item.get("kemasan") or "", "kebutuhan": kebutuhan,
            "estimasi_harga_rp": round(cost_item.get("biaya_belanja_rp", 0)), "alasan": reason, "wajib": True,
        })
    return items


def shopping_list(state: KitchenState, runtime: Runtime[PipelineContext]) -> dict:
    constraints = state.get("constraints", {})
    items = build_shopping_list(
        state.get("recipe", {}), state.get("pantry_check", []), state.get("cost"), bool(constraints.get("pantry_only")),
        runtime.context.client,
    )
    message = f"Daftar belanja disusun: {len(items)} bahan perlu dibeli"
    _emit(runtime, "shopping_list", message)
    return {"shopping_items": items}


# ======================================================================= router
def route_after_nutrisi(state: KitchenState) -> str:
    """Conditional edge: mode pantry-only melewati node budget."""
    return "lewati_budget" if state.get("constraints", {}).get("pantry_only") else "budget"


def route_after_evaluasi(state: KitchenState) -> str:
    """Conditional edge: loop ke generate_resep bila perlu retry; mode pantry ke nilai_pantry."""
    if state.get("needs_retry"):
        return "retry"
    if state.get("constraints", {}).get("pantry_only"):
        return "nilai_pantry"
    return "lanjut"
