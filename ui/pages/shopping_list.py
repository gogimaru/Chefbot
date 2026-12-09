"""Halaman Shopping List: daftar per kategori dengan jumlah & harga yang bisa diubah langsung, centang = sudah
dibeli (harga di baris itu diingat sebagai harga beli Anda), hapus, pindahkan yang sudah dibeli ke pantry."""
from __future__ import annotations

import streamlit as st

from database.repositories import UserPriceRepository, _split_pack
from tools.budget_planner import BudgetPlanner
from tools.kitchen_actions import move_shopping_to_pantry
from ui import components as c
from utils.config import KATEGORI_VALID, SATUAN_VALID
from utils.units import format_number, format_rupiah, parse_money

SPEC = [0.5, 2.8, 1.25, 0.65, 1.5, 0.5]


def _planner() -> BudgetPlanner:
    return BudgetPlanner(c.authed_client(), allow_firecrawl=False, use_llm=False, user_id=c.current_user()["user_id"])


def rescale_pack(kemasan: str | None, old_qty: float, new_qty: float) -> str | None:
    """Sesuaikan label kemasan saat jumlah diubah: '2 papan' 500 g -> 750 g = '3 papan'.
    Bila jumlah baru bukan kelipatan kemasan, label dihapus (jumlah tetap tampil dalam g/ml/pcs)."""
    pack = _split_pack(kemasan)
    if not pack or old_qty <= 0 or pack[0] <= 0:
        return None
    count = new_qty / (old_qty / pack[0])
    if abs(count - round(count)) > 1e-6 or round(count) < 1:
        return None
    return f"{int(round(count))} {pack[1]}"


def _qty_key(item_id: str) -> str:
    return f"sl_qty_{item_id}"


def _price_key(item_id: str) -> str:
    return f"sl_harga_{item_id}"


def _sync_widgets(item: dict) -> None:
    """Isi kotak jumlah/harga dari database; isi ulang bila data berubah dari tempat lain (mis. konfirmasi menu)."""
    item_id = item["id"]
    source = (item.get("jumlah"), item.get("estimasi_harga_rp"))
    src_key = f"sl_src_{item_id}"
    if st.session_state.get(src_key) != source or _qty_key(item_id) not in st.session_state:
        st.session_state[_qty_key(item_id)] = float(item.get("jumlah") or 0)
        st.session_state[_price_key(item_id)] = format_number(round(item.get("estimasi_harga_rp") or 0))
        st.session_state[src_key] = source


def _remember_price(item: dict, qty: float | None, price: float) -> bool:
    """Simpan harga beli pengguna (dipakai sebagai harga bahan ini di resep berikutnya)."""
    if not (qty and item.get("satuan") and price > 0):
        return False
    try:
        UserPriceRepository(c.authed_client(), c.current_user()["user_id"]).save(item["nama"], qty, item["satuan"], price)
    except Exception:  # noqa: BLE001 - tabel user_prices belum dibuat: item tetap tersimpan
        c.flash("Harga belum bisa diingat: jalankan ulang database/schema.sql di Supabase.", "warning")
        return False
    return True


def _update(item: dict, fields: dict) -> bool:
    try:
        c.shopping_repo().update(item["id"], fields)
    except Exception as exc:  # noqa: BLE001
        c.flash(f"Gagal menyimpan {item['nama']}: {exc}", "error")
        return False
    return True


# ------------------------------------------------------------------ callback baris
def _on_qty(item: dict) -> None:
    key = _qty_key(item["id"])
    new = round(float(st.session_state.get(key) or 0), 2)
    old = float(item.get("jumlah") or 0)
    if new <= 0:
        st.session_state[key] = old
        c.flash(f"Jumlah {item['nama']} harus lebih dari 0. Untuk menghapus, klik 🗑️.", "warning")
        return
    if abs(new - old) < 1e-9:
        return
    fields: dict = {"jumlah": new, "satuan": item.get("satuan") or "pcs",
                    "kemasan": rescale_pack(item.get("kemasan"), old, new)}
    price = float(item.get("estimasi_harga_rp") or 0)
    if old > 0 and price > 0:  # harga ikut menyesuaikan jumlah (harga per satuan tetap); bisa diubah lagi
        fields["estimasi_harga_rp"] = round(price * new / old)
    if not _update(item, fields):
        st.session_state[key] = old
        return
    if item.get("sudah_dibeli") and fields.get("estimasi_harga_rp"):
        _remember_price(item, new, fields["estimasi_harga_rp"])


