"""Tool budget_planner: estimasi harga bahan & biaya resep (Rupiah).

Urutan sumber harga:
  0. Harga beli terakhir pengguna (tabel user_prices; diisi saat item shopping list dicentang "sudah dibeli")
  a. CSV lokal data/harga_bahan.csv
  b. price_cache di Supabase (hasil Firecrawl, berlaku PRICE_CACHE_DAYS hari)
  c. Web search Firecrawl (keyless / API key opsional; + scrape bila perlu) -> ekstraksi harga oleh LLM
     -> simpan ke price_cache. Bila Firecrawl kena kuota/gagal -> langsung ke langkah d.
  d. Estimasi LLM (model utama -> model cadangan, label "estimasi");
     bila LLM juga gagal -> estimasi kasar lokal per kategori

Kemasan beli: kebutuhan belanja dibulatkan ke kemasan yang wajar (kolom kemasan_beli di CSV, mis. ayam 500 g,
bayam 1 ikat, minyak 1 liter; selain itu default per kategori), dan biaya belanja = harga kemasan itu.
"""
from __future__ import annotations

import csv
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from agents.schemas import CostBreakdown, CostItem, ExtractedPrice, PriceEstimateList
from database.repositories import PriceCacheRepository, UserPriceRepository
from services.firecrawl_client import FirecrawlClient, FirecrawlError
from services.llm import LLMUnavailableError, invoke_structured
from utils.config import KATEGORI_VALID, PRICE_CSV_PATH, SATUAN_VALID, get_settings
from utils.ingredient_map import IngredientMap, get_ingredient_map, normalize_name
from utils.prompts import PRICE_ESTIMATE_PROMPT, PRICE_EXTRACT_PROMPT
from utils.units import convert, format_number, format_rupiah

logger = logging.getLogger(__name__)

CSV_COLUMNS = ["nama", "kategori", "satuan", "jumlah_per_satuan_harga", "harga_rp", "kemasan_beli", "nama_kemasan",
               "sumber", "tanggal_update"]

# Kemasan beli default bila bahan tidak ada di CSV: (kategori, satuan) -> jumlah
DEFAULT_PACK = {
    ("protein", "g"): 250, ("sayur_buah", "g"): 250, ("karbohidrat", "g"): 500,
    ("bumbu_rempah", "g"): 100, ("pelengkap_saus", "g"): 200,
}
DEFAULT_PACK_ML = 200
DEFAULT_PACK_PCS = 1
FREE_INGREDIENTS = {"air"}

# Estimasi kasar terakhir (Rupiah per g/ml, atau per pcs)
ROUGH_PRICE = {
    "protein": (90.0, 4000.0),
    "sayur_buah": (18.0, 4000.0),
    "karbohidrat": (16.0, 3500.0),
    "bumbu_rempah": (45.0, 1500.0),
    "pelengkap_saus": (35.0, 3000.0),
}

# Pencarian Firecrawl yang gagal diingat sementara agar tidak menghabiskan kuota
_FIRECRAWL_MISSES: dict[str, float] = {}
_MISS_TTL = 6 * 3600
_MISS_LOCK = threading.Lock()

SOURCE_LABEL = {
    "csv": "CSV",
    "price_cache": "Firecrawl (cache)",
    "firecrawl": "Firecrawl",
    "estimasi": "Estimasi",
    "gratis": "Gratis",
    "harga_saya": "Harga beli Anda",
}


@dataclass
class PriceQuote:
    nama: str
    harga_rp: float
    jumlah_per_satuan_harga: float
    satuan: str
    sumber: str
    url: str | None = None
    catatan: str = ""
    kemasan: float | None = None   # kemasan beli (dalam `satuan`)
    nama_kemasan: str = ""

    @property
    def referensi(self) -> str:
        return f"{format_rupiah(self.harga_rp)} / {format_number(self.jumlah_per_satuan_harga, 1)} {self.satuan}"


def _num_str(value: Any) -> str:
    number = float(value)
    return str(int(number)) if number.is_integer() else f"{number:.2f}"


