"""Klien API eksternal gratis — semuanya TANPA pendaftaran/API key pribadi.

- TheMealDB      : referensi resep (kunci uji publik "1")
- USDA FoodData  : nutrisi per 100 g (kunci publik bawaan DEMO_KEY, tanpa daftar/email)
- wger           : nutrisi per 100 g (endpoint publik tanpa autentikasi) — cadangan USDA
- Open Food Facts: info produk/kemasan (tanpa key; pencarian nama via Search-a-licious)
- openFDA        : data recall pangan (tanpa key)

Bila API kena batas kuota (429/403), API itu "didinginkan" sementara (Cooldown) supaya
aplikasi langsung pindah ke fallback tanpa membuang waktu menunggu.
"""
from __future__ import annotations

import difflib
import json
import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from utils.config import CACHE_DIR, USDA_DEMO_KEY, get_settings
from utils.retry import Cooldown, NonRetryableError, http_request, status_of

logger = logging.getLogger(__name__)


class JsonDiskCache:
    """Cache JSON sederhana di disk agar hemat kuota API (dipakai bersama semua pengguna)."""

    def __init__(self, name: str, ttl_seconds: int):
        self.path = Path(CACHE_DIR) / f"{name}.json"
        self.ttl = ttl_seconds
        self._lock = threading.Lock()
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._data is None:
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                self._data = {}
        return self._data

    def get(self, key: str) -> Any | None:
        with self._lock:
            entry = self._load().get(key)
        if not entry:
            return None
        if time.time() - entry.get("ts", 0) > self.ttl:
            return None
        return entry.get("value")

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            data = self._load()
            data[key] = {"ts": time.time(), "value": value}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.path)
            except OSError as exc:
                logger.warning("Gagal menulis cache %s: %s", self.path, exc)

    def clear(self) -> None:
        with self._lock:
            self._data = {}
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass


class ApiUnavailableError(RuntimeError):
    """API sedang tidak bisa dipakai (kuota habis / didinginkan)."""


def _headers() -> dict[str, str]:
    return {"User-Agent": get_settings().user_agent, "Accept": "application/json"}


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _plausible(values: dict[str, float]) -> bool:
    """Tolak data aneh: kalori 0 tanpa makro, kalori > 900/100 g, atau makro > 100 g."""
    kcal = values.get("kalori_kkal", 0)
    macros = values.get("protein_g", 0) + values.get("lemak_g", 0) + values.get("karbohidrat_g", 0)
    if kcal <= 0 and macros <= 0:
        return False
    return kcal <= 900 and macros <= 105


# ======================================================================= TheMealDB
class TheMealDBClient:
    BASE_URL = "https://www.themealdb.com/api/json/v1/1"

    def __init__(self, timeout: int | None = None):
        self.timeout = timeout or get_settings().http_timeout

    def _get(self, path: str, params: dict) -> dict:
        response = http_request("GET", f"{self.BASE_URL}/{path}", params=params, timeout=self.timeout,
                                headers=_headers(), max_attempts=3)
        return response.json() or {}

    def filter_by_ingredient(self, ingredient: str) -> list[dict]:
        key = ingredient.strip().lower().replace(" ", "_")
        return self._get("filter.php", {"i": key}).get("meals") or []

    def filter_by_area(self, area: str) -> list[dict]:
        return self._get("filter.php", {"a": area}).get("meals") or []

    def filter_by_category(self, category: str) -> list[dict]:
        return self._get("filter.php", {"c": category}).get("meals") or []

    def search_by_name(self, name: str) -> list[dict]:
        return self._get("search.php", {"s": name}).get("meals") or []

    def lookup(self, meal_id: str) -> dict | None:
        meals = self._get("lookup.php", {"i": meal_id}).get("meals") or []
        return meals[0] if meals else None

    @staticmethod
    def ingredients_of(meal: dict) -> list[tuple[str, str]]:
        items = []
        for idx in range(1, 21):
            name = (meal.get(f"strIngredient{idx}") or "").strip()
            measure = (meal.get(f"strMeasure{idx}") or "").strip()
            if name:
                items.append((name, measure))
        return items

    def ping(self) -> tuple[bool, str]:
        meals = self.search_by_name("chicken")
        return bool(meals), f"{len(meals)} resep contoh ditemukan (kunci uji publik)"


