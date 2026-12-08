"""Halaman Lupa Password (kirim email reset, verifikasi kode, buat password baru)."""
from __future__ import annotations

import streamlit as st

from database.db import apply_session
from ui import components as c


def render() -> None:
    st.title("🔑 Lupa Password")
    service = c.auth_service()
    if service is None:
        return
    tab_kirim, tab_kode = st.tabs(["1. Kirim email reset", "2. Masukkan kode & password baru"])

    with tab_kirim:
        st.caption("Kami akan mengirim kode 6 digit dan tautan reset ke email Anda.")
        with st.form("form_kirim_reset"):
            email = st.text_input("Email terdaftar", key="reset_email_req")
            submitted = st.form_submit_button("Kirim email reset", type="primary")
        if submitted:
            with st.spinner("Mengirim email…"):
                result = service.send_reset_email(email)
            (st.success if result.ok else st.error)(result.message)
            if result.ok:
                st.info("Klik tautan di email, ATAU buka tab 2 dan masukkan kode 6 digit dari email.")

    with tab_kode:
        with st.form("form_kode_reset"):
            email = st.text_input("Email", key="reset_email_code")
            token = st.text_input("Kode 6 digit dari email", max_chars=10)
            new_password = st.text_input("Password baru (minimal 6 karakter)", type="password")
            confirm = st.text_input("Ulangi password baru", type="password")
            submitted = st.form_submit_button("Reset password", type="primary")
        if submitted:
            if new_password != confirm:
                st.error("Konfirmasi password tidak sama.")
                return
            with st.spinner("Memverifikasi kode…"):
                verified = service.verify_recovery(email=email, token=token)
            if not verified.ok:
                st.error(verified.message)
                return
            updated = service.update_password(new_password)
            if updated.ok:
                service.sign_out()
                c.flash("Password berhasil diganti. Silakan login dengan password baru.")
                st.rerun()
            else:
                st.error(updated.message)
    c.page_link("login", "Kembali ke Login", "🔐")


def render_new_password() -> None:
    """Dipakai setelah pengguna membuka tautan reset dari email (token_hash sudah diverifikasi)."""
    st.title("🔑 Buat Password Baru")
    service = c.auth_service()
    if service is None:
        return
    user = c.current_user()
    st.caption(f"Akun: {user.get('email', '-')}")
    with st.form("form_password_baru"):
        new_password = st.text_input("Password baru (minimal 6 karakter)", type="password")
        confirm = st.text_input("Ulangi password baru", type="password")
        submitted = st.form_submit_button("Simpan password baru", type="primary")
    if submitted:
        if new_password != confirm:
            st.error("Konfirmasi password tidak sama.")
            return
        apply_session(c.get_client(), user.get("access_token"), user.get("refresh_token"))
        result = service.update_password(new_password)
        if result.ok:
            c.logout()
            c.flash("Password berhasil diganti. Silakan login dengan password baru.")
            st.rerun()
        else:
            st.error(result.message)
    if st.button("Batal"):
        c.logout()
        st.rerun()
