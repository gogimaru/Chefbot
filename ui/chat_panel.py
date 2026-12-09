"""Asisten Dapur sebagai tombol bulat melayang di kanan bawah. Diklik -> panel chat menutupi sisi kanan layar.

Panel dijalankan sebagai st.fragment: mengetik/menekan tombol di panel hanya menjalankan ulang panel, bukan
seluruh halaman. Setelah asisten memakai tool (data bisa berubah), seluruh halaman dijalankan ulang agar
halaman di belakang panel ikut menampilkan data terbaru.
"""
from __future__ import annotations

import logging

import streamlit as st

from agents.chat_agent import cancel_action, confirm_action, load_chat, reset_chat, run_chat
from tools.kitchen_actions import ChatContext
from ui import components as c

logger = logging.getLogger(__name__)

EXAMPLES = [
    "Apa saja isi shopping list saya?",
    "Berapa kalori resep tadi?",
    "Bahan apa di pantry yang hampir kedaluwarsa?",
    "Buatkan resep makan malam 2 porsi, maksimal 30 menit",
]

PANEL_WIDTH = 440  # px


def _css() -> str:
    dark = (getattr(st.context.theme, "type", None) or "light") == "dark"
    bg, border, shadow = ("#0e1117", "rgba(250,250,250,.12)", "rgba(0,0,0,.55)") if dark else \
        ("#ffffff", "rgba(49,51,63,.14)", "rgba(0,0,0,.14)")
    return f"""<style>
.st-key-chat_fab {{position: fixed; right: 28px; bottom: 28px; z-index: 1000001; width: auto !important;}}
.st-key-chat_fab button {{width: 60px; height: 60px; min-height: 60px; border-radius: 50%; padding: 0;
  box-shadow: 0 6px 18px {shadow};}}
.st-key-chat_fab button p {{font-size: 26px; line-height: 1;}}
.st-key-chat_panel {{position: fixed; top: 0; right: 0; bottom: 0; width: min({PANEL_WIDTH}px, 100vw);
  z-index: 1000000; background: {bg}; border-left: 1px solid {border}; box-shadow: -10px 0 28px {shadow};
  padding: 14px 16px 12px; flex-wrap: nowrap; overflow: hidden;}}
.st-key-chat_panel > div:has(> .st-key-chat_msgs) {{flex: 1 1 auto !important; min-height: 0 !important;
  height: auto !important;}}
.st-key-chat_msgs {{height: 100% !important; max-height: none !important;}}
.st-key-chat_head {{flex-wrap: nowrap;}}
.st-key-chat_head > div:first-child {{flex: 1 1 auto;}}
.st-key-chat_head h3 {{padding: 0; margin: 0; font-size: 1.35rem;}}
</style>"""


class ActiveRecipe:
    """Resep aktif untuk satu giliran chat.

    Tool chatbot dijalankan LangGraph di thread lain, yang TIDAK bisa membaca/menulis st.session_state
    (hasilnya kosong & perubahan hilang). Jadi tool memakai salinan biasa ini; setelah giliran selesai,
    apply() (di thread utama Streamlit) menyimpan perubahannya ke sesi dan database.
    """

    def __init__(self, check_pantry: bool = True) -> None:
        if check_pantry:
            c.ensure_fresh_generated()  # resep belum dikonfirmasi mengikuti isi pantry terbaru
        self.result = st.session_state.get("gen_result")
        self.flags = dict(st.session_state.get("gen_flags") or {})
        self.mode: str | None = None  # "baru" | "perbarui" | ("buka", record_id)
        self.flags_changed = False

    def get_result(self) -> dict | None:
        return self.result

    def get_flags(self) -> dict:
        return self.flags

    def set_result(self, result: dict, flags: dict | None = None, same_recipe: bool = False,
                   record_id: str | None = None) -> None:
        self.result, self.flags = result, dict(flags or {})
        if record_id:
            self.mode = ("buka", record_id)
        elif not same_recipe:
            self.mode = "baru"
        elif self.mode is None:
            self.mode = "perbarui"  # ganti bahan pada resep aktif; "baru"/"buka" lalu ganti bahan tetap begitu

    def set_flags(self, flags: dict) -> None:
        self.flags, self.flags_changed = dict(flags), True

    def apply(self) -> None:
        if self.mode is not None:
            if isinstance(self.mode, tuple):
                c.set_generated(self.result, flags=self.flags, record_id=self.mode[1])
            else:
                c.set_generated(self.result, flags=self.flags, same_recipe=self.mode == "perbarui")
            st.session_state.chat_recipe_changed = True
        elif self.flags_changed:
            c.save_generated_flags(self.flags)


def _context(active: ActiveRecipe | None = None, status=None) -> ChatContext:
    active = active or ActiveRecipe(check_pantry=False)
    return ChatContext(
        client=c.authed_client(),
        user_id=c.current_user()["user_id"],
        get_result=active.get_result,
        set_result=active.set_result,
        get_flags=active.get_flags,
        set_flags=active.set_flags,
        progress=(lambda message: status.write(f"⏳ {message}")) if status is not None else None,
        pending=st.session_state.setdefault("chat_pending", []),
        storage=st.session_state.setdefault("chat_storage", {}),
    )


def _add(role: str, content: str, tools: list[str] | None = None) -> None:
    st.session_state.chat_display.append({"role": role, "content": content, "tools": tools or []})


def _open() -> None:
    st.session_state.chat_open = True