# ======================================================================= USDA FoodData Central (DEMO_KEY)
_NUTRIENT_IDS = {
    "kalori_kkal": (1008, 2047, 2048),
    "protein_g": (1003,),
    "lemak_g": (1004,),
    "karbohidrat_g": (1005,),
    "serat_g": (1079,),
}


class USDAClient:
    """USDA FoodData Central dengan kunci publik DEMO_KEY (tanpa daftar). Kuotanya kecil per IP,
    jadi hasil di-cache 90 hari dan API didinginkan 1 jam bila kena batas."""

    BASE_URL = "https://api.nal.usda.gov/fdc/v1"
    _cache = JsonDiskCache("usda_nutrisi", ttl_seconds=60 * 60 * 24 * 90)
    cooldown = Cooldown()

    def __init__(self, timeout: int | None = None):
        self.api_key = USDA_DEMO_KEY
        self.timeout = timeout or get_settings().http_timeout

    @staticmethod
    def _extract(food: dict) -> dict[str, float]:
        values: dict[str, float] = {}
        by_id: dict[int, dict] = {}
        for nutrient in food.get("foodNutrients") or []:
            nid = nutrient.get("nutrientId") or (nutrient.get("nutrient") or {}).get("id")
            if nid is not None:
                by_id[int(nid)] = nutrient
        for key, ids in _NUTRIENT_IDS.items():
            for nid in ids:
                item = by_id.get(nid)
                if not item:
                    continue
                unit = str(item.get("unitName") or (item.get("nutrient") or {}).get("unitName") or "").upper()
                if key == "kalori_kkal" and unit and unit != "KCAL":
                    continue
                value = item.get("value", item.get("amount"))
                if value is not None:
                    values[key] = float(value)
                    break
        if "kalori_kkal" not in values and {"protein_g", "lemak_g", "karbohidrat_g"} <= values.keys():
            values["kalori_kkal"] = 4 * values["protein_g"] + 9 * values["lemak_g"] + 4 * values["karbohidrat_g"]
        for key in _NUTRIENT_IDS:
            values.setdefault(key, 0.0)
        return values

    def nutrients_per_100g(self, query: str) -> dict | None:
        """Return {'deskripsi', 'fdc_id', 'per_100g': {...}} atau None. Raise ApiUnavailableError bila didinginkan."""
        key = query.strip().lower()
        if not key:
            return None
        cached = self._cache.get(key)
        if cached is not None:
            return cached or None
        if self.cooldown.active():
            raise ApiUnavailableError("USDA DEMO_KEY sedang kena batas kuota")
        payload = {"query": key, "pageSize": 5, "dataType": ["Foundation", "SR Legacy"]}
        try:
            response = http_request(
                "POST", f"{self.BASE_URL}/foods/search", params={"api_key": self.api_key}, json=payload,
                timeout=self.timeout, headers=_headers(), max_attempts=2, retry_on_429=False,
            )
        except Exception as exc:
            if status_of(exc) in (429, 403):
                self.cooldown.trigger(3600)
            raise
        result: dict | None = None
        for food in (response.json() or {}).get("foods") or []:
            values = self._extract(food)
            if _plausible(values):
                result = {"deskripsi": food.get("description", ""), "fdc_id": food.get("fdcId"), "per_100g": values}
                break
        self._cache.set(key, result or {})
        return result

    def ping(self) -> tuple[bool, str]:
        data = self.nutrients_per_100g("rice white long grain raw")
        if data:
            return True, f"OK (DEMO_KEY) — {data['deskripsi']} {data['per_100g']['kalori_kkal']:.0f} kkal/100 g"
        return False, "Tidak ada data"


