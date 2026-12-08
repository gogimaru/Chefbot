"""Halaman Generate Resep: input, progres LangGraph, hasil, konfirmasi menu, generate ulang, ganti bahan."""
from __future__ import annotations

import logging

import streamlit as st

from agents.graph import NODE_LABELS, run_generation
from agents.substitution import run_substitution
from tools.recipe_generator import CUISINE_OPTIONS, DIET_OPTIONS
from ui import components as c
from utils.config import MODE_BELANJA, MODE_PANTRY, TINGKAT_KESULITAN

logger = logging.getLogger(__name__)

DEFAULTS = {
    "gi_porsi": 2,
    "gi_mode": MODE_PANTRY,
    "gi_cuisine": "Bebas",
    "gi_waktu": 45,
    "gi_kesulitan": "mudah",
    "gi_diet": ["halal"],
    "gi_kalori": 0,
    "gi_catatan": "",
}
DEFAULT_BUDGET = 50_000
MODE_LABEL = {MODE_PANTRY: "🥫 Dari pantry saja", MODE_BELANJA: "🛒 Boleh belanja"}


def _init_defaults() -> None:
    for key, value in DEFAULTS.items():
        st.session_state.setdefault(key, value)


def _collect_inputs() -> dict:
    mode = st.session_state.gi_mode or MODE_PANTRY
    budget = c.parse_money(st.session_state.get("gi_budget_text")) if mode == MODE_BELANJA else None
    return {
        "porsi": int(st.session_state.gi_porsi),
        "budget": budget,
        "mode": mode,
        "cuisine": st.session_state.gi_cuisine,
        "waktu_maks": int(st.session_state.gi_waktu),
        "kesulitan": st.session_state.gi_kesulitan or "mudah",
        "diet": list(st.session_state.gi_diet or []),
        "target_kalori": float(st.session_state.gi_kalori) if st.session_state.gi_kalori else None,
        "catatan": (st.session_state.gi_catatan or "").strip(),
    }


def _status_callback(status):
    """Terima progres dari custom stream LangGraph (node, pesan) dan tampilkan di st.status."""
    def on_update(node: str, message: str) -> None:
        label = NODE_LABELS.get(node, node)
        status.write(f"✅ **{label}** — {message}")
        status.update(label=f"{label}…")

    return on_update


