"""Halaman Profil (tampilan seperti Pantry): tambah batasan dalam satu baris, daftar per jenis dalam bentuk
tabel (langsung tersimpan saat ditambah/dihapus), lalu akun & logout dengan konfirmasi."""
from __future__ import annotations

import streamlit as st

from tools.food_safety import ALLERGEN_KEYWORDS, ALLERGEN_LABELS
from tools.kitchen_actions import KitchenActions
from tools.recipe_generator import KETERBATASAN_OPTIONS, canonical_keterbatasan, keterbatasan_rules
from ui import components as c
from utils.ingredient_map import normalize_name

TAB_KEY = "bagian"  # tab aktif disimpan di URL: ?bagian=...
TAB_ALERGI = "Alergi"
TAB_LIMIT = "Limitasi"
JENIS_LABEL = {TAB_ALERGI: "🚫 Alergi", TAB_LIMIT: "🍳 Limitasi"}
PANTANGAN_SUGGESTIONS = ["Jeroan", "Daging babi", "Daging sapi", "Daging kambing", "Durian", "Angciu", "MSG"]
LABEL_TO_ALLERGEN = {label: key for key, label in ALLERGEN_LABELS.items()}
SPEC = [3, 1.3, 4.4, 0.6]


def _split_pantangan(text: str) -> list[str]:
    return list(dict.fromkeys(p.strip().lower() for p in (text or "").split(",") if p.strip()))


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:]


def _allergen_text(key: str) -> str:
    words = ALLERGEN_KEYWORDS.get(key, [])
    return ", ".join(words[:5]) + (", …" if len(words) > 5 else "")


def _limit_rule(item: str) -> tuple[str, str]:
    """(jenis, aturan) dari satu keterbatasan memasak."""
    tools, techniques = keterbatasan_rules([item])
    names = []
    for word in techniques:
        word = word.replace("-", " ")
        if not word.startswith(("di", "me")) and word not in names:
            names.append(word)
    parts = []
    if tools:
        parts.append("Tanpa alat: " + ", ".join(sorted(tools)))
    if names:
        parts.append("Tanpa teknik: " + ", ".join(names[:3]))
    if not parts:
        return "Catatan", "Disampaikan ke AI saat membuat resep"
    jenis = "Alat & teknik" if tools and names else ("Alat" if tools else "Teknik")
    return jenis, " · ".join(parts)


class Profile:
    """Isi profil yang sedang diedit + penyimpanan langsung ke Supabase."""

    def __init__(self, repo, data: dict):
        self.repo = repo
        self.alergi: list[str] = sorted(set(data.get("alergi") or []))
        self.pantangan: list[str] = _split_pantangan(data.get("pantangan", ""))
        self.keterbatasan: list[str] = list(dict.fromkeys(data.get("keterbatasan") or []))

    def labels(self) -> list[str]:
        return [ALLERGEN_LABELS.get(a, a) for a in self.alergi] + [_capitalize(p) for p in self.pantangan]

    def rows(self, tab: str) -> list[dict]:
        if tab == TAB_ALERGI:
            rows = [{"nama": ALLERGEN_LABELS.get(a, a), "jenis": "Alergi", "aturan": _allergen_text(a),
                     "hapus": ("alergi", a)} for a in self.alergi]
            rows += [{"nama": _capitalize(p), "jenis": "Pantangan", "aturan": f"Bahan atau masakan berisi “{p}”",
                      "hapus": ("pantangan", p)} for p in self.pantangan]
            return rows
        rows = []
        for item in self.keterbatasan:
            jenis, aturan = _limit_rule(item)
            rows.append({"nama": item, "jenis": jenis, "aturan": aturan, "hapus": ("keterbatasan", item)})
        return rows

    def add(self, tab: str, text: str) -> str | None:
        """Tambah isian. Return pesan bila sudah ada (tidak disimpan)."""
        if tab == TAB_ALERGI:
            key = LABEL_TO_ALLERGEN.get(text) or KitchenActions._allergy_key(text)
            if key:
                if key in self.alergi:
                    return f"{ALLERGEN_LABELS.get(key, key)} sudah ada di profil."
                self.alergi.append(key)
            else:
                value = text.strip().lower()
                if normalize_name(value) in {normalize_name(p) for p in self.pantangan}:
                    return f"{_capitalize(value)} sudah ada di profil."
                self.pantangan.append(value)
        else:
            item = canonical_keterbatasan(text)
            if item in self.keterbatasan:
                return f"{item} sudah ada di profil."
            self.keterbatasan.append(item)
        return None

    def remove(self, field: str, value: str) -> None:
        target = {"alergi": self.alergi, "pantangan": self.pantangan, "keterbatasan": self.keterbatasan}[field]
        if value in target:
            target.remove(value)

    def save(self) -> None:
        self.repo.upsert(sorted(set(self.alergi)), ", ".join(self.pantangan), self.keterbatasan)


