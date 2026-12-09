"""Halaman Login."""
from __future__ import annotations

import streamlit as st

from ui import components as c


def render() -> None:
    st.title("🔐 Login")
    st.caption("Masuk untuk mengakses resep, pantry, dan shopping list Anda.")
    service = c.auth_service()
    if service is None:
        st.info("Isi SUPABASE_URL dan SUPABASE_PUBLISHABLE_KEY di file .env, lalu jalankan ulang aplikasi.")
        return
    with st.form("form_login"):
        email = st.text_input("Email", placeholder="nama@email.com")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Masuk", type="primary")
    if submitted:
        with st.spinner("Memeriksa akun…"):
            result = service.sign_in(email, password)
        if result.ok:
            c.login_user(result)
            c.flash(f"Selamat datang, {result.email}!")
            st.rerun()
        else:
            st.error(result.message)
    cols = st.columns(2)
    with cols[0]:
        c.page_link("daftar", "Belum punya akun? Daftar", "📝")
    with cols[1]:
        c.page_link("lupa", "Lupa password?", "🔑")
