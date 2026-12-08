"""Autentikasi Supabase Auth (email + password): daftar, login, logout, lupa password.

Lupa password memakai OTP/token_hash agar bisa diselesaikan di aplikasi Streamlit lokal
(lihat README untuk template email "Reset Password").
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from utils.config import get_settings

logger = logging.getLogger(__name__)

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass
class AuthResult:
    ok: bool
    message: str
    user_id: str | None = None
    email: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None


_ERROR_TRANSLATIONS = [
    ("invalid login credentials", "Email atau password salah."),
    ("email not confirmed", "Email belum dikonfirmasi. Matikan 'Confirm email' di Supabase (lihat README)."),
    ("user already registered", "Email sudah terdaftar. Silakan login."),
    ("already been registered", "Email sudah terdaftar. Silakan login."),
    ("password should be at least", "Password minimal 6 karakter."),
    ("weak password", "Password terlalu lemah. Gunakan minimal 6 karakter kombinasi huruf & angka."),
    ("rate limit", "Terlalu banyak percobaan. Tunggu beberapa menit lalu coba lagi."),
    ("security purposes", "Demi keamanan, tunggu sekitar 1 menit sebelum mencoba lagi."),
    ("token has expired or is invalid", "Kode/tautan reset tidak valid atau sudah kedaluwarsa."),
    ("otp_expired", "Kode/tautan reset sudah kedaluwarsa. Minta ulang."),
    ("same password", "Password baru harus berbeda dari password lama."),
    ("signups not allowed", "Pendaftaran dinonaktifkan di pengaturan Supabase."),
    ("unable to validate email", "Format email tidak valid."),
]


def translate_error(exc: Exception | str) -> str:
    message = str(exc)
    lower = message.lower()
    for needle, translated in _ERROR_TRANSLATIONS:
        if needle in lower:
            return translated
    if "connect" in lower or "timeout" in lower or "name or service" in lower:
        return "Tidak bisa terhubung ke Supabase. Periksa koneksi internet & SUPABASE_URL."
    return f"Terjadi kesalahan: {message[:200]}"


def _result_from_response(response: Any, success_message: str) -> AuthResult:
    session = getattr(response, "session", None)
    user = getattr(response, "user", None) or getattr(session, "user", None)
    if session is None or user is None:
        return AuthResult(False, "Sesi tidak terbentuk. Pastikan 'Confirm email' dimatikan di Supabase.")
    return AuthResult(
        ok=True,
        message=success_message,
        user_id=str(user.id),
        email=getattr(user, "email", None),
        access_token=session.access_token,
        refresh_token=session.refresh_token,
    )


class AuthService:
    def __init__(self, client: Any):
        self.client = client

    @staticmethod
    def validate_credentials(email: str, password: str) -> str | None:
        if not email or not EMAIL_PATTERN.match(email.strip()):
            return "Format email tidak valid."
        if not password or len(password) < 6:
            return "Password minimal 6 karakter."
        return None

    def sign_up(self, email: str, password: str) -> AuthResult:
        problem = self.validate_credentials(email, password)
        if problem:
            return AuthResult(False, problem)
        try:
            response = self.client.auth.sign_up({"email": email.strip().lower(), "password": password})
        except Exception as exc:  # noqa: BLE001
            return AuthResult(False, translate_error(exc))
        if getattr(response, "session", None) is None:
            user = getattr(response, "user", None)
            identities = getattr(user, "identities", None) if user is not None else None
            if identities is not None and len(identities) == 0:
                return AuthResult(False, "Email sudah terdaftar. Silakan login.")
            return AuthResult(
                False,
                "Akun dibuat, tetapi Supabase masih meminta konfirmasi email. "
                "Matikan 'Confirm email' di dashboard (lihat README), lalu login.",
            )
        return _result_from_response(response, "Pendaftaran berhasil. Selamat datang!")

    def sign_in(self, email: str, password: str) -> AuthResult:
        if not email or not password:
            return AuthResult(False, "Email dan password wajib diisi.")
        try:
            response = self.client.auth.sign_in_with_password({"email": email.strip().lower(), "password": password})
        except Exception as exc:  # noqa: BLE001
            return AuthResult(False, translate_error(exc))
        return _result_from_response(response, "Login berhasil.")

    def sign_out(self) -> None:
        try:
            self.client.auth.sign_out()
        except Exception as exc:  # noqa: BLE001
            logger.info("sign_out: %s", exc)

    def send_reset_email(self, email: str) -> AuthResult:
        if not email or not EMAIL_PATTERN.match(email.strip()):
            return AuthResult(False, "Format email tidak valid.")
        redirect = f"{get_settings().app_base_url}/"
        try:
            self.client.auth.reset_password_for_email(email.strip().lower(), {"redirect_to": redirect})
        except Exception as exc:  # noqa: BLE001
            return AuthResult(False, translate_error(exc))
        return AuthResult(
            True,
            "Jika email terdaftar, kode/tautan reset telah dikirim. Cek inbox (dan folder spam).",
        )

    def verify_recovery(self, email: str | None = None, token: str | None = None, token_hash: str | None = None) -> AuthResult:
        """Verifikasi kode OTP 6 digit (email + token) atau token_hash dari tautan email."""
        try:
            if token_hash:
                params = {"token_hash": token_hash, "type": "recovery"}
            else:
                if not email or not token:
                    return AuthResult(False, "Email dan kode wajib diisi.")
                params = {"email": email.strip().lower(), "token": token.strip(), "type": "recovery"}
            response = self.client.auth.verify_otp(params)
        except Exception as exc:  # noqa: BLE001
            return AuthResult(False, translate_error(exc))
        return _result_from_response(response, "Kode valid. Silakan buat password baru.")

    def update_password(self, new_password: str) -> AuthResult:
        if not new_password or len(new_password) < 6:
            return AuthResult(False, "Password minimal 6 karakter.")
        try:
            self.client.auth.update_user({"password": new_password})
        except Exception as exc:  # noqa: BLE001
            return AuthResult(False, translate_error(exc))
        return AuthResult(True, "Password berhasil diperbarui.")
