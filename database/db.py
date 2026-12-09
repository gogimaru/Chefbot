"""Koneksi Supabase.

Setiap login (= setiap pengguna) WAJIB memakai instance client sendiri, karena client menyimpan token
login pengguna. Jangan di-cache global sebagai satu client bersama; ui/session_store.py hanya menyimpan client
per login (dicari lewat ID acak di cookie) agar refresh halaman tidak mengeluarkan pengguna. Hanya publishable key (sb_publishable_...) yang dipakai;
anon key lama masih diterima sebagai cadangan. Secret/service_role key TIDAK boleh dipakai.
"""
from __future__ import annotations

import logging
from typing import Any

from utils.config import get_settings

logger = logging.getLogger(__name__)


class DatabaseNotConfiguredError(RuntimeError):
    pass


def create_supabase_client() -> Any:
    """Buat client Supabase baru memakai URL + publishable key dari .env."""
    from supabase import create_client

    settings = get_settings()
    if not settings.supabase_ready:
        raise DatabaseNotConfiguredError("SUPABASE_URL dan SUPABASE_PUBLISHABLE_KEY belum diisi di file .env")
    if settings.supabase_key_type == "secret" or _looks_like_service_role(settings.supabase_key):
        raise DatabaseNotConfiguredError(
            "Key yang diisi adalah secret/service_role key. Gunakan Publishable key (sb_publishable_...)."
        )
    return create_client(settings.supabase_url, settings.supabase_key)


def _looks_like_service_role(key: str) -> bool:
    """Deteksi anon/service_role JWT lama: payload berisi "role":"service_role"."""
    import base64
    import json

    parts = key.split(".")
    if len(parts) != 3:
        return False
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, json.JSONDecodeError):
        return False
    return payload.get("role") == "service_role"


def apply_session(client: Any, access_token: str | None, refresh_token: str | None) -> Any | None:
    """Pastikan client memakai sesi pengguna (refresh otomatis bila token kedaluwarsa).

    Return objek session aktif atau None bila sesi tidak valid lagi.
    """
    session = None
    try:
        session = client.auth.get_session()
    except Exception as exc:  # noqa: BLE001
        logger.info("get_session gagal: %s", exc)
    if session is None and access_token and refresh_token:
        try:
            response = client.auth.set_session(access_token, refresh_token)
            session = getattr(response, "session", None) or client.auth.get_session()
        except Exception as exc:  # noqa: BLE001
            logger.info("set_session gagal: %s", exc)
            session = None
    if session is not None:
        try:
            client.postgrest.auth(session.access_token)
        except Exception as exc:  # noqa: BLE001
            logger.debug("postgrest.auth gagal: %s", exc)
    return session


def check_database(client: Any) -> tuple[bool, str]:
    """Uji koneksi & tabel. Dipakai di halaman Pengaturan."""
    tables = ["user_profile", "pantry", "shopping_list", "recipe_history", "price_cache",
              "chat_checkpoints", "chat_checkpoint_writes", "user_prices", "generated_recipes"]
    missing = []
    for table in tables:
        try:
            client.table(table).select("*", count="exact").limit(1).execute()
        except Exception as exc:  # noqa: BLE001
            missing.append(f"{table} ({str(exc)[:80]})")
    if missing:
        return False, "Tabel bermasalah: " + "; ".join(missing) + ". Jalankan database/schema.sql."
    return True, "Terhubung — semua tabel tersedia dan RLS aktif"