def _on_price(item: dict) -> None:
    key = _price_key(item["id"])
    price = parse_money(st.session_state.get(key))
    if price is None or price < 0:
        st.session_state[key] = format_number(round(item.get("estimasi_harga_rp") or 0))
        c.flash("Isi harga dengan angka, mis. 18,000.", "error")
        return
    st.session_state[key] = format_number(round(price))
    if abs(price - float(item.get("estimasi_harga_rp") or 0)) < 0.5:
        return
    if not _update(item, {"estimasi_harga_rp": round(price)}):
        st.session_state[key] = format_number(round(item.get("estimasi_harga_rp") or 0))
        return
    if item.get("sudah_dibeli"):
        _remember_price(item, item.get("jumlah"), price)


def _on_check(item: dict) -> None:
    """Centang langsung = sudah dibeli (tanpa dialog). Harga di baris dianggap harga yang dibayar."""
    if item.get("sudah_dibeli"):
        _update(item, {"sudah_dibeli": False})
        return
    price = parse_money(st.session_state.get(_price_key(item["id"])))
    if price is None or price < 0:
        price = float(item.get("estimasi_harga_rp") or 0)
    if not _update(item, {"sudah_dibeli": True, "estimasi_harga_rp": round(price)}):
        return
   

def _on_delete(item: dict) -> None:
    try:
        c.shopping_repo().delete(item["id"])
    except Exception as exc:  # noqa: BLE001
        c.flash(f"Gagal menghapus {item['nama']}: {exc}", "error")


# ------------------------------------------------------------------ tampilan
def _render_add_form() -> None:
    with st.container(border=True):
        st.markdown("**Tambah item**")
        cols = st.columns([3, 1.2, 1, 1.1], vertical_alignment="bottom")
        cols[0].text_input("Nama bahan", key="sl_nama", placeholder="bayam")
        jumlah = cols[1].number_input("Jumlah", min_value=0.0, value=0.0, step=50.0, key="sl_jumlah", format="%g",
                                      help="0 = satu kemasan yang biasa dijual (mis. 1 ikat, ½ kg)")
        satuan = cols[2].selectbox("Satuan", list(SATUAN_VALID), key="sl_satuan")
        clicked = cols[3].button("Tambah", type="primary", key="sl_btn_add", width="stretch")
    if not clicked:
        return
    nama = (st.session_state.get("sl_nama") or "").strip().lower()
    if not nama:
        st.error("Nama bahan wajib diisi.")
        return
    with st.spinner("Menghitung harga…"):
        try:
            kategori = c.pantry_tool().detect_category(nama)["kategori"]
        except Exception:  # noqa: BLE001
            kategori = "sayur_buah"
        planner = _planner()
        if jumlah > 0:
            qty, unit, kemasan = jumlah, satuan, ""
            price = planner.price_of(nama, qty, unit)
        else:
            pack, unit, _ = planner.pack_for(nama, kategori, satuan)
            plan = planner.purchase_plan(nama, kategori, pack, unit, planner.lookup_price(nama))
            qty, unit, kemasan, price = plan["beli_jumlah"], plan["beli_satuan"], plan["kemasan"], plan["harga"]
    try:
        c.shopping_repo().add_many([{"nama": nama, "kategori": kategori, "jumlah": qty, "satuan": unit, "kemasan": kemasan,
                                     "estimasi_harga_rp": round(price or 0), "alasan": "ditambah manual"}])
    except Exception as exc:  # noqa: BLE001
        st.error(f"Gagal menyimpan: {exc}")
        return
    for key in ("sl_nama", "sl_jumlah"):
        st.session_state.pop(key, None)
    c.flash(f"'{nama}' ditambahkan ke shopping list.")
    st.rerun()