# ======================================================================= CSV harga
class PriceCSVStore:
    """CRUD sederhana untuk data/harga_bahan.csv (dipakai juga oleh menu Harga Bahan)."""

    _lock = threading.Lock()

    def __init__(self, path: Path | str = PRICE_CSV_PATH, imap: IngredientMap | None = None):
        self.path = Path(path)
        self.imap = imap or get_ingredient_map()

    def load(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self.path.open(encoding="utf-8") as handle:
            rows = []
            for row in csv.DictReader(handle):
                try:
                    rows.append(
                        {
                            "nama": (row.get("nama") or "").strip().lower(),
                            "kategori": (row.get("kategori") or "").strip(),
                            "satuan": (row.get("satuan") or "").strip(),
                            "jumlah_per_satuan_harga": float(row.get("jumlah_per_satuan_harga") or 0),
                            "harga_rp": float(row.get("harga_rp") or 0),
                            "kemasan_beli": float(row.get("kemasan_beli") or 0) or None,
                            "nama_kemasan": (row.get("nama_kemasan") or "").strip(),
                            "sumber": (row.get("sumber") or "").strip(),
                            "tanggal_update": (row.get("tanggal_update") or "").strip(),
                        }
                    )
                except ValueError:
                    continue
        return [r for r in rows if r["nama"]]

    @staticmethod
    def validate_row(row: dict) -> str | None:
        if not str(row.get("nama") or "").strip():
            return "Nama bahan wajib diisi"
        if row.get("kategori") not in KATEGORI_VALID:
            return f"Kategori '{row.get('kategori')}' tidak valid"
        if row.get("satuan") not in SATUAN_VALID:
            return f"Satuan '{row.get('satuan')}' harus g, ml, atau pcs"
        try:
            if float(row.get("jumlah_per_satuan_harga") or 0) <= 0:
                return "Jumlah per satuan harga harus > 0"
            if float(row.get("harga_rp") or -1) < 0:
                return "Harga tidak boleh negatif"
        except (TypeError, ValueError):
            return "Jumlah/harga harus berupa angka"
        return None

    def save(self, rows: list[dict]) -> None:
        cleaned = []
        seen = set()
        for row in rows:
            problem = self.validate_row(row)
            if problem:
                raise ValueError(f"{row.get('nama') or '(tanpa nama)'}: {problem}")
            name = str(row["nama"]).strip().lower()
            if name in seen:
                raise ValueError(f"Nama bahan duplikat: {name}")
            seen.add(name)
            cleaned.append(
                {
                    "nama": name,
                    "kategori": row["kategori"],
                    "satuan": row["satuan"],
                    "jumlah_per_satuan_harga": _num_str(row["jumlah_per_satuan_harga"]),
                    "harga_rp": _num_str(row["harga_rp"]),
                    "kemasan_beli": _num_str(row["kemasan_beli"]) if row.get("kemasan_beli") else "",
                    "nama_kemasan": (row.get("nama_kemasan") or "").strip(),
                    "sumber": (row.get("sumber") or "manual").strip(),
                    "tanggal_update": (row.get("tanggal_update") or date.today().isoformat()).strip(),
                }
            )
        cleaned.sort(key=lambda r: (KATEGORI_VALID.index(r["kategori"]), r["nama"]))
        with self._lock:
            tmp = self.path.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
                writer.writeheader()
                writer.writerows(cleaned)
            tmp.replace(self.path)

    _index_cache: dict[str, tuple[float, list[dict], dict[str, dict]]] = {}

    def _indexed(self) -> tuple[list[dict], dict[str, dict]]:
        """Baca CSV sekali lalu cache berdasarkan waktu modifikasi file."""
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return [], {}
        key = str(self.path)
        cached = self._index_cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1], cached[2]
        rows = self.load()
        index: dict[str, dict] = {}
        for row in rows:
            index.setdefault(row["nama"], row)
            index.setdefault(self.imap.canonical(row["nama"]), row)
        self._index_cache[key] = (mtime, rows, index)
        return rows, index

    def find(self, nama: str) -> dict | None:
        rows, index = self._indexed()
        target = self.imap.canonical(nama)
        if target in index:
            return index[target]
        for row in rows:
            if self.imap.same_ingredient(row["nama"], nama):
                return row
        return None


