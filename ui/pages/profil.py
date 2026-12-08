"""Halaman Profil: alergi & pantangan (satu isian), keterbatasan memasak, dan logout."""
from __future__ import annotations

import streamlit as st

from tools.food_safety import ALLERGEN_LABELS
from tools.kitchen_actions import KitchenActions
from tools.recipe_generator import KETERBATASAN_OPTIONS, canonical_keterbatasan
from ui import components as c

PANTANGAN_SUGGESTIONS = ["Jeroan", "Daging babi", "Daging sapi", "Daging kambing", "Durian", "Angciu", "MSG"]
LABEL_TO_ALLERGEN = {label: key for key, label in ALLERGEN_LABELS.items()}


def _split_pantangan(text: str) -> list[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def _current_entries(profile: dict) -> list[str]:
    alergi = [ALLERGEN_LABELS.get(a, a) for a in profile.get("alergi") or []]
    pantangan = [p[:1].upper() + p[1:] for p in _split_pantangan(profile.get("pantangan", ""))]
    return list(dict.fromkeys(alergi + pantangan))


def _split_entries(entries: list[str]) -> tuple[list[str], str]:
    """Pisahkan isian menjadi alergi (kunci baku, dicek otomatis) dan pantangan (teks bebas)."""
    alergi, pantangan = [], []
    for entry in entries:
        key = LABEL_TO_ALLERGEN.get(entry) or KitchenActions._allergy_key(entry)
        if key:
            alergi.append(key)
        else:
            pantangan.append(entry.strip().lower())
    return sorted(set(alergi)), ", ".join(dict.fromkeys(pantangan))


def _render_logout() -> None:
    if not st.session_state.get("ask_logout"):
        if st.button("🚪 Logout", key="btn_logout"):
            st.session_state.ask_logout = True
            st.rerun()
        return
    with st.container(border=True):
        st.markdown("Yakin ingin keluar dari akun ini?")
        yes, no, _ = st.columns([1, 1, 3])
        if yes.button("Ya, logout", type="primary", key="btn_logout_yes", width="stretch"):
            c.logout()
            c.flash("Anda telah logout.", "info")
            st.rerun()
        if no.button("Batal", key="btn_logout_no", width="stretch"):
            st.session_state.ask_logout = False
            st.rerun()


def render() -> None:
    c.require_login()
    st.title("👤 Profil")
    try:
        repo = c.profile_repo()
        profile = repo.get()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Profil tidak dapat dimuat: {exc}")
        return

    entries = _current_entries(profile)
    limits = list(profile.get("keterbatasan") or [])
    with st.container(border=True):
        chosen = st.multiselect(
            "🚫 Alergi", list(dict.fromkeys([*ALLERGEN_LABELS.values(), *PANTANGAN_SUGGESTIONS, *entries])),
            default=entries, accept_new_options=True, placeholder="",
        )
        chosen_limits = st.multiselect(
            "🍳 Limitasi", list(dict.fromkeys([*KETERBATASAN_OPTIONS, *limits])),
            default=limits, accept_new_options=True, placeholder="",
        )
        if st.button("💾 Simpan profil", type="primary", key="btn_profile_save"):
            alergi, pantangan = _split_entries(chosen)
            keterbatasan = list(dict.fromkeys(canonical_keterbatasan(x) for x in chosen_limits if x.strip()))
            try:
                repo.upsert(alergi, pantangan, keterbatasan)
            except Exception as exc:  # noqa: BLE001
                st.error(f"Gagal menyimpan profil: {exc}")
            else:
                c.flash("Profil disimpan.")
                st.rerun()

    left, right = st.columns(2)
    with left:
        st.markdown("**Alergi & pantangan**")
        c.chips(entries, "Tidak ada")
    with right:
        st.markdown("**Keterbatasan memasak**")
        c.chips(limits, "Tidak ada")

    st.divider()
    st.caption(f"Akun: {c.plain_email(c.current_user().get('email'))}")
    _render_logout()
