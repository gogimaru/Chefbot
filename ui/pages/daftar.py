"""Halaman Daftar akun baru."""
from __future__ import annotations

import streamlit as st

from ui import components as c


def render() -> None:
    st.title("📝 Daftar Akun")
    st.caption("Buat akun gratis. Data pantry, resep, dan belanja Anda hanya bisa dilihat oleh Anda.")
    service = c.auth_service()
    if service is None:
        return
    with st.form("form_daftar"):
        email = st.text_input("Email", placeholder="nama@email.com")
        password = st.text_input("Password (minimal 6 karakter)", type="password")
        confirm = st.text_input("Ulangi password", type="password")
        submitted = st.form_submit_button("Daftar", type="primary")
    if submitted:
        if password != confirm:
            st.error("Konfirmasi password tidak sama.")
            return
        with st.spinner("Membuat akun…"):
            result = service.sign_up(email, password)
        if result.ok:
            c.login_user(result)
            c.flash("Akun berhasil dibuat. Lengkapi profil (alergi & keterbatasan memasak) di menu Profil.")
            st.rerun()
        else:
            st.error(result.message)
    c.page_link("login", "Sudah punya akun? Login", "🔐")