def _unit_text(item: dict) -> str:
    pack = _split_pack(item.get("kemasan"))
    if item.get("satuan") == "pcs" and pack:
        return pack[1]  # 2 pcs + kemasan '2 ikat' -> tampil '2' + 'ikat'
    return item.get("satuan") or "pcs"


def _render_item(item: dict) -> None:
    _sync_widgets(item)
    item_id = item["id"]
    bought = bool(item["sudah_dibeli"])
    cols = st.columns(SPEC, vertical_alignment="center")
    cols[0].button("✅" if bought else "⬜", key=f"sl_chk_{item_id}", type="tertiary", on_click=_on_check, args=(item,))
    name = f"~~{item['nama']}~~" if bought else item["nama"]
    pack = item.get("kemasan")
    if pack and item.get("satuan") != "pcs":
        name += f' <span class="sk-muted">· {pack}</span>'
    cols[1].markdown(name, unsafe_allow_html=True)
    unit = item.get("satuan") or "pcs"
    cols[2].number_input("Jumlah", min_value=0.0, step=50.0 if unit in ("g", "ml") else 1.0, format="%g",
                         key=_qty_key(item_id), on_change=_on_qty, args=(item,), label_visibility="collapsed",
                         help="Harga ikut menyesuaikan jumlah; ubah harganya bila berbeda.")
    cols[3].markdown(_unit_text(item))
    cols[4].text_input("Harga (Rp)", key=_price_key(item_id), on_change=_on_price, args=(item,),
                       label_visibility="collapsed", help="Harga dalam Rupiah, mis. 18,000")
    cols[5].button("🗑️", key=f"sl_del_{item_id}", type="tertiary",  on_click=_on_delete, args=(item,))
    c.row_divider()


def render() -> None:
    c.require_login()
    st.title("🛒 Shopping List")
    try:
        items = c.shopping_repo().list()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Shopping list tidak dapat dimuat: {exc}")
        return

    belum = sum(i["estimasi_harga_rp"] for i in items if not i["sudah_dibeli"])
    bought = [i for i in items if i["sudah_dibeli"]]
    cols = st.columns(3)
    cols[0].metric("Estimasi Budget", format_rupiah(belum))
    cols[1].metric("Sudah dibeli", f"{len(bought)} / {len(items)} item")
    with cols[2]:
        st.write("")
        if st.button(f"📦 Masukkan ke pantry ({len(bought)})", disabled=not bought, type="primary", width="stretch"
                     ):
            moved, skipped = move_shopping_to_pantry(c.shopping_repo(), c.pantry_repo(), bought)
            if moved:
                c.flash(f"Masuk ke pantry: {', '.join(moved)}.")
            if skipped:
                c.flash("Tidak dipindahkan: " + "; ".join(skipped), "warning")
            st.rerun()

    _render_add_form()

    if not items:
        st.info("Shopping list masih kosong. Konfirmasi menu di Generate Resep atau tambahkan item di atas.")
        return

    st.caption("Ubah jumlah atau harga langsung di tabel (tekan Enter). Centang ⬜ saat sudah dibeli — "
               "harganya diingat untuk menghitung resep berikutnya.")
    for kategori in KATEGORI_VALID:
        group = [i for i in items if i["kategori"] == kategori]
        if not group:
            continue
        subtotal = sum(i["estimasi_harga_rp"] for i in group)
        st.markdown(f"#### {c.kategori_label(kategori)} · {format_rupiah(subtotal)}")
        c.table_header(st.columns(SPEC), ["", "Bahan", "Jumlah", "", "Harga (Rp)", ""])
        for item in group:
            _render_item(item)