def _close() -> None:
    st.session_state.chat_open = False


def _clear() -> None:
    reset_chat(_context())
    st.session_state.chat_display = []


def _prefill(text: str) -> None:
    st.session_state.chat_prefill = text


def _decide(confirm: bool, action_id: str | None) -> None:
    """Tombol Ya/Batal: graph agent dilanjutkan (interrupt di-resume)."""
    active = ActiveRecipe(check_pantry=False)  # rencana aksi dibuat dari resep aktif saat itu
    try:
        result = (confirm_action if confirm else cancel_action)(_context(active), action_id)
    finally:
        active.apply()
    _add("assistant", result["reply"])
    st.session_state.chat_data_changed = True
    c.needs_pantry_check()


def _load_history() -> None:
    st.session_state.setdefault("chat_display", [])
    st.session_state.setdefault("chat_pending", [])
    storage = st.session_state.setdefault("chat_storage", {})
    if storage.get("loaded"):
        return
    try:  # sekali per sesi: ambil riwayat & konfirmasi tertunda dari checkpoint
        st.session_state.chat_display = load_chat(_context())
    except Exception as exc:  # noqa: BLE001
        logger.exception("Gagal memuat riwayat chat")
        st.warning(f"Riwayat chat tidak bisa dimuat: {exc}")
        storage["loaded"] = True


def _render_pending() -> None:
    pending = st.session_state.get("chat_pending") or []
    if not pending:
        return
    with st.container(border=True):
        st.markdown("**⚠️ Menunggu konfirmasi**")
        for action in list(pending):
            st.write(action["ringkasan"])
            yes, no = st.columns(2)
            yes.button("✅ Ya", key=f"cf_yes_{action['id']}", type="primary", width="stretch",
                       on_click=_decide, args=(True, action["id"]))
            no.button("✖️ Batal", key=f"cf_no_{action['id']}", width="stretch",
                      on_click=_decide, args=(False, action["id"]))
        if len(pending) > 1:
            yes, no = st.columns(2)
            yes.button("✅ Ya, semua", key="cf_yes_all", width="stretch", on_click=_decide, args=(True, None))
            no.button("✖️ Batalkan semua", key="cf_no_all", width="stretch", on_click=_decide, args=(False, None))


def _process(prompt: str) -> dict:
    _add("user", prompt)
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        status = st.status("Asisten sedang memproses…", expanded=False)
        answer = st.empty()  # jawaban muncul kata per kata di sini (stream_mode="messages")
        active = ActiveRecipe()
        try:
            result = run_chat(prompt, _context(active, status),
                              on_event=lambda label: status.write(f"🔧 {label}"),
                              on_token=lambda text: answer.markdown(text + " ▌"))
            status.update(label="Selesai", state="complete")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Chat gagal")
            status.update(label="Gagal", state="error")
            result = {"reply": f"Maaf, terjadi kesalahan: {exc}", "mode": "error", "tools": []}
        finally:
            active.apply()  # perubahan resep aktif dari tool -> sesi & database (thread utama)
        answer.markdown(result["reply"])
    _add("assistant", result["reply"], result.get("tools"))
    if result.get("tools"):
        c.needs_pantry_check()  # tool bisa mengubah pantry
    return result


@st.fragment
def render() -> None:
    """Dipanggil app.py di setiap halaman (setelah login)."""
    c.remember_state()  # panel terbuka/tertutup ikut diingat saat halaman di-refresh
    st.html(_css())
    if not st.session_state.get("chat_open"):
        with st.container(key="chat_fab"):
            st.button("💬", key="chat_fab_btn", type="primary", help="Asisten Dapur", on_click=_open)
        return

    _load_history()
    if st.session_state.pop("chat_data_changed", False):  # setelah Ya/Batal: halaman di belakang ikut diperbarui
        st.rerun()
    with st.container(key="chat_panel"):
        with st.container(key="chat_head", horizontal=True, vertical_alignment="center"):
            st.markdown("### 🤖 Asisten Dapur")
            st.button("🧹", key="chat_clear", type="tertiary", help="Hapus percakapan", on_click=_clear)
            st.button("✕", key="chat_close", type="tertiary", help="Tutup", on_click=_close)

        messages = st.container(height=520, key="chat_msgs", autoscroll=True)
        with messages:
            if st.session_state.get("chat_storage", {}).get("persistent") is False:
                st.caption("Riwayat chat hanya tersimpan selama aplikasi berjalan (jalankan ulang "
                           "database/schema.sql agar permanen).")
            if not st.session_state.chat_display:
                for idx, example in enumerate(EXAMPLES):
                    st.button(example, key=f"ex_{idx}", width="stretch", on_click=_prefill, args=(example,))
            for message in st.session_state.chat_display:
                with st.chat_message(message["role"]):
                    st.markdown(message["content"])
                    if message.get("tools"):
                        st.caption("🔧 " + ", ".join(dict.fromkeys(message["tools"])))
            if st.session_state.pop("chat_recipe_changed", False):
                c.page_link("generate", "Lihat di Generate Resep", "🍳")
            _render_pending()

        prompt = st.chat_input("Input perintah", key="chat_prompt")
        prompt = prompt or st.session_state.pop("chat_prefill", None)
        if prompt:
            with messages:
                result = _process(prompt)
            # tool dipakai -> data mungkin berubah: jalankan ulang seluruh halaman; selain itu cukup panel ini
            st.rerun(scope="app" if result.get("tools") else "fragment")
