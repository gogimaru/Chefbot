"""Tool pantry: CRUD pantry di Supabase, pencocokan bahan resep vs pantry, deteksi kategori
otomatis, pengurangan stok setelah masak, dan lookup info produk.

API eksternal: Open Food Facts (info produk/kemasan, gratis tanpa key).
Rantai fallback:
- Info produk : Open Food Facts (barcode / Search-a-licious) -> web search + LLM -> kamus lokal
- Kategori    : kamus lokal ingredient_map.csv -> LLM (utama -> cadangan) -> aturan kata kunci
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Literal

from agents.schemas import CategoryGuess, ProductInfoLLM
from database.repositories import PantryRepository
from services.api_clients import OpenFoodFactsClient
from services.firecrawl_client import FirecrawlClient
from services.llm import invoke_structured
from utils.config import KATEGORI_BUMBU, KATEGORI_LABEL, get_settings
from utils.ingredient_map import IngredientMap, get_ingredient_map, normalize_name
from utils.prompts import CATEGORY_PROMPT, PRODUCT_WEB_PROMPT
from utils.units import compare_stock, convert, format_qty

logger = logging.getLogger(__name__)

FREE_INGREDIENTS = {"air"}

STATUS_LABEL = {
    "cukup": "✅ Ada di pantry (cukup)",
    "kurang": "⚠️ Ada di pantry, tapi kurang",
    "tidak_ada": "🛒 Belum ada di pantry",
    "kedaluwarsa": "⛔ Stok pantry kedaluwarsa",
    "tidak_terbandingkan": "✅ Ada di pantry (cek jumlah manual)",
    "bumbu_ada": "✅ Ada di pantry",
    "bumbu_hampir_habis": "🟡 Ada di pantry (hampir habis)",
    "bumbu_habis": "🛒 Bumbu habis",
    "gratis": "💧 Tidak perlu dibeli",
}
USABLE_STATUSES = {"cukup", "tidak_terbandingkan", "bumbu_ada", "bumbu_hampir_habis", "gratis"}

_HEURISTIC_CATEGORY = [
    ("protein", ["ayam", "daging", "sapi", "kambing", "ikan", "udang", "cumi", "telur", "tahu", "tempe", "kerang",
                 "kepiting", "sosis", "bakso", "susu", "keju", "kacang", "hati", "iga"]),
    ("karbohidrat", ["beras", "nasi", "mie", "mi ", "bihun", "soun", "pasta", "spageti", "makaroni", "tepung", "roti",
                     "kentang", "ubi", "singkong", "jagung", "oat", "kwetiau"]),
    ("bumbu_rempah", ["bawang merah", "bawang putih", "cabai", "cabe", "jahe", "kunyit", "lengkuas", "kencur", "serai",
                      "daun salam", "daun jeruk", "kemiri", "ketumbar", "merica", "lada", "garam", "gula", "kaldu bubuk",
                      "penyedap", "pala", "cengkeh", "kayu manis", "jintan", "terasi", "bumbu"]),
    ("pelengkap_saus", ["kecap", "saus", "saos", "minyak", "santan", "mentega", "margarin", "mayones", "cuka", "madu",
                        "selai", "krim", "sambal"]),
    ("sayur_buah", ["bayam", "kangkung", "sawi", "kol", "wortel", "tomat", "timun", "terong", "buncis", "brokoli",
                    "jamur", "labu", "selada", "pisang", "apel", "jeruk", "mangga", "pepaya", "sayur", "buah", "daun"]),
]


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def expiry_state(item: dict, today: date | None = None, warn_days: int | None = None) -> tuple[str | None, int | None]:
    """('kedaluwarsa'|'dekat'|'aman'|None, sisa_hari)."""
    expiry = _parse_date(item.get("tanggal_kedaluwarsa"))
    if expiry is None:
        return None, None
    today = today or date.today()
    warn = warn_days if warn_days is not None else get_settings().expiry_warning_days
    days_left = (expiry - today).days
    if days_left < 0:
        return "kedaluwarsa", days_left
    if days_left <= warn:
        return "dekat", days_left
    return "aman", days_left


def is_bumbu(kategori: str | None) -> bool:
    return kategori in KATEGORI_BUMBU


class PantryTool:
    def __init__(self, client: Any = None, user_id: str | None = None, imap: IngredientMap | None = None):
        self.imap = imap or get_ingredient_map()
        self.repo = PantryRepository(client, user_id) if client is not None and user_id else None
        self.off = OpenFoodFactsClient()
        self.web = FirecrawlClient()

    # ------------------------------------------------------------ CRUD
    def _require_repo(self) -> PantryRepository:
        if self.repo is None:
            raise RuntimeError("Pantry membutuhkan koneksi database dan pengguna yang login")
        return self.repo

    def list_items(self, kategori: str | None = None) -> list[dict]:
        return self._require_repo().list(kategori)

    def add_item(self, **fields: Any) -> dict:
        payload = PantryRepository.build_payload(**fields)
        return self._require_repo().add_or_merge(payload)

    def update_item(self, item_id: str, **fields: Any) -> dict | None:
        payload = PantryRepository.build_payload(**fields)
        return self._require_repo().update(item_id, payload)

    def set_bumbu_status(self, item_id: str, status: str) -> dict | None:
        return self._require_repo().update(item_id, {"status_bumbu": status})

    def delete_item(self, item_id: str) -> None:
        self._require_repo().delete(item_id)

    # ------------------------------------------------------------ kategori otomatis
    def detect_category(self, name: str, use_llm: bool = True) -> dict:
        info = self.imap.lookup(name)
        if info:
            return {"kategori": info.kategori, "nama_baku": info.nama, "nama_en": info.nama_en, "sumber": "kamus lokal"}
        if use_llm:
            try:
                guess = invoke_structured(CategoryGuess, CATEGORY_PROMPT, {"nama": name}, temperature=0.0)
                return {**guess.model_dump(), "sumber": "agent (LLM)"}
            except Exception as exc:  # noqa: BLE001
                logger.warning("Deteksi kategori via LLM gagal: %s", exc)
        text = f" {normalize_name(name)} "
        for kategori, words in _HEURISTIC_CATEGORY:
            if any(f" {w.strip()} " in text or w in text for w in words):
                return {"kategori": kategori, "nama_baku": normalize_name(name), "nama_en": "", "sumber": "aturan sederhana"}
        return {"kategori": "pelengkap_saus", "nama_baku": normalize_name(name), "nama_en": "", "sumber": "default"}

    # ------------------------------------------------------------ info produk (API)
    def lookup_product(self, name: str | None = None, barcode: str | None = None) -> dict:
        try:
            if barcode:
                product = self.off.product_by_barcode(barcode)
                if product:
                    return {"ok": True, "produk": [product], "sumber": "Open Food Facts"}
            if name:
                products = self.off.search(name, limit=3)
                if products:
                    return {"ok": True, "produk": products, "sumber": "Open Food Facts"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Open Food Facts gagal: %s — mencoba web search", exc)
        web_product = self._product_from_web(name, barcode)
        if web_product:
            return {"ok": True, "produk": [web_product], "sumber": "Web search + LLM (fallback)"}
        info = self.imap.lookup(name or "")
        if info:
            local = {
                "nama_produk": info.nama, "merek": "-", "barcode": "", "kategori_produk": KATEGORI_LABEL.get(info.kategori, ""),
                "alergen": info.alergen, "nutriscore": "", "kalori_100g": None, "protein_100g": None,
                "lemak_100g": None, "karbohidrat_100g": None, "sumber": "Kamus lokal",
            }
            return {"ok": True, "produk": [local], "sumber": "Kamus lokal (fallback)"}
        return {"ok": False, "produk": [], "sumber": "-", "pesan": "Info produk tidak ditemukan"}

    def _product_from_web(self, name: str | None, barcode: str | None) -> dict | None:
        """Fallback: cari info produk lewat web search lalu diringkas LLM."""
        if not (name or barcode) or not self.web.ready:
            return None
        query = f"{name or ''} {barcode or ''} informasi nilai gizi komposisi produk".strip()
        try:
            text, urls = self.web.web_context(query, limit=5, max_chars=2000)
            if not text:
                return None
            info = invoke_structured(ProductInfoLLM, PRODUCT_WEB_PROMPT,
                                     {"nama": name or "-", "barcode": barcode or "-", "cuplikan": text}, temperature=0.0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Web search info produk gagal: %s", exc)
            return None
        if not info.ditemukan or not info.nama_produk:
            return None
        return {
            "nama_produk": info.nama_produk, "merek": info.merek, "barcode": barcode or "",
            "kategori_produk": info.kategori_produk, "alergen": info.alergen, "nutriscore": "",
            "kalori_100g": info.kalori_100g, "protein_100g": info.protein_100g, "lemak_100g": info.lemak_100g,
            "karbohidrat_100g": info.karbohidrat_100g, "sumber": "Web search + LLM",
            "url": info.url or (urls[0] if urls else None),
        }

    # ------------------------------------------------------------ pencocokan resep
    def usable_for_pantry_only(self, pantry_items: list[dict]) -> list[dict]:
        """Bahan masak berstok cukup (>0, tidak kedaluwarsa) + bumbu berstatus ada/hampir habis."""
        usable = []
        for item in pantry_items:
            state, _ = expiry_state(item)
            if state == "kedaluwarsa":
                continue
            if is_bumbu(item.get("kategori")):
                if item.get("status_bumbu") in ("ada", "hampir habis"):
                    usable.append(item)
            elif (item.get("jumlah") or 0) > 0:
                usable.append(item)
        return usable

    def match_recipe(self, bahan: list[dict], pantry_items: list[dict]) -> list[dict]:
        """Bandingkan setiap bahan resep dengan pantry. Hasil sejajar urutan `bahan`."""
        results = []
        for ingredient in bahan:
            results.append(self._match_one(ingredient, pantry_items))
        return results

    def _match_one(self, ingredient: dict, pantry_items: list[dict]) -> dict:
        nama = ingredient.get("nama", "")
        need = float(ingredient.get("jumlah") or 0)
        unit = ingredient.get("satuan") or "g"
        base = {
            "nama": nama, "status": "tidak_ada", "di_pantry": False, "pantry_ids": [], "pantry_nama": None,
            "stok": None, "stok_teks": None, "kurang": need, "kedaluwarsa_dekat": False, "tanggal_kedaluwarsa": None,
            "tipe": "bumbu" if is_bumbu(ingredient.get("kategori")) else "bahan_masak", "catatan": "",
        }
        if self.imap.canonical(nama) in FREE_INGREDIENTS:
            base.update(status="gratis", di_pantry=True, kurang=0.0)
            return self._label(base)

        matches = [p for p in pantry_items if self.imap.same_ingredient(p.get("nama", ""), nama)]
        if not matches:
            return self._label(base)

        if any(is_bumbu(m.get("kategori")) for m in matches) or base["tipe"] == "bumbu":
            base["tipe"] = "bumbu"
            bumbu = [m for m in matches if is_bumbu(m.get("kategori"))]
            if not bumbu:  # resep menganggap bumbu, pantry menyimpannya sebagai bahan masak
                return self._match_cooking(base, matches, need, unit, nama)
            fresh = [m for m in bumbu if expiry_state(m)[0] != "kedaluwarsa"]
            if not fresh:
                base.update(status="kedaluwarsa", pantry_nama=bumbu[0]["nama"], pantry_ids=[m["id"] for m in bumbu])
                return self._label(base)
            order = {"ada": 0, "hampir habis": 1, "habis": 2}
            best = sorted(fresh, key=lambda m: order.get(m.get("status_bumbu") or "habis", 3))[0]
            status_map = {"ada": "bumbu_ada", "hampir habis": "bumbu_hampir_habis", "habis": "bumbu_habis"}
            status = status_map.get(best.get("status_bumbu") or "habis", "bumbu_habis")
            base.update(
                status=status, pantry_ids=[best["id"]], pantry_nama=best["nama"], stok_teks=best.get("status_bumbu"),
                di_pantry=status != "bumbu_habis", kurang=need if status == "bumbu_habis" else 0.0,
            )
            exp_state, _ = expiry_state(best)
            if exp_state == "dekat":
                base.update(kedaluwarsa_dekat=True, tanggal_kedaluwarsa=best.get("tanggal_kedaluwarsa"))
            return self._label(base)

        return self._match_cooking(base, matches, need, unit, nama)

    def _match_cooking(self, base: dict, matches: list[dict], need: float, unit: str, nama: str) -> dict:
        base["tipe"] = "bahan_masak"
        cooking = [m for m in matches if not is_bumbu(m.get("kategori"))]
        fresh = [m for m in cooking if expiry_state(m)[0] != "kedaluwarsa" and (m.get("jumlah") or 0) > 0]
        if not fresh:
            expired = [m for m in cooking if expiry_state(m)[0] == "kedaluwarsa"]
            if expired:
                base.update(status="kedaluwarsa", pantry_nama=expired[0]["nama"], pantry_ids=[m["id"] for m in expired])
            return self._label(base)

        total = 0.0
        comparable = False
        for item in fresh:
            converted = convert(float(item["jumlah"]), item["satuan"], unit, nama, self.imap)
            if converted is not None:
                total += converted
                comparable = True
        base.update(
            pantry_ids=[m["id"] for m in fresh], pantry_nama=fresh[0]["nama"],
            stok_teks=", ".join(format_qty(m["jumlah"], m["satuan"]) for m in fresh),
        )
        for item in fresh:
            state, _ = expiry_state(item)
            if state == "dekat":
                base.update(kedaluwarsa_dekat=True, tanggal_kedaluwarsa=item.get("tanggal_kedaluwarsa"))
        if not comparable:
            base.update(status="tidak_terbandingkan", di_pantry=True, kurang=0.0,
                        catatan="Satuan pantry berbeda & tidak bisa dikonversi otomatis")
            return self._label(base)
        enough, available, shortage = compare_stock(total, unit, need, unit, nama, self.imap)
        base["stok"] = round(available or 0.0, 2)
        if enough:
            base.update(status="cukup", di_pantry=True, kurang=0.0)
        else:
            base.update(status="kurang", di_pantry=True, kurang=round(shortage or 0.0, 2))
        return self._label(base)

    @staticmethod
    def _label(entry: dict) -> dict:
        entry["label"] = STATUS_LABEL.get(entry["status"], entry["status"])
        return entry

    # ------------------------------------------------------------ peringatan
    def alerts(self, pantry_items: list[dict]) -> dict[str, list[dict]]:
        result: dict[str, list[dict]] = {
            "kedaluwarsa": [], "hampir_kedaluwarsa": [], "bumbu_hampir_habis": [], "bumbu_habis": [], "stok_habis": [],
        }
        for item in pantry_items:
            state, days = expiry_state(item)
            if state == "kedaluwarsa":
                result["kedaluwarsa"].append({**item, "sisa_hari": days})
            elif state == "dekat":
                result["hampir_kedaluwarsa"].append({**item, "sisa_hari": days})
            if is_bumbu(item.get("kategori")):
                if item.get("status_bumbu") == "hampir habis":
                    result["bumbu_hampir_habis"].append(item)
                elif item.get("status_bumbu") == "habis":
                    result["bumbu_habis"].append(item)
            elif (item.get("jumlah") or 0) <= 0:
                result["stok_habis"].append(item)
        return result

    # ------------------------------------------------------------ kurangi stok
    def deduct_after_cooking(self, bahan: list[dict], pantry_items: list[dict] | None = None) -> list[dict]:
        """Kurangi stok bahan masak (bukan bumbu) sesuai takaran resep. Return daftar perubahan."""
        repo = self._require_repo()
        pantry_items = pantry_items if pantry_items is not None else repo.list()
        changes: list[dict] = []
        for ingredient in bahan:
            if is_bumbu(ingredient.get("kategori")):
                continue
            nama = ingredient.get("nama", "")
            remaining = float(ingredient.get("jumlah") or 0)
            unit = ingredient.get("satuan") or "g"
            matches = [
                p for p in pantry_items
                if not is_bumbu(p.get("kategori")) and self.imap.same_ingredient(p.get("nama", ""), nama)
                and (p.get("jumlah") or 0) > 0 and expiry_state(p)[0] != "kedaluwarsa"
            ]
            matches.sort(key=lambda p: _parse_date(p.get("tanggal_kedaluwarsa")) or date.max)
            for item in matches:
                if remaining <= 1e-6:
                    break
                available = convert(float(item["jumlah"]), item["satuan"], unit, nama, self.imap)
                if available is None:
                    changes.append({"nama": item["nama"], "pesan": "Satuan berbeda, tidak dikurangi otomatis"})
                    continue
                take = min(available, remaining)
                take_in_item_unit = convert(take, unit, item["satuan"], nama, self.imap) or 0.0
                new_qty = max(0.0, round(float(item["jumlah"]) - take_in_item_unit, 2))
                repo.update(item["id"], {"jumlah": new_qty})
                changes.append(
                    {"nama": item["nama"], "sebelum": float(item["jumlah"]), "sesudah": new_qty, "satuan": item["satuan"]}
                )
                item["jumlah"] = new_qty
                remaining -= take
        return changes


def build_tool(ctx: Any):
    from langchain_core.tools import tool

    tool_impl = PantryTool(ctx.client, ctx.user_id)

    @tool("pantry")
    def pantry(action: Literal["list", "match_recipe", "usable", "alerts", "detect_category", "lookup_product", "deduct"],
               payload: dict | None = None) -> Any:
        """Kelola pantry pengguna (Supabase): daftar, cocokkan bahan resep, bahan yang bisa dipakai, peringatan
        kedaluwarsa, deteksi kategori, info produk (Open Food Facts -> web search), kurangi stok."""
        payload = payload or {}
        if action == "list":
            return tool_impl.list_items(payload.get("kategori"))
        if action == "match_recipe":
            items = payload.get("pantry_items")
            return tool_impl.match_recipe(payload.get("bahan", []), items if items is not None else tool_impl.list_items())
        if action == "usable":
            return tool_impl.usable_for_pantry_only(payload.get("pantry_items") or tool_impl.list_items())
        if action == "alerts":
            return tool_impl.alerts(payload.get("pantry_items") or tool_impl.list_items())
        if action == "detect_category":
            return tool_impl.detect_category(payload.get("nama", ""))
        if action == "lookup_product":
            return tool_impl.lookup_product(payload.get("nama"), payload.get("barcode"))
        return tool_impl.deduct_after_cooking(payload.get("bahan", []), payload.get("pantry_items"))

    return pantry
