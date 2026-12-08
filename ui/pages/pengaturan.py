"""Halaman Pengaturan: cek status koneksi API & database, info konfigurasi, cache."""
from __future__ import annotations

import time
from typing import Callable

import pandas as pd
import streamlit as st

from database.db import check_database
from database.repositories import PriceCacheRepository
from services.api_clients import TheMealDBClient, USDAClient, WgerClient
from services.firecrawl_client import FirecrawlClient
from services.llm import ping_model
from ui import components as c
from utils.units import format_qty, format_rupiah
from utils.config import get_settings, mask_secret


def _timed(check: Callable[[], tuple[bool, str]]) -> tuple[bool, str, int]:
    start = time.perf_counter()
    try:
        ok, message = check()
    except Exception as exc:  # noqa: BLE001
        ok, message = False, str(exc)[:200]
    return ok, message, int((time.perf_counter() - start) * 1000)


def _check_groq(model: str) -> Callable[[], tuple[bool, str]]:
    def check() -> tuple[bool, str]:
        settings = get_settings()
        if not settings.groq_ready:
            return False, "GROQ_API_KEY belum diisi"
        if not model:
            return False, "Tidak diisi (tanpa model cadangan)"
        reply = ping_model(model)
        return bool(reply), f"OK — {model} menjawab: {reply[:40]}"

    return check


FALLBACK_TABLE = [
    {"Tool": "recipe_generator", "Rantai fallback": "TheMealDB → web search (Firecrawl) → LLM utama → LLM cadangan → resep TheMealDB"},
    {"Tool": "nutritionist", "Rantai fallback": "USDA (DEMO_KEY) → wger → web search + LLM → estimasi LLM → data lokal"},
    {"Tool": "budget_planner", "Rantai fallback": "harga beli Anda → CSV → price_cache → web search Firecrawl + LLM → estimasi LLM → estimasi kasar lokal"},
    {"Tool": "pantry (kategori)", "Rantai fallback": "kamus lokal → LLM → aturan kata kunci"},
    {"Tool": "food_safety", "Rantai fallback": "LLM → aturan lokal (alergen, risiko, cara simpan)"},
]


def render() -> None:
    c.require_login()
    st.title("⚙️ Pengaturan")
    settings = get_settings()

    st.markdown("#### 🔧 Konfigurasi (.env)")
    config_rows = [
        {"Variabel": "GROQ_API_KEY (wajib)", "Nilai": mask_secret(settings.groq_api_key)},
        {"Variabel": "GROQ_MODEL", "Nilai": settings.groq_model},
        {"Variabel": "GROQ_FALLBACK_MODEL", "Nilai": settings.groq_fallback_model or "(tidak ada)"},
        {"Variabel": "LLM_REASONING_EFFORT", "Nilai": settings.llm_reasoning_effort or "-"},
        {"Variabel": "SUPABASE_URL (wajib)", "Nilai": settings.supabase_url or "(belum diisi)"},
        {"Variabel": "SUPABASE_PUBLISHABLE_KEY (wajib)",
         "Nilai": f"{mask_secret(settings.supabase_key)} — jenis: {settings.supabase_key_type}"},
        {"Variabel": "FIRECRAWL_API_KEY (opsional)", "Nilai": FirecrawlClient().mode},
        {"Variabel": "FIRECRAWL_MAX_LOOKUPS", "Nilai": str(settings.firecrawl_max_lookups)},
        {"Variabel": "USDA FoodData Central", "Nilai": "DEMO_KEY publik bawaan (tanpa daftar)"},
        {"Variabel": "wger, TheMealDB", "Nilai": "tanpa API key"},
        {"Variabel": "PRICE_CACHE_DAYS", "Nilai": f"{settings.price_cache_days} hari"},
    ]
    st.dataframe(pd.DataFrame(config_rows), hide_index=True)

    st.markdown("#### 🌐 Status koneksi")
    if st.button("🔍 Cek semua koneksi", type="primary"):
        client = c.authed_client()
        checks = [
            ("Supabase Database (+RLS)", lambda: check_database(client)),
            ("Supabase Auth (sesi)", lambda: (client.auth.get_session() is not None, "Sesi login aktif")),
            ("Groq LLM (utama)", _check_groq(settings.groq_model)),
            ("Groq LLM (cadangan)", _check_groq(settings.groq_fallback_model)),
            ("Firecrawl (web search)", lambda: FirecrawlClient().ping()),
            ("USDA FoodData Central", lambda: USDAClient().ping()),
            ("wger (nutrisi cadangan)", lambda: WgerClient().ping()),
            ("TheMealDB", lambda: TheMealDBClient().ping()),
        ]
        rows = []
        progress = st.progress(0.0, text="Memeriksa…")
        for idx, (name, check) in enumerate(checks, start=1):
            ok, message, ms = _timed(check)
            rows.append({"Layanan": name, "Status": "✅ OK" if ok else "❌ Gagal", "Keterangan": message, "Waktu": f"{ms} ms"})
            progress.progress(idx / len(checks), text=f"Memeriksa {name}…")
        progress.empty()
        st.session_state.settings_checks = rows
    if st.session_state.get("settings_checks"):
        st.dataframe(pd.DataFrame(st.session_state.settings_checks), hide_index=True)
        st.caption("Semua layanan punya fallback: aplikasi tetap berjalan bila salah satu API gagal.")

    st.markdown("#### 🛟 Rantai fallback")
    st.dataframe(pd.DataFrame(FALLBACK_TABLE), hide_index=True)

    st.markdown("#### 🗄️ Cache harga Firecrawl (price_cache, bersama)")
    try:
        cache_repo = PriceCacheRepository(c.authed_client())
        cached = cache_repo.list_all()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Tidak bisa membaca price_cache: {exc}")
        cached = []
    if cached:
        st.dataframe(pd.DataFrame([{
            "Bahan": r.get("nama_tampil") or r["nama_bahan"], "Harga": format_rupiah(r["harga_rp"]),
            "Per": format_qty(r["jumlah_per_satuan_harga"], r["satuan"]), "Berlaku sampai": str(r["expires_at"])[:16],
            "URL": r.get("url_sumber") or "-",
        } for r in cached]), hide_index=True)
    else:
        st.caption("Cache masih kosong.")
    col1, col2 = st.columns(2)
    if col1.button("🧹 Hapus cache harga yang kedaluwarsa"):
        try:
            PriceCacheRepository(c.authed_client()).purge_expired()
            c.flash("Cache kedaluwarsa dibersihkan.", "info")
            st.rerun()
        except Exception as exc:  # noqa: BLE001
            st.error(f"Gagal: {exc}")
    if col2.button("🧹 Hapus cache nutrisi lokal"):
        USDAClient._cache.clear()
        WgerClient._cache.clear()
        c.flash("Cache nutrisi lokal (USDA & wger) dihapus.", "info")
        st.rerun()
