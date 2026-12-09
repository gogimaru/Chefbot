"""Smart Kitchen Assistant — aplikasi Streamlit (jalankan: streamlit run app.py)."""
from __future__ import annotations

import logging

import streamlit as st

st.set_page_config(page_title="Smart Kitchen Assistant", page_icon="🍳", layout="wide")

from services.auth import AuthService  # noqa: E402
from ui import chat_panel  # noqa: E402
from ui import components as c  # noqa: E402
from ui.pages import (  # noqa: E402
    daftar,
    generate_resep,
    login,
    lupa_password,
    pantry,
    profil,
    riwayat,
    shopping_list,
)

APP_PATHS = ("profil", "generate", "pantry", "shopping-list", "riwayat")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def _handle_recovery_link() -> None:
    """Tautan reset password dari email: http://localhost:8501/?token_hash=...&type=recovery"""
    params = st.query_params
    token_hash = params.get("token_hash")
    if not token_hash or params.get("type") != "recovery":
        return
    client = c.get_client()
    if client is None:
        return
    result = AuthService(client).verify_recovery(token_hash=token_hash)
    st.query_params.clear()
    if result.ok:
        c.login_user(result)
        st.session_state.recovery_mode = True
    else:
        c.flash(result.message, "error")


def main() -> None:
    c.init_session()
    c.restore_session()  # setelah refresh: tetap login & kembali ke halaman yang sama
    c.persist_widget_keys()
    _handle_recovery_link()

    if st.session_state.get("recovery_mode"):
        pages = {"reset": st.Page(lupa_password.render_new_password, title="Buat Password Baru", icon="🔑",
                                  url_path="reset-password", default=True)}
        navigation = st.navigation(list(pages.values()))
    elif c.is_logged_in():
        pages = {
            "profil": st.Page(profil.render, title="Profil", icon="👤", url_path="profil"),
            "generate": st.Page(generate_resep.render, title="Generate Resep", icon="🍳", url_path="generate", default=True),
            "pantry": st.Page(pantry.render, title="Pantry", icon="🥫", url_path="pantry"),
            "shopping": st.Page(shopping_list.render, title="Shopping List", icon="🛒", url_path="shopping-list"),
            "riwayat": st.Page(riwayat.render, title="Riwayat Resep", icon="📚", url_path="riwayat"),
        }
        # Asisten Dapur tidak di sidebar: tombol bulat melayang di kanan bawah (ui/chat_panel.py)
        navigation = st.navigation(list(pages.values()))
    else:
        pages = {
            "login": st.Page(login.render, title="Login", icon="🔐", url_path="login", default=True),
            "daftar": st.Page(daftar.render, title="Daftar", icon="📝", url_path="daftar"),
            "lupa": st.Page(lupa_password.render, title="Lupa Password", icon="🔑", url_path="lupa-password"),
        }
        # alamat menu (mis. /pantry) yang dibuka sebelum login menampilkan form login di alamat itu,
        # sehingga setelah login pengguna langsung berada di menu tersebut
        hidden = [st.Page(login.render, title="Login", icon="🔐", url_path=path, visibility="hidden")
                  for path in APP_PATHS]
        navigation = st.navigation([*pages.values(), *hidden])

    st.session_state["_pages"] = pages

    c.inject_css()
    c.apply_cookie()
    c.load_latest_generated()  # hasil Generate Resep terakhir (juga yang belum dikonfirmasi) dari database
    c.show_flash()
    if c.is_logged_in() and navigation.title != "Generate Resep":
        c.needs_pantry_check()  # pantry bisa berubah di halaman lain -> resep aktif dicek ulang saat dibuka
    try:
        navigation.run()
        if c.is_logged_in() and not st.session_state.get("recovery_mode"):
            chat_panel.render()  # tombol chat melayang + panel kanan, di semua halaman
    finally:
        c.remember_state()


main()
