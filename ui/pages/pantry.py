"""Halaman Pantry: tambah bahan, peringatan (kedaluwarsa & kekurangan stok), daftar per kategori dalam bentuk tabel."""
from __future__ import annotations

from datetime import date, datetime

import streamlit as st

from tools.pantry import expiry_state, is_bumbu
from ui import components as c
from utils.config import KATEGORI_BAHAN_MASAK, KATEGORI_VALID, SATUAN_VALID, STATUS_BUMBU
from utils.ingredient_map import normalize_name
from utils.units import format_qty

TAB_KEY = "kategori"
FILTERS = ["Semua", "Mendekati kedaluwarsa", "Kedaluwarsa", "Kekurangan stok"]
STATUS_TEXT = {"ada": "🟢 ada", "hampir habis": "🟡 hampir habis", "habis": "🔴 habis"}


def _parse_date(value) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _is_low(item: dict) -> bool:
    if is_bumbu(item["kategori"]):
        return item.get("status_bumbu") in ("hampir habis", "habis")
    return (item.get("jumlah") or 0) <= 0


def _detect_category() -> None:
    """Callback nama bahan: agent menentukan kategori otomatis (bisa diubah)."""
    nama = (st.session_state.get("pa_nama") or "").strip()
    if not nama:
        return
    before = st.session_state.get("pa_kategori", "protein") in KATEGORI_BAHAN_MASAK
    try:
        result = c.pantry_tool().detect_category(nama)
    except Exception:  # noqa: BLE001 - deteksi gagal: pengguna pilih manual
        return
    st.session_state.pa_kategori = result["kategori"]
    st.session_state.pa_detected = True
    # kolom isian berubah (jumlah <-> status) -> minta pengguna cek dulu sebelum menyimpan
    st.session_state.pa_fields_changed = before != (result["kategori"] in KATEGORI_BAHAN_MASAK)


def _render_alerts(alerts: dict) -> None:
    if alerts["kedaluwarsa"]:
        st.error("⛔ **Kedaluwarsa:** " + ", ".join(i["nama"] for i in alerts["kedaluwarsa"]))
    if alerts["hampir_kedaluwarsa"]:
        st.warning("⏳ **Segera kedaluwarsa:** " + ", ".join(
            f"{i['nama']} ({'hari ini' if i['sisa_hari'] == 0 else str(i['sisa_hari']) + ' hari lagi'})"
            for i in alerts["hampir_kedaluwarsa"]))
    low = alerts["bumbu_hampir_habis"] + alerts["bumbu_habis"] + alerts["stok_habis"]
    if low:
        st.info("🛒 **Kekurangan stok:** " + ", ".join(i["nama"] for i in low))


def _render_add_form() -> None:
    st.session_state.setdefault("pa_kategori", "protein")
    fields_changed = st.session_state.pop("pa_fields_changed", False)
    with st.container(border=True):
        st.markdown("**Tambah bahan**")
        kategori = st.session_state.pa_kategori
        masak = kategori in KATEGORI_BAHAN_MASAK
        spec = [2.4, 1.7, 1, 0.9, 1.5, 1.1] if masak else [2.4, 1.7, 1.9, 1.5, 1.1]
        cols = st.columns(spec, vertical_alignment="bottom")
        cols[0].text_input("Nama bahan", key="pa_nama", on_change=_detect_category, placeholder="")
        cols[1].selectbox("Kategori", list(KATEGORI_VALID), format_func=c.kategori_label, key="pa_kategori")
        jumlah = satuan = status = None
        if masak:
            jumlah = cols[2].number_input("Jumlah", min_value=0.0, value=500.0, step=50.0, key="pa_jumlah", format="%g")
            satuan = cols[3].selectbox("Satuan", list(SATUAN_VALID), key="pa_satuan")
        else:
            status = cols[2].selectbox("Stok", list(STATUS_BUMBU), format_func=STATUS_TEXT.get, key="pa_status")
        tanggal = cols[-2].date_input("Kedaluwarsa", value=None, format="DD/MM/YYYY", key="pa_tanggal")
        clicked = cols[-1].button("Tambah", type="primary", key="pa_btn_save", width="stretch")
        if st.session_state.get("pa_detected"):
            st.caption("Kategori dipilih otomatis — ubah bila kurang tepat.")
    if not clicked:
        return
    nama = (st.session_state.get("pa_nama") or "").strip()
    if not nama:
        st.error("Nama bahan wajib diisi.")
        return
    if fields_changed:
        st.info("Kategori baru saja diisi otomatis. Periksa jumlah/stok, lalu klik Tambah lagi.")
        return
    try:
        c.pantry_tool().add_item(nama=nama, kategori=kategori, jumlah=jumlah, satuan=satuan, status_bumbu=status,
                                 tanggal_kedaluwarsa=tanggal.isoformat() if tanggal else None)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Gagal menyimpan: {exc}")
        return
    for key in ("pa_nama", "pa_tanggal", "pa_detected"):
        st.session_state.pop(key, None)
    st.session_state[TAB_KEY] = c.kategori_label(kategori)  # tampilkan tab tempat bahan baru berada
    c.flash(f"'{nama}' ditambahkan ke pantry.")
    st.rerun()


def _matches_filter(item: dict, search: str, filter_name: str) -> bool:
    if search and normalize_name(search) not in normalize_name(item["nama"]):
        return False
    state, _ = expiry_state(item)
    if filter_name == "Mendekati kedaluwarsa":
        return state == "dekat"
    if filter_name == "Kedaluwarsa":
        return state == "kedaluwarsa"
    if filter_name == "Kekurangan stok":
        return _is_low(item)
    return True