def _run_generation(inputs: dict, avoid_names: list[str] | None = None) -> bool:
    ctx = c.tool_context()
    with st.status("🤖 Agent sedang menyiapkan resep…", expanded=True) as status:
        try:
            result = run_generation(inputs, ctx, avoid_names, _status_callback(status))
        except ValueError as exc:
            status.update(label="Tidak bisa membuat resep", state="error")
            st.error(str(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception("Generate resep gagal")
            status.update(label="Gagal membuat resep", state="error")
            st.error(f"Terjadi kesalahan saat membuat resep: {exc}")
            return False
        status.update(label=f"Resep siap: {result['recipe']['nama_resep']}", state="complete", expanded=False)
    st.session_state.gen_result = result
    st.session_state.gen_inputs = inputs
    st.session_state.gen_flags = {}
    return True


def _run_substitution(index: int, reason: str) -> None:
    result = st.session_state.gen_result
    ctx = c.tool_context(allow_firecrawl=True)
    with st.status("🔁 Mencari bahan pengganti…", expanded=True) as status:
        try:
            new_state = run_substitution(result, index, reason, ctx, _status_callback(status))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Substitusi gagal")
            status.update(label="Gagal mengganti bahan", state="error")
            st.error(f"Terjadi kesalahan: {exc}")
            return
        sub = new_state.get("sub_result") or {}
        if not sub.get("berhasil"):
            status.update(label="Tidak ada pengganti yang cocok", state="error")
            st.warning(sub.get("pesan", "Tidak ada pengganti yang cocok."))
            return
        status.update(label=f"{sub['lama']['nama']} → {sub['baru']['nama']}", state="complete", expanded=False)
    flags = st.session_state.get("gen_flags") or {}
    st.session_state.gen_result = new_state
    st.session_state.gen_flags = {"history_saved": True} if flags.get("history_saved") and not flags.get("confirmed") else {}
    c.flash(f"'{sub['lama']['nama']}' diganti dengan '{sub['baru']['nama']}'.")
    st.rerun()


def _confirm_menu(result: dict) -> None:
    """Satu tombol: simpan ke riwayat + kurangi stok pantry + masukkan yang perlu dibeli ke shopping list."""
    flags = st.session_state.setdefault("gen_flags", {})
    recipe = result["recipe"]
    done: list[str] = []
    try:
        if not flags.get("history_saved"):
            c.history_repo().add(c.history_record(result))
            flags["history_saved"] = True
        done.append("disimpan ke riwayat")
        if not flags.get("stock_deducted"):
            changes = c.pantry_tool().deduct_after_cooking(recipe["bahan"])
            flags["stock_deducted"] = True
            changed = sum(1 for ch in changes if "sesudah" in ch)
            if changed:
                done.append(f"stok {changed} bahan pantry dikurangi")
        items = result.get("shopping_items") or []
        if items and not flags.get("shopping_saved"):
            c.shopping_repo().add_many(items, sumber_resep=recipe["nama_resep"])
            flags["shopping_saved"] = True
            done.append(f"{len(items)} bahan masuk shopping list")
        flags["confirmed"] = True
    except Exception as exc:  # noqa: BLE001
        logger.exception("Konfirmasi menu gagal")
        st.error(f"Gagal mengonfirmasi menu: {exc}")
        return
    c.flash("Menu dikonfirmasi: " + ", ".join(done) + ".")
    st.rerun()


def _render_actions(result: dict):
    def draw(col_confirm, col_regen) -> None:
        flags = st.session_state.setdefault("gen_flags", {})
        confirmed = bool(flags.get("confirmed"))
        if col_confirm.button("✅ Dikonfirmasi" if confirmed else "✅ Konfirmasi menu", type="primary",
                              disabled=confirmed, key="ga_confirm", width="stretch",
                              help="Simpan ke riwayat, kurangi stok pantry, dan masukkan bahan yang perlu dibeli "
                                   "ke shopping list."):
            _confirm_menu(result)
        if col_regen.button("🔄 Generate ulang", key="ga_regen", disabled=not result.get("inputs"), width="stretch",
                            help="Buat resep lain dengan permintaan yang sama."):
            avoid = [*result.get("avoid_names", []), result["recipe"]["nama_resep"]]
            if _run_generation(result["inputs"], avoid_names=avoid):
                st.rerun()

    return draw


def _render_inputs() -> None:
    with st.container(border=True):
        top = st.columns([2.2, 2, 1.5], vertical_alignment="bottom")
        top[0].segmented_control("Bahan", [MODE_PANTRY, MODE_BELANJA], format_func=MODE_LABEL.get, key="gi_mode",
                                 required=True)
        if (st.session_state.get("gi_mode") or MODE_PANTRY) == MODE_BELANJA:
            c.money_input(top[1], "Budget belanja (Rp)", "gi_budget", DEFAULT_BUDGET,
                          help="Dibandingkan dengan biaya bahan yang perlu dibeli.")
        top[2].segmented_control("Kesulitan", list(TINGKAT_KESULITAN), format_func=str.capitalize, key="gi_kesulitan",
                                 required=True)

        row = st.columns(4)
        row[0].number_input("Porsi", min_value=1, max_value=20, step=1, key="gi_porsi")
        row[1].number_input("Waktu maks. (menit)", min_value=5, max_value=480, step=5, key="gi_waktu")
        row[2].selectbox("Masakan", CUISINE_OPTIONS, key="gi_cuisine")
        row[3].number_input("Target kalori/porsi", min_value=0, max_value=3000, step=50, key="gi_kalori",
                            help="0 = tanpa target. Toleransi ±10%.")
        st.pills("Preferensi diet", DIET_OPTIONS, selection_mode="multi", key="gi_diet", format_func=str.capitalize)
        st.text_input("Catatan", key="gi_catatan",
                      placeholder="tidak terlalu pedas")


def render() -> None:
    c.require_login()
    _init_defaults()
    st.title("🍳 Generate Resep")
    _render_inputs()
    if st.button("🍳 Buat resep", type="primary", key="btn_generate", width="stretch"):
        inputs = _collect_inputs()
        if inputs["mode"] == MODE_BELANJA and (inputs["budget"] or 0) <= 0:
            st.error("Isi budget belanja lebih dari 0, mis. 50,000.")
        else:
            _run_generation(inputs)

    result = st.session_state.get("gen_result")
    if result and result.get("recipe"):
        st.divider()
        c.render_result(result, on_substitute=_run_substitution, actions=_render_actions(result))
