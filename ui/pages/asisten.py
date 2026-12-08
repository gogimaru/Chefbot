"""Halaman Asisten Dapur: chatbot yang menjalankan perintah (shopping list, pantry, profil, resep)."""
from __future__ import annotations

import logging

import streamlit as st

from agents.chat_agent import cancel_action, confirm_action, load_chat, reset_chat, run_chat
from tools.kitchen_actions import ChatContext
from ui import components as c

logger = logging.getLogger(__name__)

EXAMPLES = [
    "Apa saja isi shopping list saya?",
    "Remove the onion from shopping list",
    "Tambah 1 kg ayam dan 10 butir telur ke shopping list",
    "Bahan apa di pantry yang hampir kedaluwarsa?",
    "Buatkan resep makan malam 2 porsi, budget 40 ribu, maksimal 30 menit",
    "Ganti bawang merah di resep dengan yang lebih murah",
]


def _set_result(result: dict) -> None:
    st.session_state.gen_result = result
    st.session_state.gen_flags = {}
    st.session_state.chat_recipe_changed = True


def _context(status=None) -> ChatContext:
    return ChatContext(
        client=c.authed_client(),
        user_id=c.current_user()["user_id"],
        get_result=lambda: st.session_state.get("gen_result"),
        set_result=_set_result,
        progress=(lambda message: status.write(f"⏳ {message}")) if status is not None else None,
        pending=st.session_state.setdefault("chat_pending", []),
        storage=st.session_state.setdefault("chat_storage", {}),
    )


def _add(role: str, content: str, tools: list[str] | None = None) -> None:
    st.session_state.chat_display.append({"role": role, "content": content, "tools": tools or []})


def _apply_decision(result: dict) -> None:
    """Hasil tombol Ya/Batal: graph agent dilanjutkan (interrupt di-resume); riwayatnya tersimpan di checkpoint."""
    _add("assistant", result["reply"])


def _render_pending() -> None:
    pending = st.session_state.get("chat_pending") or []
    if not pending:
        return
    with st.container(border=True):
        st.markdown("**⚠️ Menunggu konfirmasi**")
        for action in list(pending):
            cols = st.columns([5, 1, 1])
            cols[0].write(action["ringkasan"])
            if cols[1].button("✅ Ya", key=f"cf_yes_{action['id']}", type="primary"):
                _apply_decision(confirm_action(_context(), action["id"]))
                st.rerun()
            if cols[2].button("✖️ Batal", key=f"cf_no_{action['id']}"):
                _apply_decision(cancel_action(_context(), action["id"]))
                st.rerun()
        if len(pending) > 1:
            cols = st.columns(2)
            if cols[0].button("✅ Ya, jalankan semua", key="cf_yes_all"):
                _apply_decision(confirm_action(_context()))
                st.rerun()
            if cols[1].button("✖️ Batalkan semua", key="cf_no_all"):
                _apply_decision(cancel_action(_context()))
                st.rerun()


def _process(prompt: str) -> None:
    _add("user", prompt)
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        status = st.status("Asisten sedang memproses…", expanded=False)
        answer = st.empty()  # jawaban muncul kata per kata di sini (stream_mode="messages")
        try:
            result = run_chat(prompt, _context(status),
                              on_event=lambda label: status.write(f"🔧 {label}"),
                              on_token=lambda text: answer.markdown(text + " ▌"))
            status.update(label="Selesai", state="complete")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Chat gagal")
            status.update(label="Gagal", state="error")
            result = {"reply": f"Maaf, terjadi kesalahan: {exc}", "mode": "error", "tools": []}
        answer.markdown(result["reply"])
    _add("assistant", result["reply"], result.get("tools"))
    st.rerun()


def render() -> None:
    c.require_login()
    st.session_state.setdefault("chat_display", [])
    st.session_state.setdefault("chat_pending", [])
    storage = st.session_state.setdefault("chat_storage", {})
    if not storage.get("loaded"):  # sekali per sesi: ambil riwayat & konfirmasi tertunda dari checkpoint
        try:
            st.session_state.chat_display = load_chat(_context())
        except Exception as exc:  # noqa: BLE001
            logger.exception("Gagal memuat riwayat chat")
            st.warning(f"Riwayat chat tidak bisa dimuat: {exc}")
            storage["loaded"] = True

    head = st.columns([4, 1])
    head[0].title("🤖 Asisten Dapur")
    if head[1].button("🧹 Hapus percakapan"):
        reset_chat(_context())
        st.session_state.chat_display = []
        st.rerun()
    
    if storage.get("persistent") is False:
        st.info("Riwayat chat hanya tersimpan selama aplikasi berjalan. Agar tetap tersimpan setelah aplikasi "
                "ditutup, jalankan ulang `database/schema.sql` di Supabase (SQL Editor), lalu login ulang.")

    if not st.session_state.chat_display:
        st.markdown("**Contoh perintah:**")
        cols = st.columns(2)
        for idx, example in enumerate(EXAMPLES):
            if cols[idx % 2].button(example, key=f"ex_{idx}"):
                st.session_state.chat_prefill = example
                st.rerun()

    for message in st.session_state.chat_display:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
            if message.get("tools"):
                st.caption("🔧 " + ", ".join(dict.fromkeys(message["tools"])))

    if st.session_state.pop("chat_recipe_changed", False):
        c.page_link("generate", "Lihat detail resep di Generate Resep", "🍳")

    _render_pending()

    prompt = st.chat_input("Input perintah")
    prompt = prompt or st.session_state.pop("chat_prefill", None)
    if prompt:
        _process(prompt)