def _suggestions(profile: Profile, tab: str) -> list[str]:
    if tab == TAB_ALERGI:
        taken = set(profile.labels())
        return [x for x in [*ALLERGEN_LABELS.values(), *PANTANGAN_SUGGESTIONS] if x not in taken]
    return [x for x in KETERBATASAN_OPTIONS if x not in profile.keterbatasan]


def _save_and_rerun(profile: Profile, message: str, kind: str = "success") -> None:
    try:
        profile.save()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Gagal menyimpan profil: {exc}")
        return
    c.flash(message, kind)
    st.rerun()


def _active_tab() -> str:
    for value in (st.session_state.get(TAB_KEY), st.query_params.get(TAB_KEY)):
        if value in JENIS_LABEL:
            return value
    return TAB_ALERGI


def _render_add_form(profile: Profile) -> None:
    tab = _active_tab()
    if st.session_state.get("pr_last_tab") != tab:  # pindah tab -> jenis isian ikut menyesuaikan
        st.session_state["pr_jenis"] = tab
        st.session_state["pr_last_tab"] = tab
    with st.container(border=True):
        st.markdown("**Tambah batasan**")
        cols = st.columns([1.7, 3.6, 1.1], vertical_alignment="bottom")
        jenis = cols[0].selectbox("Jenis", [TAB_ALERGI, TAB_LIMIT], format_func=JENIS_LABEL.get, key="pr_jenis")
        value_key = "pr_isi_alergi" if jenis == TAB_ALERGI else "pr_isi_limit"
        cols[1].selectbox("Isi", _suggestions(profile, jenis), index=None, accept_new_options=True,
                          placeholder="", key=value_key)
        clicked = cols[2].button("Tambah", type="primary", key="pr_btn_add", width="stretch")
    if not clicked:
        return
    text = (st.session_state.get(value_key) or "").strip()
    if not text:
        st.error("Pilih atau ketik isinya dulu.")
        return
    problem = profile.add(jenis, text)
    if problem:
        st.info(problem)
        return
    st.session_state.pop(value_key, None)
    st.session_state[TAB_KEY] = jenis  # tampilkan tab tempat isian baru berada
    _save_and_rerun(profile, f"'{_capitalize(text)}' ditambahkan ke profil.")


def _render_table(profile: Profile, tab: str) -> None:
    rows = profile.rows(tab)
    if not rows:
        st.caption("Tidak ada")
        return
    c.table_header(st.columns(SPEC), ["Nama", "Jenis", "Yang dihindari", ""])
    for index, row in enumerate(rows):
        cols = st.columns(SPEC, vertical_alignment="center")
        cols[0].write(row["nama"])
        cols[1].write(row["jenis"])
        cols[2].markdown(f'<span class="sk-muted">{row["aturan"]}</span>', unsafe_allow_html=True)
        if cols[3].button("🗑️", key=f"pr_del_{tab}_{index}", type="tertiary", help="Hapus"):
            profile.remove(*row["hapus"])
            _save_and_rerun(profile, f"'{row['nama']}' dihapus dari profil.", "info")
        c.row_divider()


def _render_account() -> None:
    st.markdown("#### Akun")
    with st.container(border=True):
        cols = st.columns([4, 1.2], vertical_alignment="center")
        cols[0].markdown(f"📧 **{c.plain_email(c.current_user().get('email'))}**")
        if not st.session_state.get("ask_logout"):
            if cols[1].button("🚪 Logout", key="btn_logout", width="stretch"):
                st.session_state.ask_logout = True
                st.rerun()
            return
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
        profile = Profile(repo, repo.get())
    except Exception as exc:  # noqa: BLE001
        st.error(f"Profil tidak dapat dimuat: {exc}")
        return

    _render_add_form(profile)
    tabs = st.tabs([TAB_ALERGI, TAB_LIMIT], key=TAB_KEY, bind="query-params")
    for tab, name in zip(tabs, (TAB_ALERGI, TAB_LIMIT)):
        if tab.open is False:
            continue
        with tab:
            _render_table(profile, name)

    st.write("")
    _render_account()