# ======================================================================= wger (tanpa autentikasi)
class WgerClient:
    """Database bahan wger.de: endpoint publik /api/v2/ingredientinfo/ (tanpa key, ±120 permintaan/menit)."""

    BASE_URL = "https://wger.de/api/v2"
    _cache = JsonDiskCache("wger_nutrisi", ttl_seconds=60 * 60 * 24 * 60)
    cooldown = Cooldown()

    FIELD_MAP = {
        "kalori_kkal": ("energy", "energy_kcal", "calories"),
        "protein_g": ("protein", "proteins"),
        "lemak_g": ("fat", "fats"),
        "karbohidrat_g": ("carbohydrates", "carbohydrate", "carbs"),
        "serat_g": ("fiber", "fibres", "fibre"),
    }

    def __init__(self, timeout: int | None = None):
        self.timeout = timeout or get_settings().http_timeout

    @classmethod
    def parse_item(cls, item: dict) -> dict[str, float]:
        values: dict[str, float] = {}
        for key, names in cls.FIELD_MAP.items():
            for name in names:
                if item.get(name) not in (None, ""):
                    values[key] = _to_float(item.get(name))
                    break
            values.setdefault(key, 0.0)
        return values

    @staticmethod
    def best_match(query: str, results: list[dict]) -> dict | None:
        """Pilih hasil yang namanya paling mirip query dan nilainya masuk akal."""
        scored = []
        q = query.lower()
        for item in results:
            name = str(item.get("name") or "").lower()
            values = WgerClient.parse_item(item)
            if not name or not _plausible(values):
                continue
            score = difflib.SequenceMatcher(None, q, name).ratio()
            if name.startswith(q.split()[0]):
                score += 0.2
            scored.append((score, item, values))
        if not scored:
            return None
        scored.sort(key=lambda s: s[0], reverse=True)
        score, item, values = scored[0]
        if score < 0.35:
            return None
        return {"deskripsi": item.get("name", ""), "wger_id": item.get("id"), "per_100g": values}

    def nutrients_per_100g(self, query: str) -> dict | None:
        key = query.strip().lower()
        for word in ("raw", "fresh", "whole"):
            key = key.replace(f" {word}", "")
        key = key.strip()
        if not key:
            return None
        cached = self._cache.get(key)
        if cached is not None:
            return cached or None
        if self.cooldown.active():
            raise ApiUnavailableError("wger sedang kena batas kuota")
        try:
            response = http_request(
                "GET", f"{self.BASE_URL}/ingredientinfo/",
                params={"name__search": key, "language__code": "en", "limit": 15},
                timeout=self.timeout, headers=_headers(), max_attempts=2, retry_on_429=False,
            )
        except Exception as exc:
            if status_of(exc) in (429, 403):
                self.cooldown.trigger(600)
            raise
        payload = response.json() or {}
        results = payload.get("results") if isinstance(payload, dict) else payload
        result = self.best_match(key, results or [])
        self._cache.set(key, result or {})
        return result

    def ping(self) -> tuple[bool, str]:
        data = self.nutrients_per_100g("rice")
        if data:
            return True, f"OK — {data['deskripsi']} {data['per_100g']['kalori_kkal']:.0f} kkal/100 g"
        return False, "Tidak ada data"


