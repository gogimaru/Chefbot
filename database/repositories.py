"""Repository per tabel. Setiap query untuk tabel per-pengguna SELALU difilter user_id.

RLS di Supabase memberi lapisan keamanan kedua: walaupun filter terlupa,
pengguna tetap hanya bisa mengakses barisnya sendiri.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from utils.config import KATEGORI_BAHAN_MASAK, KATEGORI_BUMBU, get_settings
from utils.ingredient_map import get_ingredient_map, normalize_name
from utils.units import convert

logger = logging.getLogger(__name__)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _missing_column(exc: Exception, columns: tuple[str, ...]) -> bool:
    """Kolom baru belum ada karena database/schema.sql terbaru belum dijalankan (PGRST204 / 42703)."""
    text = str(exc)
    return any(col in text for col in columns) and ("PGRST204" in text or "42703" in text or "column" in text.lower())


class BaseRepository:
    table_name: str = ""

    def __init__(self, client: Any, user_id: str):
        if not user_id:
            raise ValueError("user_id wajib diisi (pengguna harus login)")
        self.client = client
        self.user_id = user_id

    @property
    def table(self):
        return self.client.table(self.table_name)


# ======================================================================= Profil
DEFAULT_ALAT = ["kompor", "wajan", "panci", "rice cooker"]   # kolom lama alat_masak (tidak dipakai lagi)


class ProfileRepository(BaseRepository):
    table_name = "user_profile"

    def get(self) -> dict:
        response = self.table.select("*").eq("user_id", self.user_id).limit(1).execute()
        rows = response.data or []
        if rows:
            row = rows[0]
            row["alergi"] = row.get("alergi") or []
            row["alat_masak"] = row.get("alat_masak") or []
            row["pantangan"] = row.get("pantangan") or ""
            row["keterbatasan"] = row.get("keterbatasan") or []
            return row
        return {"user_id": self.user_id, "alergi": [], "pantangan": "", "keterbatasan": [], "alat_masak": [],
                "_baru": True}

    def upsert(self, alergi: list[str], pantangan: str, keterbatasan: list[str] | None = None) -> dict:
        payload = {
            "user_id": self.user_id,
            "alergi": sorted(set(alergi)),
            "pantangan": (pantangan or "").strip(),
            "keterbatasan": list(dict.fromkeys(k.strip() for k in (keterbatasan or []) if k and k.strip())),
        }
        try:
            response = self.table.upsert(payload, on_conflict="user_id").execute()
        except Exception as exc:  # noqa: BLE001
            if not _missing_column(exc, ("keterbatasan",)):
                raise
            raise RuntimeError("Kolom 'keterbatasan' belum ada. Jalankan ulang database/schema.sql di Supabase "
                               "(SQL Editor), lalu simpan lagi.") from exc
        return (response.data or [payload])[0]


# ======================================================================= Pantry
class PantryRepository(BaseRepository):
    table_name = "pantry"

    @staticmethod
    def normalize_row(row: dict) -> dict:
        row["jumlah"] = _num(row.get("jumlah"))
        return row

    def list(self, kategori: str | None = None) -> list[dict]:
        query = self.table.select("*").eq("user_id", self.user_id)
        if kategori:
            query = query.eq("kategori", kategori)
        response = query.order("nama").execute()
        return [self.normalize_row(r) for r in (response.data or [])]

    def get(self, item_id: str) -> dict | None:
        response = self.table.select("*").eq("user_id", self.user_id).eq("id", item_id).limit(1).execute()
        rows = response.data or []
        return self.normalize_row(rows[0]) if rows else None

    @staticmethod
    def build_payload(
        nama: str,
        kategori: str,
        jumlah: float | None = None,
        satuan: str | None = None,
        status_bumbu: str | None = None,
        tanggal_kedaluwarsa: str | None = None,
        catatan: str | None = None,
        info_produk: dict | None = None,
    ) -> dict:
        """Susun payload sesuai aturan kategori (bahan masak vs bumbu)."""
        payload: dict[str, Any] = {"nama": nama.strip().lower(), "kategori": kategori, "catatan": catatan or None}
        if kategori in KATEGORI_BAHAN_MASAK:
            if jumlah is None or satuan not in ("g", "ml", "pcs"):
                raise ValueError("Bahan masak wajib punya jumlah dan satuan (g/ml/pcs)")
            payload.update(
                jumlah=round(float(jumlah), 2), satuan=satuan, status_bumbu=None,
                tanggal_kedaluwarsa=tanggal_kedaluwarsa or None,
            )
        elif kategori in KATEGORI_BUMBU:
            payload.update(
                jumlah=None, satuan=None, status_bumbu=status_bumbu or "ada",
                tanggal_kedaluwarsa=tanggal_kedaluwarsa or None,
            )
        else:
            raise ValueError(f"Kategori tidak valid: {kategori}")
        if info_produk is not None:
            payload["info_produk"] = info_produk
        return payload

    def add(self, payload: dict) -> dict:
        data = {**payload, "user_id": self.user_id}
        response = self.table.insert(data).execute()
        return self.normalize_row((response.data or [data])[0])

    def update(self, item_id: str, fields: dict) -> dict | None:
        fields = {k: v for k, v in fields.items() if k not in ("id", "user_id", "created_at", "updated_at")}
        response = self.table.update(fields).eq("user_id", self.user_id).eq("id", item_id).execute()
        rows = response.data or []
        return self.normalize_row(rows[0]) if rows else None

    def delete(self, item_id: str) -> None:
        self.table.delete().eq("user_id", self.user_id).eq("id", item_id).execute()

    def add_or_merge(self, payload: dict) -> dict:
        """Tambah bahan; bila bahan yang sama sudah ada, gabungkan stok/statusnya."""
        imap = get_ingredient_map()
        for item in self.list(payload["kategori"]):
            if not imap.same_ingredient(item["nama"], payload["nama"]):
                continue
            if payload["kategori"] in KATEGORI_BUMBU:
                return self.update(item["id"], {"status_bumbu": payload.get("status_bumbu") or "ada"}) or item
            converted = convert(payload["jumlah"], payload["satuan"], item["satuan"], item["nama"], imap)
            if converted is not None and item.get("jumlah") is not None:
                fields: dict[str, Any] = {"jumlah": round(float(item["jumlah"]) + converted, 2)}
                if payload.get("tanggal_kedaluwarsa"):
                    fields["tanggal_kedaluwarsa"] = payload["tanggal_kedaluwarsa"]
                return self.update(item["id"], fields) or item
        return self.add(payload)


# ======================================================================= Shopping list
class ShoppingListRepository(BaseRepository):
    table_name = "shopping_list"

    @staticmethod
    def normalize_row(row: dict) -> dict:
        row["jumlah"] = _num(row.get("jumlah"))
        row["estimasi_harga_rp"] = _num(row.get("estimasi_harga_rp")) or 0.0
        return row

    def list(self) -> list[dict]:
        response = (
            self.table.select("*").eq("user_id", self.user_id).order("sudah_dibeli").order("kategori").order("nama").execute()
        )
        return [self.normalize_row(r) for r in (response.data or [])]

    NEW_COLUMNS = ("kemasan", "kebutuhan")

    def _write(self, data: dict, item_id: str | None = None) -> list[dict]:
        """Insert/update; bila kolom baru (kemasan/kebutuhan) belum ada di database, simpan tanpa kolom itu."""
        def run(payload: dict) -> list[dict]:
            if item_id is None:
                return self.table.insert(payload).execute().data or []
            return self.table.update(payload).eq("user_id", self.user_id).eq("id", item_id).execute().data or []
        try:
            return run(data)
        except Exception as exc:  # noqa: BLE001
            if not _missing_column(exc, self.NEW_COLUMNS):
                raise
            return run({k: v for k, v in data.items() if k not in self.NEW_COLUMNS})

    def add(self, item: dict) -> dict:
        jumlah = round(float(item["jumlah"]), 2) if item.get("jumlah") else None
        data = {
            "user_id": self.user_id,
            "nama": item["nama"].strip().lower(),
            "kategori": item["kategori"],
            "jumlah": jumlah,
            "satuan": item.get("satuan") if item.get("jumlah") else None,
            "estimasi_harga_rp": round(float(item.get("estimasi_harga_rp") or 0), 2),
            "alasan": item.get("alasan"),
            "sumber_resep": item.get("sumber_resep"),
            "sudah_dibeli": bool(item.get("sudah_dibeli", False)),
            "kemasan": item.get("kemasan") or None,
            "kebutuhan": round(float(item["kebutuhan"]), 2) if item.get("kebutuhan") else jumlah,
        }
        rows = self._write(data)
        return self.normalize_row((rows or [data])[0])

    def add_many(self, items: list[dict], sumber_resep: str | None = None) -> tuple[int, int]:
        """Simpan banyak item; gabungkan dengan item belum dibeli yang sama. Return (baru, digabung)."""
        imap = get_ingredient_map()
        existing = [row for row in self.list() if not row.get("sudah_dibeli")]
        added = merged = 0
        for item in items:
            match = next((row for row in existing if imap.same_ingredient(row["nama"], item["nama"])), None)
            if match:
                fields = self._merge_fields(match, item, imap)
                if fields:
                    self.update(match["id"], fields)
                    match.update(fields)
                merged += 1
            else:
                existing.append(self.add({**item, "sumber_resep": sumber_resep}))
                added += 1
        return added, merged

    @staticmethod
    def _merge_fields(match: dict, item: dict, imap: Any) -> dict[str, Any]:
        """Gabung item baru ke item yang sama. Bila kemasan yang sudah ada masih cukup, cukup catat kebutuhannya."""
        if not (item.get("jumlah") and match.get("jumlah") and match.get("satuan")):
            if item.get("jumlah") and not match.get("jumlah"):
                return {"jumlah": round(float(item["jumlah"]), 2), "satuan": item.get("satuan"),
                        "kemasan": item.get("kemasan") or None,
                        "estimasi_harga_rp": round(float(item.get("estimasi_harga_rp") or 0), 2)}
            return {"estimasi_harga_rp": round(match["estimasi_harga_rp"] + float(item.get("estimasi_harga_rp") or 0), 2)}
        unit = match["satuan"]
        new_buy = convert(item["jumlah"], item["satuan"], unit, match["nama"], imap)
        new_need = convert(item.get("kebutuhan") or item["jumlah"], item["satuan"], unit, match["nama"], imap)
        if new_buy is None or new_need is None:
            return {"estimasi_harga_rp": round(match["estimasi_harga_rp"] + float(item.get("estimasi_harga_rp") or 0), 2)}
        need = float(_num(match.get("kebutuhan")) or match["jumlah"]) + new_need
        if need <= match["jumlah"] + 1e-6:  # kemasan yang sudah ada di daftar masih cukup
            return {"kebutuhan": round(need, 2)}
        fields: dict[str, Any] = {
            "jumlah": round(match["jumlah"] + new_buy, 2), "kebutuhan": round(need, 2),
            "estimasi_harga_rp": round(match["estimasi_harga_rp"] + float(item.get("estimasi_harga_rp") or 0), 2),
        }
        old_pack, add_pack = _split_pack(match.get("kemasan")), _split_pack(item.get("kemasan"))
        if old_pack and add_pack and old_pack[1] == add_pack[1]:
            fields["kemasan"] = f"{_fmt_count(old_pack[0] + add_pack[0])} {old_pack[1]}"
        else:
            fields["kemasan"] = None
        return fields

    def update(self, item_id: str, fields: dict) -> dict | None:
        fields = {k: v for k, v in fields.items() if k not in ("id", "user_id", "created_at", "updated_at")}
        rows = self._write(fields, item_id)
        return self.normalize_row(rows[0]) if rows else None

    def delete(self, item_id: str) -> None:
        self.table.delete().eq("user_id", self.user_id).eq("id", item_id).execute()

    def delete_many(self, item_ids: list[str]) -> None:
        if item_ids:
            self.table.delete().eq("user_id", self.user_id).in_("id", item_ids).execute()


# ======================================================================= Riwayat resep
class RecipeHistoryRepository(BaseRepository):
    table_name = "recipe_history"

    def list(self, limit: int = 100) -> list[dict]:
        """Resep favorit di atas, lalu yang terbaru."""
        query = self.table.select("*").eq("user_id", self.user_id)
        try:
            rows = query.order("favorit", desc=True).order("created_at", desc=True).limit(limit).execute().data or []
        except Exception as exc:  # noqa: BLE001 - kolom favorit belum ada: urut tanggal saja
            if not _missing_column(exc, ("favorit",)):
                raise
            rows = (self.table.select("*").eq("user_id", self.user_id).order("created_at", desc=True)
                    .limit(limit).execute().data or [])
        return rows

    def set_favorite(self, record_id: str, favorit: bool) -> None:
        try:
            self.table.update({"favorit": bool(favorit)}).eq("user_id", self.user_id).eq("id", record_id).execute()
        except Exception as exc:  # noqa: BLE001
            if _missing_column(exc, ("favorit",)):
                raise RuntimeError("Kolom favorit belum ada. Jalankan ulang database/schema.sql di Supabase.") from exc
            raise

    def get(self, record_id: str) -> dict | None:
        response = self.table.select("*").eq("user_id", self.user_id).eq("id", record_id).limit(1).execute()
        rows = response.data or []
        return rows[0] if rows else None

    def add(self, record: dict) -> dict:
        data = {**record, "user_id": self.user_id}
        response = self.table.insert(data).execute()
        return (response.data or [data])[0]

    def delete(self, record_id: str) -> None:
        self.table.delete().eq("user_id", self.user_id).eq("id", record_id).execute()


# ======================================================================= Hasil Generate Resep
class GeneratedRecipeRepository(BaseRepository):
    """Setiap hasil Generate Resep (juga yang belum dikonfirmasi). Kolom `hasil` = format yang sama dengan
    riwayat (build_history_record), dikembalikan ke state graph dengan state_from_record()."""

    table_name = "generated_recipes"
    KEEP = 20  # hasil terbaru yang disimpan per pengguna

    def add(self, result: dict, status: dict | None = None) -> str | None:
        record = build_history_record(result)
        status = dict(status or {})
        response = self.table.insert({
            "user_id": self.user_id, "nama_resep": record["nama_resep"], "hasil": record,
            "status": status, "dikonfirmasi": bool(status.get("confirmed")),
        }).execute()
        rows = response.data or []
        self._prune()
        return rows[0]["id"] if rows else None

    def update(self, record_id: str, result: dict | None = None, status: dict | None = None) -> None:
        fields: dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
        if result is not None:
            record = build_history_record(result)
            fields.update(nama_resep=record["nama_resep"], hasil=record)
        if status is not None:
            fields.update(status=dict(status), dikonfirmasi=bool(status.get("confirmed")))
        self.table.update(fields).eq("user_id", self.user_id).eq("id", record_id).execute()

    def list(self, limit: int = KEEP) -> list[dict]:
        response = (self.table.select("*").eq("user_id", self.user_id).order("created_at", desc=True)
                    .limit(limit).execute())
        return response.data or []

    def latest(self) -> dict | None:
        rows = self.list(limit=1)
        return rows[0] if rows else None

    def get(self, record_id: str) -> dict | None:
        rows = self.table.select("*").eq("user_id", self.user_id).eq("id", record_id).limit(1).execute().data or []
        return rows[0] if rows else None

    def _prune(self) -> None:
        """Hapus hasil lama di luar KEEP terbaru (gagal membersihkan tidak menggagalkan penyimpanan)."""
        try:
            old = self.table.select("id").eq("user_id", self.user_id).order("created_at", desc=True) \
                .range(self.KEEP, self.KEEP + 200).execute().data or []
            if old:
                self.table.delete().eq("user_id", self.user_id).in_("id", [r["id"] for r in old]).execute()
        except Exception as exc:  # noqa: BLE001
            logger.info("Pembersihan generated_recipes dilewati: %s", exc)


def state_from_record(record: dict) -> dict:
    """Baris riwayat / hasil generate -> state graph (dipakai tampilan, ganti bahan, masak ulang, chatbot)."""
    extra = record.get("input_pengguna") or {}
    return {
        "inputs": extra.get("inputs", {}),
        "constraints": extra.get("constraints", {}),
        "profile": extra.get("profile", {}),
        "recipe_meta": extra.get("recipe_meta", {}),
        "recipe": record["resep"],
        "nutrition": record.get("nutrisi"),
        "cost": record.get("biaya"),
        "safety_report": record.get("food_safety"),
        "shopping_items": record.get("shopping_list") or [],
        "pantry_check": record.get("pantry_check") or [],
        "warnings": record.get("peringatan") or [],
    }


def build_history_record(result: dict) -> dict:
    """Susun baris recipe_history dari state hasil graph."""
    recipe = result["recipe"]
    constraints = result.get("constraints", {})
    return {
        "nama_resep": recipe["nama_resep"],
        "cuisine": recipe.get("cuisine"),
        "porsi": recipe.get("porsi"),
        "mode_bahan": constraints.get("mode"),
        "input_pengguna": {
            "inputs": result.get("inputs", {}),
            "constraints": constraints,
            "profile": result.get("profile", {}),
            "recipe_meta": result.get("recipe_meta", {}),
        },
        "resep": recipe,
        "nutrisi": result.get("nutrition"),
        "biaya": result.get("cost"),
        "food_safety": result.get("safety_report"),
        "shopping_list": result.get("shopping_items"),
        "pantry_check": result.get("pantry_check"),
        "peringatan": result.get("warnings", []),
    }


def _split_pack(text: str | None) -> tuple[float, str] | None:
    """'2 ikat' -> (2.0, 'ikat')."""
    parts = (text or "").strip().split(" ", 1)
    if len(parts) != 2:
        return None
    try:
        return float(parts[0]), parts[1]
    except ValueError:
        return None


def _fmt_count(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


# ======================================================================= Harga beli pengguna
class UserPriceRepository(BaseRepository):
    """Harga yang benar-benar dibayar pengguna (diisi saat item shopping list ditandai sudah dibeli).
    Dipakai budget_planner sebagai sumber harga PERTAMA untuk pengguna itu."""

    table_name = "user_prices"

    @staticmethod
    def key_for(nama: str) -> str:
        return get_ingredient_map().canonical(nama) or normalize_name(nama)

    def get(self, nama: str) -> dict | None:
        response = self.table.select("*").eq("user_id", self.user_id).eq("nama_bahan", self.key_for(nama)).limit(1).execute()
        rows = response.data or []
        if not rows:
            return None
        row = rows[0]
        row["harga_rp"] = _num(row.get("harga_rp"))
        row["jumlah"] = _num(row.get("jumlah"))
        return row

    def all(self) -> dict[str, dict]:
        """Semua harga beli pengguna sekaligus (1 permintaan), dikunci nama baku bahan."""
        response = self.table.select("*").eq("user_id", self.user_id).execute()
        rows: dict[str, dict] = {}
        for row in response.data or []:
            row["harga_rp"] = _num(row.get("harga_rp"))
            row["jumlah"] = _num(row.get("jumlah"))
            rows[row["nama_bahan"]] = row
        return rows

    def save(self, nama: str, jumlah: float, satuan: str, harga_rp: float) -> None:
        payload = {
            "user_id": self.user_id, "nama_bahan": self.key_for(nama), "satuan": satuan,
            "jumlah": round(float(jumlah), 2), "harga_rp": round(float(harga_rp), 2),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.table.upsert(payload, on_conflict="user_id,nama_bahan").execute()


# ======================================================================= Price cache (bersama)
class PriceCacheRepository:
    """Tabel bersama tanpa user_id: cache hasil Firecrawl selama PRICE_CACHE_DAYS hari."""

    table_name = "price_cache"

    def __init__(self, client: Any):
        self.client = client

    @property
    def table(self):
        return self.client.table(self.table_name)

    @staticmethod
    def key_for(nama: str) -> str:
        return get_ingredient_map().canonical(nama) or normalize_name(nama)

    def get_valid(self, nama: str) -> dict | None:
        now_iso = datetime.now(timezone.utc).isoformat()
        response = (
            self.table.select("*").eq("nama_bahan", self.key_for(nama)).gt("expires_at", now_iso).limit(1).execute()
        )
        rows = response.data or []
        if not rows:
            return None
        row = rows[0]
        row["harga_rp"] = _num(row.get("harga_rp"))
        row["jumlah_per_satuan_harga"] = _num(row.get("jumlah_per_satuan_harga"))
        return row

    def upsert(self, nama: str, satuan: str, jumlah_per_satuan_harga: float, harga_rp: float, url_sumber: str | None) -> None:
        days = get_settings().price_cache_days
        now = datetime.now(timezone.utc)
        payload = {
            "nama_bahan": self.key_for(nama),
            "nama_tampil": nama,
            "satuan": satuan,
            "jumlah_per_satuan_harga": round(float(jumlah_per_satuan_harga), 2),
            "harga_rp": round(float(harga_rp), 2),
            "sumber": "firecrawl",
            "url_sumber": url_sumber,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(days=days)).isoformat(),
        }
        self.table.upsert(payload, on_conflict="nama_bahan").execute()

    def list_all(self, limit: int = 200) -> list[dict]:
        response = self.table.select("*").order("created_at", desc=True).limit(limit).execute()
        return response.data or []

    def purge_expired(self) -> None:
        self.table.delete().lt("expires_at", datetime.now(timezone.utc).isoformat()).execute()