# ======================================================================= Budget planner
class BudgetPlanner:
    def __init__(self, client: Any = None, allow_firecrawl: bool = True, use_llm: bool = True, imap: IngredientMap | None = None,
                 user_id: str | None = None):
        settings = get_settings()
        self.imap = imap or get_ingredient_map()
        self.csv = PriceCSVStore(imap=self.imap)
        self.cache = PriceCacheRepository(client) if client is not None else None
        self.user_prices = UserPriceRepository(client, user_id) if client is not None and user_id else None
        self._user_rows: dict[str, dict] | None = None  # semua harga beli pengguna, dimuat sekali
        self.firecrawl = FirecrawlClient()
        self.allow_firecrawl = allow_firecrawl and self.firecrawl.ready
        self.use_llm = use_llm
        self.max_lookups = settings.firecrawl_max_lookups
        self._lookups_used = 0
        self._memo: dict[str, PriceQuote | None] = {}
        self.notes: list[str] = []

    # ------------------------------------------------------------ sumber 0/a/b/c
    def _from_user(self, nama: str) -> PriceQuote | None:
        if self.user_prices is None:
            return None
        if self._user_rows is None:
            try:
                self._user_rows = self.user_prices.all()
            except Exception as exc:  # noqa: BLE001 - tabel belum dibuat / gangguan: pakai sumber lain
                logger.info("Harga pribadi tidak bisa dibaca: %s", exc)
                self.user_prices = None
                return None
        row = self._user_rows.get(self.user_prices.key_for(nama))
        if not row or not row.get("jumlah") or row.get("harga_rp") is None:
            return None
        return PriceQuote(row.get("nama_bahan") or nama, float(row["harga_rp"]), float(row["jumlah"]), row["satuan"],
                          "harga_saya", catatan="harga beli terakhir Anda")

    def _from_csv(self, nama: str) -> PriceQuote | None:
        row = self.csv.find(nama)
        if not row:
            return None
        return PriceQuote(row["nama"], row["harga_rp"], row["jumlah_per_satuan_harga"], row["satuan"], "csv",
                          catatan=f"CSV ({row.get('tanggal_update')})", kemasan=row.get("kemasan_beli"),
                          nama_kemasan=row.get("nama_kemasan") or "")

    def _from_cache(self, nama: str) -> PriceQuote | None:
        if self.cache is None:
            return None
        try:
            row = self.cache.get_valid(nama)
        except Exception as exc:  # noqa: BLE001
            logger.warning("price_cache tidak bisa dibaca: %s", exc)
            return None
        if not row or not row.get("harga_rp") or not row.get("jumlah_per_satuan_harga"):
            return None
        return PriceQuote(row.get("nama_tampil") or nama, row["harga_rp"], row["jumlah_per_satuan_harga"], row["satuan"],
                          "price_cache", url=row.get("url_sumber"))

    def _from_firecrawl(self, nama: str) -> PriceQuote | None:
        if not self.allow_firecrawl or self._lookups_used >= self.max_lookups:
            return None
        key = self.imap.canonical(nama)
        with _MISS_LOCK:
            missed_at = _FIRECRAWL_MISSES.get(key)
        if missed_at and time.time() - missed_at < _MISS_TTL:
            return None
        self._lookups_used += 1
        try:
            query = f"harga {key} per kg hari ini di pasar Indonesia"
            results = self.firecrawl.search(query, limit=5)
            snippets: list[str] = []
            urls: list[str] = []
            for result in results:
                text = f"{result.get('title', '')}. {result.get('description', '')} {result.get('markdown', '')}"
                found = self.firecrawl.price_snippets(text, max_snippets=3)
                if found:
                    snippets.extend(f"[{result.get('url')}] {s}" for s in found)
                    urls.append(result.get("url", ""))
            if not snippets and results:
                markdown = self.firecrawl.scrape(results[0]["url"])
                snippets = [f"[{results[0]['url']}] {s}" for s in self.firecrawl.price_snippets(markdown)]
                urls = [results[0]["url"]]
            if not snippets:
                raise LookupError("tidak ada teks harga")
            extracted = invoke_structured(
                ExtractedPrice, PRICE_EXTRACT_PROMPT, {"bahan": key, "cuplikan": "\n".join(snippets[:12])[:6000]},
                temperature=0.0,
            )
            if not (extracted.ditemukan and extracted.harga_rp and extracted.jumlah_per_satuan_harga and extracted.satuan):
                raise LookupError("LLM tidak menemukan harga yang valid")
            if extracted.harga_rp <= 0:
                raise LookupError("harga tidak valid")
            quote = PriceQuote(key, float(extracted.harga_rp), float(extracted.jumlah_per_satuan_harga), extracted.satuan,
                               "firecrawl", url=extracted.url or (urls[0] if urls else None))
            if self.cache is not None:
                try:
                    self.cache.upsert(key, quote.satuan, quote.jumlah_per_satuan_harga, quote.harga_rp, quote.url)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Gagal menyimpan price_cache: %s", exc)
            return quote
        except LLMUnavailableError as exc:
            logger.warning("LLM gagal membaca harga dari web: %s", exc)
            return None
        except FirecrawlError as exc:
            # kuota habis / layanan gagal: jangan dianggap "tidak ditemukan", cukup lewati Firecrawl untuk run ini
            logger.warning("Firecrawl tidak tersedia (%s) — beralih ke estimasi LLM", exc)
            self.allow_firecrawl = False
            self.notes.append("Web search (Firecrawl) tidak tersedia; harga yang belum ada memakai estimasi.")
            return None
        except Exception as exc:  # noqa: BLE001
            logger.info("Firecrawl tidak menemukan harga %s: %s", key, exc)
            with _MISS_LOCK:
                _FIRECRAWL_MISSES[key] = time.time()
            return None

    def lookup_price(self, nama: str) -> PriceQuote | None:
        """Cari harga tanpa estimasi LLM (harga Anda -> CSV -> cache -> Firecrawl)."""
        key = self.imap.canonical(nama)
        if key in self._memo:
            return self._memo[key]
        quote = self._from_user(nama) or self._from_csv(nama) or self._from_cache(nama) or self._from_firecrawl(nama)
        self._memo[key] = quote
        return quote

    # ------------------------------------------------------------ sumber d
    def _llm_estimates(self, items: list[dict]) -> dict[str, PriceQuote]:
        if not items:
            return {}
        quotes: dict[str, PriceQuote] = {}
        if self.use_llm:
            lines = "\n".join(f"- {i['nama']} (kategori {i.get('kategori')}, dipakai {i['jumlah']:g} {i['satuan']})" for i in items)
            try:
                result = invoke_structured(PriceEstimateList, PRICE_ESTIMATE_PROMPT, {"daftar_bahan": lines}, temperature=0.1)
                by_name = {normalize_name(p.nama): p for p in result.items}
                for idx, item in enumerate(items):
                    est = by_name.get(normalize_name(item["nama"]))
                    if est is None and len(result.items) == len(items):
                        est = result.items[idx]
                    if est and est.harga_rp > 0:
                        quotes[item["nama"]] = PriceQuote(item["nama"], est.harga_rp, est.jumlah_per_satuan_harga, est.satuan,
                                                          "estimasi", catatan=est.alasan or "estimasi LLM")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Estimasi harga LLM gagal: %s", exc)
                self.notes.append("LLM tidak tersedia; sebagian harga memakai estimasi kasar lokal.")
        for item in items:
            if item["nama"] in quotes:
                continue
            per_unit, per_pcs = ROUGH_PRICE.get(item.get("kategori", ""), ROUGH_PRICE["pelengkap_saus"])
            if item["satuan"] == "pcs":
                quotes[item["nama"]] = PriceQuote(item["nama"], per_pcs, 1, "pcs", "estimasi", catatan="estimasi kasar lokal")
            else:
                quotes[item["nama"]] = PriceQuote(item["nama"], per_unit * 1000, 1000, item["satuan"], "estimasi",
                                                  catatan="estimasi kasar lokal")
        return quotes

    @staticmethod
    def _cost(qty: float, unit: str, quote: PriceQuote, nama: str, imap: IngredientMap) -> float | None:
        converted = convert(qty, unit, quote.satuan, nama, imap)
        if converted is None:
            return None
        return converted / quote.jumlah_per_satuan_harga * quote.harga_rp

    def price_of(self, nama: str, qty: float, unit: str) -> float | None:
        """Harga untuk jumlah tertentu (tanpa estimasi LLM). None bila harga tidak diketahui."""
        quote = self.lookup_price(nama)
        return self._cost(qty, unit, quote, nama, self.imap) if quote else None

    # ------------------------------------------------------------ kemasan beli
    def pack_for(self, nama: str, kategori: str, unit: str) -> tuple[float, str, str]:
        """(jumlah kemasan, satuan, nama kemasan) yang wajar untuk dibeli."""
        row = self.csv.find(nama)
        if row and row.get("kemasan_beli"):
            return float(row["kemasan_beli"]), row["satuan"], row.get("nama_kemasan") or ""
        if unit == "ml":
            return float(DEFAULT_PACK_ML), "ml", ""
        if unit == "pcs":
            return float(DEFAULT_PACK_PCS), "pcs", ""
        return float(DEFAULT_PACK.get((kategori, "g"), 250)), "g", ""

    def purchase_plan(self, nama: str, kategori: str, need_qty: float, need_unit: str,
                      quote: PriceQuote | None = None) -> dict:
        """Bulatkan kebutuhan ke kemasan beli. Return beli_jumlah, beli_satuan, kemasan, kebutuhan, harga (None = tak tahu)."""
        pack, unit, pack_name = self.pack_for(nama, kategori, need_unit)
        need = convert(need_qty, need_unit, unit, nama, self.imap)
        if need is None:  # satuan kemasan tidak bisa dikonversi -> kemasan default dalam satuan resep
            pack = float(DEFAULT_PACK_ML if need_unit == "ml" else DEFAULT_PACK_PCS if need_unit == "pcs"
                         else DEFAULT_PACK.get((kategori, "g"), 250))
            unit, pack_name, need = need_unit, "", float(need_qty)
        count = max(1, math.ceil(need / pack - 1e-9))
        buy = round(count * pack, 2)
        price = self._cost(buy, unit, quote, nama, self.imap) if quote is not None else None
        return {"beli_jumlah": buy, "beli_satuan": unit, "kemasan": f"{count} {pack_name}" if pack_name else "",
                "kebutuhan": round(need, 2), "harga": price}

    # ------------------------------------------------------------ utama
    def estimate(self, recipe: dict, pantry_check: list[dict] | None, budget: float | None, mode: str = "belanja") -> dict:
        """Hitung biaya per bahan, total, biaya belanja (yang perlu dibeli), dan bandingkan dengan budget."""
        bahan = recipe.get("bahan", [])
        checks = pantry_check or [{} for _ in bahan]
        rows: list[dict] = []
        pending: list[dict] = []

        for idx, item in enumerate(bahan):
            check = checks[idx] if idx < len(checks) else {}
            nama = item["nama"]
            jumlah = float(item["jumlah"])
            satuan = item["satuan"]
            if self.imap.canonical(nama) in FREE_INGREDIENTS or check.get("status") == "gratis":
                rows.append({"item": item, "check": check, "quote": PriceQuote(nama, 0, 1, satuan, "gratis")})
                continue
            quote = self.lookup_price(nama)
            if quote is not None and self._cost(jumlah, satuan, quote, nama, self.imap) is None:
                quote = None  # satuan tidak bisa dikonversi -> minta estimasi dalam satuan resep
            rows.append({"item": item, "check": check, "quote": quote})
            if quote is None:
                pending.append(item)

        estimates = self._llm_estimates(pending)
        cost_items: list[CostItem] = []
        for row in rows:
            item, check = row["item"], row["check"]
            quote = row["quote"] or estimates.get(item["nama"])
            if quote is None:
                quote = PriceQuote(item["nama"], 0, 1, item["satuan"], "estimasi", catatan="tidak ada data")
            jumlah = float(item["jumlah"])
            cost = self._cost(jumlah, item["satuan"], quote, item["nama"], self.imap) or 0.0
            if mode == "pantry":
                perlu_beli = 0.0
            elif check:
                perlu_beli = float(check.get("kurang") or 0.0) if check.get("status") != "gratis" else 0.0
            else:
                perlu_beli = jumlah
            plan: dict = {}
            belanja = 0.0
            if perlu_beli > 0:
                plan = self.purchase_plan(item["nama"], item["kategori"], perlu_beli, item["satuan"], quote)
                belanja = plan["harga"] if plan.get("harga") is not None else ((cost * perlu_beli / jumlah) if jumlah else 0.0)
            cost_items.append(
                CostItem(
                    nama=item["nama"], kategori=item["kategori"], jumlah=jumlah, satuan=item["satuan"],
                    harga_referensi=quote.referensi if quote.sumber != "gratis" else "-",
                    biaya_rp=round(cost), perlu_beli_jumlah=round(perlu_beli, 2), biaya_belanja_rp=round(belanja),
                    beli_jumlah=plan.get("beli_jumlah"), beli_satuan=plan.get("beli_satuan"),
                    kemasan=plan.get("kemasan") or "", kebutuhan=plan.get("kebutuhan"),
                    dari_pantry=bool(check.get("di_pantry")), sumber=quote.sumber, url_sumber=quote.url,
                )
            )

        total = sum(c.biaya_rp for c in cost_items)
        total_belanja = sum(c.biaya_belanja_rp for c in cost_items)
        porsi = max(1, int(recipe.get("porsi") or 1))
        breakdown = CostBreakdown(
            items=cost_items,
            total_rp=round(total),
            total_belanja_rp=round(total_belanja),
            nilai_pantry_rp=round(total - total_belanja),
            per_porsi_rp=round(total / porsi),
            mode="pantry" if mode == "pantry" else "belanja",
        )
        if mode != "pantry" and budget:
            breakdown.budget_rp = float(budget)
            breakdown.dalam_budget = total_belanja <= float(budget)
            breakdown.selisih_rp = round(float(budget) - total_belanja)
        estimasi = [c.nama for c in cost_items if c.sumber == "estimasi"]
        notes = []
        if mode == "pantry":
            notes.append("Mode pantry: tidak ada belanja; angka di atas adalah estimasi nilai bahan pantry yang terpakai.")
        else:
            notes.append("Budget dibandingkan dengan biaya belanja: bahan yang belum ada/kurang di pantry, "
                         "dibulatkan ke kemasan beli yang wajar.")
        if estimasi:
            notes.append("Harga berlabel 'estimasi': " + ", ".join(estimasi) + ".")
        notes.extend(dict.fromkeys(self.notes))
        breakdown.catatan = " ".join(notes)
        return breakdown.model_dump()

    def prefetch(self, items: list[dict]) -> None:
        """Siapkan harga banyak bahan sekaligus; yang tidak ditemukan diestimasi LLM dalam SATU panggilan."""
        pending = []
        for item in items:
            quote = self.lookup_price(item["nama"])
            if quote is None or self._cost(float(item["jumlah"]), item["satuan"], quote, item["nama"], self.imap) is None:
                pending.append(item)
        for nama, quote in self._llm_estimates(pending).items():
            self._memo[self.imap.canonical(nama)] = quote

    def item_cost(self, item: dict, allow_estimate: bool = True) -> tuple[float, str]:
        """Biaya satu bahan (untuk membandingkan kandidat substitusi). Return (biaya, sumber)."""
        quote = self.lookup_price(item["nama"])
        cost = self._cost(float(item["jumlah"]), item["satuan"], quote, item["nama"], self.imap) if quote else None
        if cost is not None:
            return cost, quote.sumber
        if not allow_estimate:
            return 0.0, "tidak ada"
        est = self._llm_estimates([item]).get(item["nama"])
        cost = self._cost(float(item["jumlah"]), item["satuan"], est, item["nama"], self.imap) if est else None
        return (cost or 0.0), "estimasi"


def build_tool(ctx: Any):
    from langchain_core.tools import tool

    @tool("budget_planner")
    def budget_planner(recipe: dict, pantry_check: list[dict] | None = None, budget: float | None = None,
                       mode: str = "belanja") -> dict:
        """Estimasi harga bahan dalam Rupiah (CSV -> cache Supabase -> web search Firecrawl -> estimasi LLM),
        hitung total biaya & biaya belanja, lalu bandingkan dengan budget."""
        planner = BudgetPlanner(ctx.client, allow_firecrawl=ctx.allow_firecrawl, user_id=ctx.user_id)
        return planner.estimate(recipe, pantry_check, budget, mode)

    return budget_planner