# ======================================================================= Open Food Facts
def _text(value: Any) -> str:
    """Field Search-a-licious bisa berupa str, list, atau dict per bahasa."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ", ".join(_text(v) for v in value if v)
    if isinstance(value, dict):
        for key in ("main", "id", "en"):
            if value.get(key):
                return _text(value[key])
        return next((_text(v) for v in value.values() if v), "")
    return str(value)


class OpenFoodFactsClient:
    BASE_URL = "https://world.openfoodfacts.org"
    SEARCH_URL = "https://search.openfoodfacts.org/search"

    def __init__(self, timeout: int | None = None):
        self.timeout = timeout or get_settings().http_timeout

    def product_by_barcode(self, barcode: str) -> dict | None:
        code = "".join(ch for ch in barcode if ch.isdigit())
        if not code:
            return None
        response = http_request(
            "GET", f"{self.BASE_URL}/api/v2/product/{code}.json", timeout=self.timeout, headers=_headers(),
            raise_for_status=False, max_attempts=2,
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise NonRetryableError(f"Open Food Facts HTTP {response.status_code}", status_code=response.status_code)
        data = response.json() or {}
        if data.get("status") != 1:
            return None
        return self.summarize(data.get("product") or {})

    def search(self, name: str, limit: int = 3) -> list[dict]:
        """Pencarian teks penuh: Search-a-licious (baru) -> /cgi/search.pl (lama)."""
        errors = []
        try:
            response = http_request(
                "GET", self.SEARCH_URL,
                params={"q": name, "page_size": limit, "langs": "id,en"},
                timeout=self.timeout, headers=_headers(), max_attempts=2,
            )
            payload = response.json() or {}
            hits = payload.get("hits") or payload.get("products") or []
            products = [self.summarize(p) for p in hits if isinstance(p, dict)]
            products = [p for p in products if p["nama_produk"]]
            if products:
                return products[:limit]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"search-a-licious: {exc}")
        try:
            params = {
                "search_terms": name, "search_simple": 1, "action": "process", "json": 1, "page_size": limit,
                "fields": "product_name,brands,categories,allergens_tags,nutriscore_grade,nutriments,code",
            }
            response = http_request("GET", f"{self.BASE_URL}/cgi/search.pl", params=params, timeout=self.timeout,
                                    headers=_headers(), max_attempts=2)
            products = [self.summarize(p) for p in (response.json() or {}).get("products") or []]
            return [p for p in products if p["nama_produk"]][:limit]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"cgi/search.pl: {exc}")
        raise RuntimeError("Pencarian Open Food Facts gagal: " + " | ".join(e[:120] for e in errors))

    @staticmethod
    def summarize(product: dict) -> dict:
        nutriments = product.get("nutriments") or {}
        allergens = [str(a).split(":", 1)[-1].replace("-", " ") for a in (product.get("allergens_tags") or [])]
        return {
            "nama_produk": _text(product.get("product_name")) or _text(product.get("product_name_id")),
            "merek": _text(product.get("brands")),
            "barcode": _text(product.get("code")),
            "kategori_produk": _text(product.get("categories"))[:150],
            "alergen": allergens,
            "nutriscore": _text(product.get("nutriscore_grade")).upper(),
            "kalori_100g": nutriments.get("energy-kcal_100g"),
            "protein_100g": nutriments.get("proteins_100g"),
            "lemak_100g": nutriments.get("fat_100g"),
            "karbohidrat_100g": nutriments.get("carbohydrates_100g"),
            "sumber": "Open Food Facts",
        }

    def ping(self) -> tuple[bool, str]:
        product = self.product_by_barcode("737628064502")
        return (True, f"OK — contoh produk: {product['nama_produk']}") if product else (False, "Produk uji tidak ditemukan")


# ======================================================================= openFDA (recall pangan)
class OpenFDAClient:
    BASE_URL = "https://api.fda.gov/food/enforcement.json"
    cooldown = Cooldown()

    def __init__(self, timeout: int | None = None):
        self.timeout = timeout or get_settings().http_timeout

    def food_recalls(self, term: str, days: int = 365, limit: int = 3) -> list[dict]:
        term = term.replace('"', "").strip()
        if not term:
            return []
        if self.cooldown.active():
            raise ApiUnavailableError("openFDA sedang kena batas kuota")
        end = date.today()
        start = end - timedelta(days=days)
        search = f'product_description:"{term}" AND recall_initiation_date:[{start:%Y%m%d} TO {end:%Y%m%d}]'
        params: dict[str, Any] = {"search": search, "limit": limit, "sort": "recall_initiation_date:desc"}
        response = http_request("GET", self.BASE_URL, params=params, timeout=self.timeout, headers=_headers(),
                                raise_for_status=False, max_attempts=2, retry_on_429=False)
        if response.status_code == 404:  # openFDA: 404 = tidak ada hasil
            return []
        if response.status_code in (429, 403):
            self.cooldown.trigger(3600)
        if response.status_code >= 400:
            raise NonRetryableError(f"openFDA HTTP {response.status_code}", status_code=response.status_code)
        recalls = []
        for item in (response.json() or {}).get("results") or []:
            raw_date = str(item.get("recall_initiation_date") or "")
            tanggal = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 else raw_date
            recalls.append({
                "produk": (item.get("product_description") or "")[:200],
                "alasan": (item.get("reason_for_recall") or "")[:300],
                "tanggal": tanggal,
                "status": item.get("status") or "",
                "klasifikasi": item.get("classification") or "",
                "perusahaan": item.get("recalling_firm") or "",
            })
        return recalls

    def ping(self) -> tuple[bool, str]:
        response = http_request("GET", self.BASE_URL, params={"limit": 1}, timeout=self.timeout, headers=_headers(),
                                max_attempts=2)
        total = ((response.json() or {}).get("meta") or {}).get("results", {}).get("total")
        return True, f"OK (tanpa key) — total data recall: {total}"