def _update_status(item_id: str) -> None:
    status = st.session_state.get(f"pq_status_{item_id}")
    try:
        c.pantry_tool().set_bumbu_status(item_id, status)
    except Exception as exc:  # noqa: BLE001
        c.flash(f"Gagal memperbarui stok: {exc}", "error")


def _expiry_text(item: dict) -> str:
    tanggal = _parse_date(item.get("tanggal_kedaluwarsa"))
    if not tanggal:
        return "—"
    state, days = expiry_state(item)
    text = tanggal.strftime("%d/%m/%Y")
    if state == "kedaluwarsa":
        return f"⛔ {text}"
    if state == "dekat":
        return f"⏳ {text} ({'hari ini' if days == 0 else f'{days} hari lagi'})"
    return text


SPEC = [3, 2.2, 2.2, 0.6]


def _render_item(item: dict) -> None:
    item_id = item["id"]
    cols = st.columns(SPEC, vertical_alignment="center")
    cols[0].write(item["nama"])
    if is_bumbu(item["kategori"]):
        cols[1].selectbox("Stok", list(STATUS_BUMBU), format_func=STATUS_TEXT.get,
                          index=list(STATUS_BUMBU).index(item.get("status_bumbu") or "ada"),
                          key=f"pq_status_{item_id}", on_change=_update_status, args=(item_id,),
                          label_visibility="collapsed")
    else:
        qty = item.get("jumlah") or 0
        cols[1].write(format_qty(qty, item.get("satuan")) if qty > 0 else "🔴 habis")
    cols[2].write(_expiry_text(item))
    with cols[3].popover("✏️", help="Ubah / hapus"):
        _render_edit(item)
    c.row_divider()


def _render_edit(item: dict) -> None:
    item_id = item["id"]
    nama = st.text_input("Nama", value=item["nama"], key=f"pe_nama_{item_id}")
    kategori = st.selectbox("Kategori", list(KATEGORI_VALID), index=list(KATEGORI_VALID).index(item["kategori"]),
                            format_func=c.kategori_label, key=f"pe_kat_{item_id}")
    jumlah = satuan = status = None
    if kategori in KATEGORI_BAHAN_MASAK:
        cols = st.columns(2)
        jumlah = cols[0].number_input("Jumlah", min_value=0.0, value=float(item.get("jumlah") or 0.0), step=50.0,
                                      key=f"pe_jml_{item_id}", format="%g")
        current_unit = item.get("satuan") if item.get("satuan") in SATUAN_VALID else "g"
        satuan = cols[1].selectbox("Satuan", list(SATUAN_VALID), index=list(SATUAN_VALID).index(current_unit),
                                   key=f"pe_sat_{item_id}")
    else:
        status = st.selectbox("Stok", list(STATUS_BUMBU), format_func=STATUS_TEXT.get,
                              index=list(STATUS_BUMBU).index(item.get("status_bumbu") or "ada"), key=f"pe_st_{item_id}")
    tanggal = st.date_input("Kedaluwarsa", value=_parse_date(item.get("tanggal_kedaluwarsa")), format="DD/MM/YYYY",
                            key=f"pe_tgl_{item_id}")
    col1, col2 = st.columns(2)
    if col1.button("Simpan", key=f"pe_save_{item_id}", type="primary", width="stretch"):
        try:
            c.pantry_tool().update_item(
                item_id, nama=nama, kategori=kategori, jumlah=jumlah, satuan=satuan, status_bumbu=status,
                tanggal_kedaluwarsa=tanggal.isoformat() if tanggal else None, catatan=item.get("catatan"),
            )
            c.flash(f"'{nama}' diperbarui.")
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Gagal menyimpan: {exc}")
    if col2.button("🗑️ Hapus", key=f"pe_del_{item_id}", width="stretch"):
        try:
            c.pantry_tool().delete_item(item_id)
            c.flash(f"'{item['nama']}' dihapus dari pantry.", "info")
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Gagal menghapus: {exc}")


def render() -> None:
    c.require_login()
    st.title("🥫 Pantry")
    tool = c.pantry_tool()
    try:
        items = tool.list_items()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Pantry tidak dapat dimuat: {exc}")
        return

    _render_alerts(tool.alerts(items))
    _render_add_form()

    col1, col2 = st.columns([2, 1])
    search = col1.text_input("Cari bahan", key="pf_search", placeholder="🔍", label_visibility="collapsed")
    filter_name = col2.selectbox("Filter", FILTERS, key="pf_filter", label_visibility="collapsed")

    # label tab tetap (tanpa jumlah) + disimpan di URL (?kategori=...) -> tab tidak kembali ke awal
    # setelah tambah/ubah/hapus bahan maupun setelah halaman di-refresh
    tabs = st.tabs([c.kategori_label(k) for k in KATEGORI_VALID], key=TAB_KEY, bind="query-params")
    for tab, kategori in zip(tabs, KATEGORI_VALID):
        if tab.open is False:
            continue
        with tab:
            subset = [i for i in items if i["kategori"] == kategori and _matches_filter(i, search, filter_name)]
            if not subset:
                st.caption("Tidak ada bahan.")
                continue
            c.table_header(st.columns(SPEC), ["Bahan", "Stok", "Kedaluwarsa", ""])
            for item in subset:
                _render_item(item)
