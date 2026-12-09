"""Komponen UI bersama: sesi login, akses repository, gaya tabel, input uang, dan tampilan hasil resep."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import streamlit as st

from database.db import DatabaseNotConfiguredError, apply_session, create_supabase_client
from database.repositories import (
    GeneratedRecipeRepository,
    PantryRepository,
    build_history_record,
    ProfileRepository,
    RecipeHistoryRepository,
    ShoppingListRepository,
    state_from_record,
)
from services.auth import AuthResult, AuthService
from tools import ToolContext
from ui import session_store
from tools.food_safety import ALLERGEN_LABELS
from tools.pantry import PantryTool
from utils.config import KATEGORI_BAHAN_MASAK, KATEGORI_LABEL
from utils.units import format_buy_qty, format_number, format_qty, format_rupiah, parse_money

logger = logging.getLogger(__name__)


# ======================================================================= sesi
def init_session() -> None:
    defaults = {"auth": None, "sb_client": None, "recovery_mode": False, "gen_result": None, "gen_inputs": None,
                "gen_flags": {}, "flash": []}
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)


def persist_widget_keys(prefixes: tuple[str, ...] = ("gi_",)) -> None:
    """Pertahankan nilai widget antar halaman (Streamlit menghapus state widget yang tidak dirender)."""
    for key in list(st.session_state.keys()):
        if isinstance(key, str) and key.startswith(prefixes):
            st.session_state[key] = st.session_state[key]


def get_client() -> Any | None:
    """Client Supabase per sesi (TIDAK dibagi antar pengguna)."""
    if st.session_state.get("sb_client") is None:
        try:
            st.session_state.sb_client = create_supabase_client()
        except DatabaseNotConfiguredError as exc:
            st.error(f"⚙️ {exc}")
            return None
        except Exception as exc:  # noqa: BLE001
            st.error(f"Tidak bisa membuat koneksi Supabase: {exc}")
            return None
    return st.session_state.sb_client


def auth_service() -> AuthService | None:
    client = get_client()
    return AuthService(client) if client is not None else None


def is_logged_in() -> bool:
    return bool(st.session_state.get("auth"))


def login_user(result: AuthResult) -> None:
    st.session_state.auth = {
        "user_id": result.user_id,
        "email": result.email,
        "access_token": result.access_token,
        "refresh_token": result.refresh_token,
        "login_at": datetime.now().isoformat(timespec="seconds"),
    }
    for key in ("gen_result", "gen_inputs", "gen_record_id"):
        st.session_state[key] = None
    st.session_state.gen_flags = {}
    st.session_state.pop("_gen_loaded", None)  # hasil generate terakhir akun ini dimuat lagi dari database
    # ingat login ini agar refresh halaman tidak kembali ke halaman login
    store = session_store.get_store()
    store.drop(st.session_state.get("_sid"))
    sid = store.create(st.session_state.get("sb_client"), st.session_state.auth)
    st.session_state["_sid"] = sid
    st.session_state["_cookie"] = sid


def logout() -> None:
    service = auth_service()
    if service:
        service.sign_out()
    session_store.get_store().drop(st.session_state.get("_sid"))
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    init_session()
    st.session_state["_cookie"] = ""  # hapus cookie sesi di browser
    st.session_state["_restore_checked"] = True


# Data yang ikut dipulihkan setelah refresh: hasil resep terakhir & isian form Generate Resep.
KEEP_KEYS = ("gen_result", "gen_inputs", "gen_flags", "gen_record_id", "chat_open")
KEEP_PREFIXES = ("gi_",)


def _read_cookie() -> str | None:
    try:
        return st.context.cookies.get(session_store.COOKIE_NAME)
    except Exception:  # noqa: BLE001 - mis. dijalankan tanpa browser
        return None


def restore_session() -> None:
    """Sesi baru (mis. setelah refresh): pulihkan login & data terakhir dari cookie sesi."""
    if st.session_state.get("auth") or st.session_state.get("_restore_checked"):
        return
    st.session_state["_restore_checked"] = True
    sid = _read_cookie()
    stored = session_store.get_store().get(sid)
    if stored is None or stored.client is None:
        return
    st.session_state.sb_client = stored.client
    st.session_state.auth = stored.auth  # objek yang sama: token baru ikut tersimpan
    st.session_state["_sid"] = sid
    for key, value in stored.state.items():
        st.session_state[key] = value


def remember_state() -> None:
    """Simpan data yang perlu dipulihkan setelah refresh (dipanggil di akhir setiap run)."""
    sid = st.session_state.get("_sid")
    if not sid or not is_logged_in():
        return
    state = {k: v for k, v in st.session_state.items()
             if isinstance(k, str) and (k in KEEP_KEYS or k.startswith(KEEP_PREFIXES))}
    session_store.get_store().save_state(sid, state)


def apply_cookie() -> None:
    """Kirim perubahan cookie sesi (set setelah login, hapus setelah logout) ke browser."""
    value = st.session_state.pop("_cookie", None)
    if value is None:
        return
    with st.container(key="sk_cookie"):
        st.html(session_store.cookie_script(value or None), unsafe_allow_javascript=True)


def current_user() -> dict:
    return st.session_state.get("auth") or {}


def authed_client() -> Any:
    """Client dengan token pengguna yang valid. Bila sesi habis, pengguna diminta login ulang."""
    client = get_client()
    user = current_user()
    if client is None or not user:
        st.stop()
    session = apply_session(client, user.get("access_token"), user.get("refresh_token"))
    if session is None:
        st.warning("Sesi login sudah berakhir. Silakan login kembali.")
        logout()
        st.rerun()
    if session.access_token != user.get("access_token"):
        user["access_token"] = session.access_token
        user["refresh_token"] = session.refresh_token
    return client


def require_login() -> dict:
    if not is_logged_in():
        st.warning("Silakan login terlebih dahulu.")
        st.stop()
    return current_user()


def tool_context(allow_firecrawl: bool = True) -> ToolContext:
    return ToolContext(client=authed_client(), user_id=current_user()["user_id"], allow_firecrawl=allow_firecrawl)


def profile_repo() -> ProfileRepository:
    return ProfileRepository(authed_client(), current_user()["user_id"])


def pantry_repo() -> PantryRepository:
    return PantryRepository(authed_client(), current_user()["user_id"])


def pantry_tool() -> PantryTool:
    return PantryTool(authed_client(), current_user()["user_id"])


def shopping_repo() -> ShoppingListRepository:
    return ShoppingListRepository(authed_client(), current_user()["user_id"])


def history_repo() -> RecipeHistoryRepository:
    return RecipeHistoryRepository(authed_client(), current_user()["user_id"])


def generated_repo() -> GeneratedRecipeRepository:
    return GeneratedRecipeRepository(authed_client(), current_user()["user_id"])


# ------------------------------------------------------------ resep aktif (hasil Generate Resep terakhir)
def set_generated(result: dict, flags: dict | None = None, same_recipe: bool = False,
                  record_id: str | None = None, save: bool = True) -> None:
    """Jadikan hasil ini resep aktif (dipakai Generate Resep & Asisten Dapur) dan simpan ke database,
    walaupun belum dikonfirmasi. same_recipe=True (mis. setelah ganti bahan) memperbarui baris yang sama;
    record_id = hasil yang sudah tersimpan dan dibuka lagi (save=False: tidak ditulis ulang)."""
    st.session_state.gen_result = result
    st.session_state.gen_inputs = result.get("inputs")
    st.session_state.gen_flags = dict(flags or {})
    if record_id:
        st.session_state.gen_record_id = record_id
    if not save:
        return
    current = st.session_state.get("gen_record_id") if (same_recipe or record_id) else None
    try:
        repo = generated_repo()
        if current:
            repo.update(current, result=result, status=st.session_state.gen_flags)
        else:
            st.session_state.gen_record_id = repo.add(result, st.session_state.gen_flags)
    except Exception as exc:  # noqa: BLE001 - tabel belum dibuat / gangguan: hasil tetap ada di sesi ini
        logger.warning("Hasil generate tidak tersimpan: %s", exc)
        if not current:
            st.session_state.gen_record_id = None
        if not st.session_state.get("_gen_store_warned"):
            st.session_state["_gen_store_warned"] = True
            flash("Hasil resep belum bisa disimpan permanen. Jalankan ulang database/schema.sql di Supabase.",
                  "warning")


def save_generated_flags(flags: dict | None = None) -> None:
    """Simpan tahap konfirmasi menu resep aktif (sesi + database)."""
    if flags is not None:
        st.session_state.gen_flags = dict(flags)
    record_id = st.session_state.get("gen_record_id")
    if not record_id:
        return
    try:
        generated_repo().update(record_id, status=st.session_state.get("gen_flags") or {})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Status resep tidak tersimpan: %s", exc)


def load_latest_generated() -> None:
    """Sekali per sesi: bila belum ada resep aktif, buka hasil Generate Resep terakhir dari database
    (juga yang belum dikonfirmasi) — tetap ada setelah logout, refresh, atau server dijalankan ulang.
    Pencocokan ulang dengan pantry dilakukan nanti, saat resep itu dipakai (ensure_fresh_generated)."""
    if not is_logged_in() or st.session_state.get("gen_result") or st.session_state.get("_gen_loaded"):
        return
    st.session_state["_gen_loaded"] = True
    try:
        row = generated_repo().latest()
    except Exception as exc:  # noqa: BLE001
        logger.info("Hasil generate terakhir tidak bisa dimuat: %s", exc)
        return
    if row:
        set_generated(state_from_record(row["hasil"]), flags=row.get("status") or {}, record_id=row["id"],
                      save=False)
        st.session_state["gen_check_pantry"] = True


def needs_pantry_check() -> None:
    """Tandai: isi pantry mungkin berubah, cocokkan ulang resep aktif sebelum dipakai lagi."""
    st.session_state["gen_check_pantry"] = True


def pantry_fingerprint(items: list[dict] | None) -> tuple | None:
    if items is None:
        return None
    return tuple(sorted((str(i.get("id")), i.get("jumlah"), i.get("satuan"), i.get("status_bumbu"),
                         str(i.get("tanggal_kedaluwarsa"))) for i in items))


def ensure_fresh_generated() -> None:
    """Resep aktif yang BELUM dikonfirmasi dicocokkan ulang dengan pantry bila isinya berubah sejak resep dibuat
    (bahan dibeli/dipakai/dihapus, atau resep dibuka lagi dari database): status bahan, belanja & biaya dihitung
    ulang. Resep yang sudah dikonfirmasi / stoknya sudah dikurangi dibiarkan apa adanya."""
    if not st.session_state.pop("gen_check_pantry", False):
        return
    result = st.session_state.get("gen_result")
    flags = st.session_state.get("gen_flags") or {}
    if not result or not result.get("recipe") or flags.get("confirmed") or flags.get("stock_deducted"):
        return
    try:
        current = pantry_repo().list()
    except Exception as exc:  # noqa: BLE001
        logger.info("Pantry tidak bisa dicek: %s", exc)
        return
    if result.get("pantry_items") is not None and \
            pantry_fingerprint(current) == pantry_fingerprint(result["pantry_items"]):
        return
    with st.spinner("Mencocokkan resep dengan isi pantry terbaru…"):
        refreshed = refresh_with_pantry(result)
    if refreshed is not result:
        set_generated(refreshed, flags=flags, same_recipe=True)


def refresh_with_pantry(state: dict) -> dict:
    """Resep yang dibuka lagi dicocokkan ulang dengan isi pantry SEKARANG (status bahan, belanja & biaya
    dihitung ulang; resepnya sendiri tidak berubah, tanpa memanggil AI)."""
    from agents.graph import refresh_for_current_pantry

    try:
        return refresh_for_current_pantry(state, tool_context(allow_firecrawl=False))
    except Exception as exc:  # noqa: BLE001 - tetap tampilkan versi tersimpan
        logger.warning("Resep tidak bisa dicocokkan ulang dengan pantry: %s", exc)
        return state


def flash(message: str, kind: str = "success") -> None:
    """Pesan yang tetap tampil setelah st.rerun()."""
    st.session_state.setdefault("flash", []).append((kind, message))


def show_flash() -> None:
    for kind, message in st.session_state.get("flash", []):
        getattr(st, kind if kind in ("success", "info", "warning", "error") else "info")(message)
    st.session_state.flash = []


def page_link(key: str, label: str, icon: str | None = None) -> None:
    pages = st.session_state.get("_pages", {})
    if key in pages:
        st.page_link(pages[key], label=label, icon=icon)


def switch_page(key: str) -> None:
    pages = st.session_state.get("_pages", {})
    if key in pages:
        st.switch_page(pages[key])


def kategori_label(kategori: str | None) -> str:
    return KATEGORI_LABEL.get(kategori or "", kategori or "-")


def allergen_labels(keys: list[str]) -> list[str]:
    return [ALLERGEN_LABELS.get(k, k) for k in keys or []]


# ======================================================================= gaya & input
CSS = """
<style>
hr.sk-row {margin: 0.1rem 0 0.35rem 0; border: none; border-top: 1px solid rgba(128, 128, 128, 0.22);}
.sk-head {font-size: 0.8rem; font-weight: 600; opacity: 0.65; text-transform: uppercase; letter-spacing: 0.03em;}
.sk-muted {font-size: 0.82rem; opacity: 0.7;}
.sk-total {font-weight: 700;}
.st-key-sk_cookie {display: none;}
.sk-chip {display: inline-block; padding: 0.15rem 0.6rem; margin: 0 0.35rem 0.35rem 0; border-radius: 999px;
          background: rgba(128, 128, 128, 0.14); font-size: 0.88rem;}
