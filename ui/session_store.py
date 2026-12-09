"""Sesi login yang bertahan saat halaman di-refresh.

Refresh browser = sesi Streamlit baru (st.session_state kosong). Supaya pengguna tidak perlu login lagi,
browser menyimpan cookie berisi ID acak saja — BUKAN token Supabase. Client Supabase (berisi token) tetap
di memori server ini dan dicari lewat ID tersebut. Akibatnya:
- token tidak pernah sampai ke browser;
- satu login = satu client, jadi refresh token tidak dipakai ganda;
- saat server Streamlit dimatikan, semua sesi hilang dan pengguna login lagi.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import streamlit as st

COOKIE_NAME = "sk_sesi"
MAX_AGE_SECONDS = 30 * 24 * 3600  # 30 hari sejak terakhir dipakai


@dataclass
class StoredSession:
    client: Any
    auth: dict
    state: dict = field(default_factory=dict)
    last_seen: float = field(default_factory=time.time)


class SessionStore:
    def __init__(self) -> None:
        self._items: dict[str, StoredSession] = {}
        self._lock = threading.Lock()

    def create(self, client: Any, auth: dict) -> str:
        sid = secrets.token_urlsafe(32)
        with self._lock:
            self._purge()
            self._items[sid] = StoredSession(client=client, auth=auth)
        return sid

    def get(self, sid: str | None) -> StoredSession | None:
        if not sid:
            return None
        with self._lock:
            item = self._items.get(sid)
            if item is None:
                return None
            if time.time() - item.last_seen > MAX_AGE_SECONDS:
                del self._items[sid]
                return None
            item.last_seen = time.time()
            return item

    def save_state(self, sid: str | None, state: dict) -> None:
        if not sid:
            return
        with self._lock:
            item = self._items.get(sid)
            if item is not None:
                item.state = state
                item.last_seen = time.time()

    def drop(self, sid: str | None) -> None:
        if sid:
            with self._lock:
                self._items.pop(sid, None)

    def _purge(self) -> None:
        now = time.time()
        for sid in [s for s, item in self._items.items() if now - item.last_seen > MAX_AGE_SECONDS]:
            del self._items[sid]


@st.cache_resource(show_spinner=False)
def get_store() -> SessionStore:
    """Satu penyimpanan untuk seluruh proses server (isi tiap entri tetap milik satu pengguna)."""
    return SessionStore()


def cookie_script(sid: str | None) -> str:
    """JavaScript untuk menyimpan (sid) atau menghapus (None) cookie sesi di browser."""
    if sid:
        value, max_age = sid, MAX_AGE_SECONDS
    else:
        value, max_age = "", 0
    return (f"<script>document.cookie = '{COOKIE_NAME}={value}; path=/; max-age={max_age}; SameSite=Strict';"
            "</script>")
