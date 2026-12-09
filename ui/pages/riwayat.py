"""Halaman Riwayat Resep: menu yang sudah dikonfirmasi — favorit (dipin di atas), lihat, masak ulang,
hapus (dengan konfirmasi)."""
from __future__ import annotations

from datetime import datetime

import streamlit as st

from agents.graph import refresh_for_current_pantry
from ui import components as c
from utils.ingredient_map import normalize_name
from utils.units import format_number, format_qty, format_rupiah

HARI = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]
BULAN = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def _fmt_date(value: str | None) -> str:
    """'2026-12-08T05:31:00Z' -> 'Sel, 8 Des 2026 · 12:31' (waktu lokal)."""
    if not value:
        return "-"
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return value[:16]
    return f"{HARI[moment.weekday()]}, {moment.day} {BULAN[moment.month - 1]} {moment.year} · {moment:%H:%M}"


def _cook_again(record: dict) -> None:
    state = c.state_from_history(record)
    with st.spinner("Mencocokkan resep dengan pantry terbaru…"):
        try:
            state = refresh_for_current_pantry(state, c.tool_context(allow_firecrawl=False))
        except Exception as exc:  # noqa: BLE001
            st.error(f"Gagal menyiapkan resep: {exc}")
            return
    c.set_generated(state, flags={"history_saved": True})
    c.flash(f"'{record['nama_resep']}' dibuka kembali dengan isi pantry terbaru.")
    c.switch_page("generate")


def _render_delete(record: dict, col_button) -> None:
    key = f"rw_ask_{record['id']}"
    if not st.session_state.get(key):
        if col_button.button("🗑️ Hapus", key=f"rw_del_{record['id']}", width="stretch"):
            st.session_state[key] = True
            st.rerun()
        return
    with st.container(border=True):
        st.markdown(f"Hapus **{record['nama_resep']}** dari riwayat?")
        yes, no, _ = st.columns([1, 1, 3])
        if yes.button("Ya, hapus", key=f"rw_yes_{record['id']}", type="primary", width="stretch"):
            try:
                c.history_repo().delete(record["id"])
                st.session_state.pop(key, None)
                c.flash(f"'{record['nama_resep']}' dihapus dari riwayat.", "info")
                st.rerun()
            except Exception as exc:  # noqa: BLE001
                st.error(f"Gagal menghapus: {exc}")
        if no.button("Batal", key=f"rw_no_{record['id']}", width="stretch"):
            st.session_state.pop(key, None)
            st.rerun()


def _toggle_favorite(record: dict) -> None:
    favorit = not record.get("favorit")
    try:
        c.history_repo().set_favorite(record["id"], favorit)
    except Exception as exc:  # noqa: BLE001
        c.flash(f"Gagal mengubah favorit: {exc}", "error")
        return
    if favorit:
        st.toast(f"⭐ {record['nama_resep']} dipin ke atas.")


def _render_record(record: dict) -> None:
    recipe = record.get("resep") or {}
    cost = record.get("biaya") or {}
    nutrition = record.get("nutrisi") or {}
    kcal = (nutrition.get("per_porsi") or {}).get("kalori_kkal")
    belanja = sum(i.get("estimasi_harga_rp") or 0 for i in record.get("shopping_list") or []) \
        or cost.get("total_belanja_rp")
    when = f" — {_fmt_date(record['created_at'])}" if record.get("created_at") else ""
    favorit = bool(record.get("favorit"))
    icon = "⭐" if favorit else "🍽️"  # tanda favorit tetap terlihat walau kotak tertutup
    with st.expander(f"{icon} **{record['nama_resep']}**{when}"):
        cols = st.columns([1, 1, 1, 1, 0.2])  # kolom terakhir: bintang di kanan atas kotak resep
        cols[4].button("⭐" if favorit else "☆", key=f"rw_fav_{record['id']}", type="tertiary",
                       on_click=_toggle_favorite, args=(record,),
                       help="Lepas dari atas" if favorit else "Favoritkan (pin ke atas)")
        cols[0].metric("Porsi", record.get("porsi") or recipe.get("porsi", "-"))
        cols[1].metric("Waktu", f"{recipe.get('total_waktu_menit', '-')} mnt")
        cols[2].metric("Kalori/porsi", f"{format_number(kcal)} kkal" if kcal else "-")
        cols[3].metric("Belanja", format_rupiah(belanja or 0))
        left, right = st.columns(2)
        with left:
            st.markdown("**Bahan**")
            st.markdown("\n".join(
                f"- {b['nama']} — {format_qty(b['jumlah'], b['satuan'])}"
                + (f" ({b['ukuran_rumah_tangga']})" if b.get("ukuran_rumah_tangga") else "")
                for b in recipe.get("bahan", [])
            ))
        with right:
            st.markdown("**Langkah**")
            st.markdown("\n".join(f"{i}. {s}" for i, s in enumerate(recipe.get("langkah", []), start=1)))
        b1, b2, _ = st.columns([1, 1, 3])
        if b1.button("🍳 Masak ulang", key=f"rw_cook_{record['id']}", type="primary", width="stretch"):
            _cook_again(record)
        _render_delete(record, b2)


def render() -> None:
    c.require_login()
    st.title("📚 Riwayat Resep")
    try:
        records = c.history_repo().list()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Riwayat tidak dapat dimuat: {exc}")
        return
    if not records:
        st.info("Belum ada riwayat. Menu yang dikonfirmasi di Generate Resep otomatis masuk ke sini.")
        return

    search = st.text_input("Cari resep", key="rw_search", placeholder="🔍 Cari resep", label_visibility="collapsed")
    if search:
        records = [r for r in records if normalize_name(search) in normalize_name(r["nama_resep"])]

    favorites = [r for r in records if r.get("favorit")]
    others = [r for r in records if not r.get("favorit")]
    if favorites:
        st.markdown("**⭐ Favorit**")
        for record in favorites:
            _render_record(record)
        if others:
            st.markdown("**Resep lainnya**")
    for record in others:
        _render_record(record)
