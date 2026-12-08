"""Konfigurasi aplikasi: membaca variabel dari file .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"
PRICE_CSV_PATH = DATA_DIR / "harga_bahan.csv"
INGREDIENT_MAP_PATH = DATA_DIR / "ingredient_map.csv"

load_dotenv(BASE_DIR / ".env")


def _get(name: str, default: str = "") -> str:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip()


def _get_int(name: str, default: int) -> int:
    try:
        return int(_get(name, str(default)))
    except ValueError:
        return default


def _get_float(name: str, default: float) -> float:
    try:
        return float(_get(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    # LLM (Groq)
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    groq_fallback_model: str = "openai/gpt-oss-20b"
    llm_temperature: float = 0.4
    llm_reasoning_effort: str = "low"
    llm_max_tokens: int = 4096

    # Supabase — publishable key (sb_publishable_...); anon key lama tetap diterima sebagai cadangan
    supabase_url: str = ""
    supabase_key: str = ""

    # API eksternal
    # Firecrawl: OPSIONAL. Tanpa key -> mode keyless (dibatasi per IP per hari)
    firecrawl_api_key: str = ""
    firecrawl_base_url: str = "https://api.firecrawl.dev"
    firecrawl_max_lookups: int = 4

    # Lain-lain
    app_base_url: str = "http://localhost:8501"
    price_cache_days: int = 7
    http_timeout: int = 20
    expiry_warning_days: int = 3
    user_agent: str = "SmartKitchenAssistant/1.0 (aplikasi lokal; kontak: admin@localhost)"
    extra: dict = field(default_factory=dict)

    @property
    def supabase_ready(self) -> bool:
        return bool(self.supabase_url and self.supabase_key)

    @property
    def supabase_key_type(self) -> str:
        if self.supabase_key.startswith("sb_publishable_"):
            return "publishable"
        if self.supabase_key.startswith("sb_secret_"):
            return "secret"
        return "legacy anon" if self.supabase_key else "-"

    @property
    def groq_ready(self) -> bool:
        return bool(self.groq_api_key)

    @property
    def firecrawl_keyless(self) -> bool:
        return not self.firecrawl_api_key


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        groq_api_key=_get("GROQ_API_KEY"),
        groq_model=_get("GROQ_MODEL", "openai/gpt-oss-120b") or "openai/gpt-oss-120b",
        groq_fallback_model=_get("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b"),
        llm_temperature=_get_float("LLM_TEMPERATURE", 0.4),
        llm_reasoning_effort=_get("LLM_REASONING_EFFORT", "low"),
        llm_max_tokens=_get_int("LLM_MAX_TOKENS", 4096),
        supabase_url=_get("SUPABASE_URL").rstrip("/"),
        supabase_key=_get("SUPABASE_PUBLISHABLE_KEY") or _get("SUPABASE_ANON_KEY"),
        firecrawl_api_key=_get("FIRECRAWL_API_KEY"),
        firecrawl_base_url=_get("FIRECRAWL_BASE_URL", "https://api.firecrawl.dev").rstrip("/"),
        firecrawl_max_lookups=_get_int("FIRECRAWL_MAX_LOOKUPS", 4),
        app_base_url=_get("APP_BASE_URL", "http://localhost:8501").rstrip("/"),
        price_cache_days=_get_int("PRICE_CACHE_DAYS", 7),
        http_timeout=_get_int("HTTP_TIMEOUT", 20),
        expiry_warning_days=_get_int("EXPIRY_WARNING_DAYS", 3),
    )


def mask_secret(value: str) -> str:
    """Tampilkan sebagian kecil kunci rahasia untuk halaman Pengaturan."""
    if not value:
        return "(belum diisi)"
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}…{value[-4:]}"


# Kunci publik bawaan API USDA FoodData Central: tidak perlu daftar/menunggu email
USDA_DEMO_KEY = "DEMO_KEY"

# Konstanta domain yang dipakai di banyak modul
SATUAN_VALID = ("g", "ml", "pcs")
KATEGORI_VALID = ("protein", "sayur_buah", "karbohidrat", "bumbu_rempah", "pelengkap_saus")
KATEGORI_BAHAN_MASAK = ("protein", "sayur_buah", "karbohidrat")
KATEGORI_BUMBU = ("bumbu_rempah", "pelengkap_saus")
STATUS_BUMBU = ("ada", "hampir habis", "habis")
KATEGORI_LABEL = {
    "protein": "Protein",
    "sayur_buah": "Sayur & Buah",
    "karbohidrat": "Karbohidrat",
    "bumbu_rempah": "Bumbu & Rempah",
    "pelengkap_saus": "Pelengkap & Saus",
}
TINGKAT_KESULITAN = ("mudah", "sedang", "sulit")
MODE_BELANJA = "Boleh belanja"
MODE_PANTRY = "Hanya dari pantry"