</style>
"""


def inject_css() -> None:
    st.markdown(CSS, unsafe_allow_html=True)


def row_divider() -> None:
    st.markdown('<hr class="sk-row">', unsafe_allow_html=True)


def table_header(columns: list, labels: list[str]) -> None:
    for col, label in zip(columns, labels):
        col.markdown(f'<span class="sk-head">{label}</span>', unsafe_allow_html=True)


def plain_email(email: str | None) -> str:
    """Email sebagai teks biasa (Streamlit otomatis menjadikan email tautan mailto)."""
    return (email or "").replace("@", "@\u2060")


def chips(values: list[str], empty: str = "—") -> None:
    if not values:
        st.markdown(f'<span class="sk-muted">{empty}</span>', unsafe_allow_html=True)
        return
    st.markdown("".join(f'<span class="sk-chip">{v}</span>' for v in values), unsafe_allow_html=True)


def money_input(container: Any, label: str, key: str, default: float, help: str | None = None) -> float | None:
    """Input Rupiah dengan pemisah ribuan (mis. 90,000). Menerima juga '90.000', '90rb'."""
    text_key = f"{key}_text"
    if text_key not in st.session_state:
        st.session_state[text_key] = format_number(default)

    def _reformat() -> None:
        value = parse_money(st.session_state.get(text_key))
        if value is not None:
            st.session_state[text_key] = format_number(value)

    container.text_input(label, key=text_key, on_change=_reformat, help=help)
    return parse_money(st.session_state.get(text_key))


# ======================================================================= tampilan hasil
SHORT_STATUS = {
    "cukup": "✅ ada", "tidak_terbandingkan": "✅ ada", "bumbu_ada": "✅ ada", "bumbu_hampir_habis": "🟡 hampir habis",
    "kurang": "🛒 kurang", "tidak_ada": "🛒 beli", "bumbu_habis": "🛒 beli", "kedaluwarsa": "⛔ kedaluwarsa",
    "gratis": "—",
}


def _takaran(item: dict) -> str:
    text = format_qty(item.get("jumlah"), item.get("satuan"))
    if item.get("ukuran_rumah_tangga"):
        text += f" ({item['ukuran_rumah_tangga']})"
    return text


def render_warnings(result: dict) -> None:
    messages = list((result.get("recipe_meta") or {}).get("peringatan", [])) + list(result.get("warnings", []))
    seen = set()
    for message in messages:
        if message not in seen:
            seen.add(message)
            st.warning(message, icon="⚠️")


def shopping_total(result: dict) -> float:
    return float(sum(i.get("estimasi_harga_rp") or 0 for i in result.get("shopping_items") or []))


def render_summary_metrics(result: dict, columns: list) -> None:
    """Porsi, waktu, kesulitan, belanja (dipasang di kolom yang disiapkan pemanggil)."""
    recipe = result["recipe"]
    columns[0].metric("Porsi", recipe["porsi"])
    columns[1].metric("Waktu", f"{recipe['total_waktu_menit']} mnt",
                      help=f"Persiapan {recipe['waktu_persiapan_menit']} mnt + memasak {recipe['waktu_masak_menit']} mnt")
    columns[2].metric("Kesulitan", recipe["tingkat_kesulitan"].capitalize())
    budget = (result.get("cost") or {}).get("budget_rp")
    total = shopping_total(result)
    columns[3].metric("Belanja", format_rupiah(total),
                      help=f"Budget {format_rupiah(budget)}" if budget else "Total bahan yang perlu dibeli")


def render_ingredients(result: dict, on_substitute: Any = None) -> None:
    """Daftar bahan + tombol 🔁 per bahan untuk mengganti satu bahan."""
    from agents.substitution import REASONS

    recipe = result["recipe"]
    checks = result.get("pantry_check") or [{} for _ in recipe["bahan"]]
    groups: dict[str, list[tuple[int, dict, dict]]] = {"Bahan masak": [], "Bumbu & pelengkap": []}
    for idx, (item, check) in enumerate(zip(recipe["bahan"], checks)):
        group = "Bahan masak" if item["kategori"] in KATEGORI_BAHAN_MASAK else "Bumbu & pelengkap"
        groups[group].append((idx, item, check))
    spec = [3.2, 2.2, 1.6, 0.7]
    for title, rows in groups.items():
        if not rows:
            continue
        st.markdown(f"**{title}**")
        table_header(st.columns(spec, vertical_alignment="center"), ["Bahan", "Takaran", "Pantry", ""])
        for idx, item, check in rows:
            cols = st.columns(spec, vertical_alignment="center")
            note = f'  \n<span class="sk-muted">{item["catatan"]}</span>' if item.get("catatan") else ""
            cols[0].markdown(f"{item['nama']}{note}", unsafe_allow_html=True)
            cols[1].write(_takaran(item))
            cols[2].write(SHORT_STATUS.get(check.get("status"), "—"))
            if on_substitute is not None and check.get("status") != "gratis":
                with cols[3].popover("🔁", help=f"Ganti {item['nama']}"):
                    st.markdown(f"Ganti **{item['nama']}** dengan bahan yang…")
                    reason = st.radio("Alasan", list(REASONS), key=f"sub_reason_{idx}", label_visibility="collapsed",
                                      format_func=lambda r: {"lebih murah": "lebih murah", "food safety": "lebih aman",
                                                             "nutrisi": "lebih bergizi"}.get(r, r))
                    if st.button("Cari pengganti", key=f"sub_go_{idx}", type="primary"):
                        on_substitute(idx, reason)
            row_divider()


def render_steps(result: dict) -> None:
    recipe = result["recipe"]
    st.markdown("\n".join(f"{i}. {step}" for i, step in enumerate(recipe["langkah"], start=1)))
    if recipe.get("tips"):
        st.markdown("**💡 Tips**")
        st.markdown("\n".join(f"- {tip}" for tip in recipe["tips"]))


def render_shopping(result: dict) -> None:
    """Daftar belanja + biayanya (hanya bahan yang belum ada/kurang di pantry, dibulatkan ke kemasan beli)."""
    items = result.get("shopping_items") or []
    cost = result.get("cost") or {}
    if not items:
        st.success("🎉 Semua bahan sudah ada di pantry — tidak perlu belanja.")
        return
    spec = [3.2, 2.4, 1.6]
    table_header(st.columns(spec), ["Bahan", "Beli", "Harga"])
    for item in items:
        cols = st.columns(spec)
        cols[0].write(item["nama"])
        cols[1].write(format_buy_qty(item.get("jumlah"), item.get("satuan"), item.get("kemasan")))
        cols[2].write(format_rupiah(item.get("estimasi_harga_rp")))
        row_divider()
    cols = st.columns(spec)
    cols[0].markdown('<span class="sk-total">Total</span>', unsafe_allow_html=True)
    cols[2].markdown(f'<span class="sk-total">{format_rupiah(shopping_total(result))}</span>', unsafe_allow_html=True)
    if cost.get("budget_rp"):
        sisa = cost["budget_rp"] - shopping_total(result)
        if sisa >= 0:
            st.success(f"Masih dalam budget {format_rupiah(cost['budget_rp'])} (sisa {format_rupiah(sisa)}).")
        else:
            st.error(f"Melebihi budget {format_rupiah(cost['budget_rp'])} sebesar {format_rupiah(-sisa)}.")


def render_nutrition(result: dict) -> None:
    nutrition = result.get("nutrition")
    if not nutrition:
        st.info("Data nutrisi belum tersedia.")
        return
    per = nutrition["per_porsi"]
    st.caption("Per porsi")
    cols = st.columns(5)
    cols[0].metric("Kalori", f"{format_number(per['kalori_kkal'])} kkal")
    cols[1].metric("Protein", f"{format_number(per['protein_g'], 1)} g")
    cols[2].metric("Lemak", f"{format_number(per['lemak_g'], 1)} g")
    cols[3].metric("Karbohidrat", f"{format_number(per['karbohidrat_g'], 1)} g")
    cols[4].metric("Serat", f"{format_number(per['serat_g'], 1)} g")
    if nutrition.get("target_kalori"):
        low, high = nutrition["rentang_target"]
        text = f"target {format_number(nutrition['target_kalori'])} kkal ({format_number(low)}–{format_number(high)} kkal)"
        if nutrition.get("dalam_target"):
            st.success(f"Sesuai {text}.")
        else:
            st.warning(f"Di luar {text}.")


def render_food_safety(result: dict) -> None:
    report = result.get("safety_report")
    if not report:
        st.info("Data keamanan pangan belum tersedia.")
        return
    if report.get("aman_untuk_profil"):
        st.success("Tidak ada alergen atau pantangan dari profil Anda pada resep ini.")
    for hit in report.get("alergen_terdeteksi", []):
        st.error(f"🚫 **{hit['bahan']}** — alergen: {hit['alergen']}. {hit.get('keterangan', '')}")
    for hit in report.get("pantangan_terdeteksi", []):
        st.error(f"🚫 Pantangan: {hit}")
    for note in report.get("peringatan_kedaluwarsa", []):
        st.warning(f"⏳ {note}")
    sections = [
        ("⚠️ Risiko & kombinasi bahan", report.get("kombinasi_berisiko")),
        ("🧊 Cara simpan", report.get("cara_simpan")),
        ("🧼 Higiene", report.get("tips_higiene")),
    ]
    for title, items in sections:
        if items:
            st.markdown(f"**{title}**")
            st.markdown("\n".join(f"- {x}" for x in items))


def render_substitution_banner(result: dict) -> None:
    sub = result.get("sub_result") or {}
    if not sub.get("berhasil"):
        return
    st.info(f"🔁 **{sub['lama']['nama']}** diganti **{sub['baru']['nama']}** "
            f"({format_qty(sub['baru']['jumlah'], sub['baru']['satuan'])}) — {sub.get('perbandingan', '')}.")


def render_result(result: dict, on_substitute: Any = None, actions: Any = None) -> None:
    """Hasil resep. `actions(col_a, col_b)` menggambar tombol di baris atas; `on_substitute(index, alasan)`."""
    recipe = result["recipe"]
    st.subheader(f"🍽️ {recipe['nama_resep']}")
    cols = st.columns([1, 1, 1, 1.5, 1.7, 1.7], vertical_alignment="center")
    render_summary_metrics(result, cols[:4])
    if actions is not None:
        actions(cols[4], cols[5])
    render_substitution_banner(result)
    render_warnings(result)
    # tab aktif disimpan di URL (?hasil=...) agar tetap sama setelah ganti bahan / refresh
    tabs = st.tabs(["🥕 Bahan", "👩‍🍳 Langkah", "🛒 Belanja", "🥗 Nutrisi", "🛡️ Keamanan pangan"],
                   key="hasil", bind="query-params")
    sections = [lambda: render_ingredients(result, on_substitute), lambda: render_steps(result),
                lambda: render_shopping(result), lambda: render_nutrition(result), lambda: render_food_safety(result)]
    for tab, draw in zip(tabs, sections):
        if tab.open is False:
            continue
        with tab:
            draw()


def history_record(result: dict) -> dict:
    return build_history_record(result)


def state_from_history(record: dict) -> dict:
    state = state_from_record(record)
    state["warnings"] = []
    return state
