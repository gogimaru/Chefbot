"""Halaman Shopping List: daftar per kategori, centang sudah dibeli (sekalian catat harga beli), hapus,
pindahkan yang sudah dibeli ke pantry."""
from __future__ import annotations

import streamlit as st

from database.repositories import UserPriceRepository
from tools.budget_planner import BudgetPlanner
from tools.kitchen_actions import move_shopping_to_pantry
from ui import components as c
from utils.config import KATEGORI_VALID, SATUAN_VALID
from utils.units import format_buy_qty, format_number, format_rupiah, parse_money

SPEC = [0.55, 3.2, 2.2, 1.7, 0.55]


def _planner() -> BudgetPlanner:
    return BudgetPlanner(c.authed_client(), allow_firecrawl=False, use_llm=False, user_id=c.current_user()["user_id"])


@st.dialog("Konfirmasi pembelian")
def _confirm_purchase(item: dict) -> None:
    st.markdown(f"**{item['nama']}** — {format_buy_qty(item.get('jumlah'), item.get('satuan'), item.get('kemasan'))}")
    key = f"buy_price_{item['id']}"
    st.session_state.setdefault(key, format_number(item.get("estimasi_harga_rp") or 0))
    st.text_input("Harga yang Anda bayar (Rp)", key=key, help="Dipakai sebagai harga bahan ini saat menghitung resep berikutnya.")
    if st.button("✓ Sudah dibeli", type="primary", width="stretch"):
        price = parse_money(st.session_state.get(key))
        if price is None or price < 0:
            st.error("Isi harga dengan angka, mis. 18,000.")
            return
        c.shopping_repo().update(item["id"], {"sudah_dibeli": True, "estimasi_harga_rp": price})
        if item.get("jumlah") and item.get("satuan") and price > 0:
            try:
                UserPriceRepository(c.authed_client(), c.current_user()["user_id"]).save(
                    item["nama"], item["jumlah"], item["satuan"], price)
            except Exception:  # noqa: BLE001 - tabel user_prices belum dibuat: item tetap ditandai
                c.flash("Harga belum bisa diingat: jalankan ulang database/schema.sql di Supabase.", "warning")
        st.session_state.pop(key, None)
        st.rerun()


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


def _render_item(item: dict) -> None:
    cols = st.columns(SPEC, vertical_alignment="center")
    bought = bool(item["sudah_dibeli"])
    if cols[0].button("✅" if bought else "⬜", key=f"sl_chk_{item['id']}", type="tertiary",
                      help="Batal tandai" if bought else "Tandai sudah dibeli"):
        if bought:
            c.shopping_repo().update(item["id"], {"sudah_dibeli": False})
            st.rerun()
        else:
            _confirm_purchase(item)
    cols[1].markdown(f"~~{item['nama']}~~" if bought else item["nama"])
    cols[2].write(format_buy_qty(item.get("jumlah"), item.get("satuan"), item.get("kemasan")) if item.get("jumlah") else "—")
    cols[3].write(format_rupiah(item["estimasi_harga_rp"]))
    if cols[4].button("🗑️", key=f"sl_del_{item['id']}", type="tertiary", help="Hapus"):
        c.shopping_repo().delete(item["id"])
        st.rerun()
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
        if st.button(f"📦 Masukkan ke pantry ({len(bought)})", disabled=not bought, type="primary", width="stretch",
                     help="Item yang sudah dibeli dipindah ke pantry dan dihapus dari daftar."):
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

    for kategori in KATEGORI_VALID:
        group = [i for i in items if i["kategori"] == kategori]
        if not group:
            continue
        subtotal = sum(i["estimasi_harga_rp"] for i in group)
        st.markdown(f"#### {c.kategori_label(kategori)} · {format_rupiah(subtotal)}")
        for item in group:
            _render_item(item)
