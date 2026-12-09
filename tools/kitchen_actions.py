"""Aksi dapur untuk chatbot Asisten: shopping list, pantry, profil, resep, dan cek harga.

- `KitchenActions` berisi logika aksinya (Python biasa, memakai repository Supabase).
- Enam tool LangChain (`@tool`, lihat `CHAT_TOOLS`) membungkus aksi itu. Tool menerima
  `ToolRuntime[ChatContext]` (disuntikkan otomatis oleh agent, tidak terlihat oleh LLM) untuk
  client Supabase, user, resep aktif, dan `stream_writer` (progres ke UI).
- Aksi yang MENGHAPUS atau MEMINDAHKAN data (`DESTRUCTIVE_ACTIONS`) dijaga oleh
  HumanInTheLoopMiddleware di agent: graph berhenti (interrupt) dan aksi baru dijalankan setelah
  pengguna menekan Ya. `preview_destructive` dipakai middleware untuk menentukan kapan berhenti
  dan teks konfirmasinya; tool menolak menjalankan aksi itu bila tidak lewat konfirmasi.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal, Optional

from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, Field

from database.repositories import (
    GeneratedRecipeRepository, PantryRepository, ProfileRepository, RecipeHistoryRepository, ShoppingListRepository,
    UserPriceRepository, _split_pack, build_history_record, state_from_record,
)
from tools.budget_planner import BudgetPlanner
from tools.food_safety import ALLERGEN_LABELS
from tools.pantry import PantryTool, is_bumbu
from tools.recipe_generator import CUISINE_OPTIONS, DIET_OPTIONS, KETERBATASAN_OPTIONS, canonical_keterbatasan
from utils.config import (
    KATEGORI_BAHAN_MASAK, KATEGORI_LABEL, KATEGORI_VALID, MODE_BELANJA, MODE_PANTRY, STATUS_BUMBU,
    TINGKAT_KESULITAN,
)
from utils.ingredient_map import get_ingredient_map, normalize_name
from utils.units import convert, format_buy_qty, format_number, format_qty, format_rupiah, round_qty, to_base

logger = logging.getLogger(__name__)

DEFAULT_INPUTS = {
    "porsi": 2, "budget": 50000.0, "mode": MODE_BELANJA, "cuisine": "Bebas", "waktu_maks": 45,
    "kesulitan": "mudah", "diet": [], "target_kalori": None, "catatan": "",
}

ALLERGY_SYNONYMS = {
    "kacang_tanah": ["kacang tanah", "kacang", "peanut", "peanuts"],
    "kacang_pohon": ["kacang pohon", "almond", "mete", "kenari", "walnut", "tree nut", "hazelnut", "kemiri"],
    "susu": ["susu", "laktosa", "dairy", "milk", "lactose", "keju"],
    "telur": ["telur", "egg", "eggs"],
    "gluten": ["gluten", "gandum", "terigu", "wheat"],
    "kedelai": ["kedelai", "soy", "soya", "kecap"],
    "ikan": ["ikan", "fish"],
    "seafood": ["seafood", "udang", "kepiting", "kerang", "cumi", "shrimp", "prawn", "crab", "shellfish"],
    "wijen": ["wijen", "sesame"],
}


# Aksi yang selalu meminta konfirmasi (tool -> nilai `aksi`)
DESTRUCTIVE_ACTIONS: dict[str, set[str]] = {
    "kelola_shopping_list": {"hapus", "kosongkan", "pindah_ke_pantry"},
    "kelola_pantry": {"hapus"},
    "kelola_resep_aktif": {"kurangi_stok", "konfirmasi", "hapus_riwayat"},
    # profil berlaku untuk SEMUA resep berikutnya -> perubahan selalu ditunjukkan & dikonfirmasi dulu
    "kelola_profil": {"ubah"},
}


@dataclass
class ChatContext:
    """Runtime context agent chat (create_agent(context_schema=ChatContext)); diisi oleh UI per sesi."""

    client: Any
    user_id: str
    # resep aktif = hasil Generate Resep terakhir (tersimpan di database walau belum dikonfirmasi)
    get_result: Callable[[], Optional[dict]] = lambda: None
    # set_result(result, flags=None, same_recipe=False, record_id=None): jadikan aktif + simpan ke database
    set_result: Callable[..., None] = lambda result, **kwargs: None
    # tahap konfirmasi menu yang sudah dijalankan: history_saved, stock_deducted, shopping_saved, confirmed
    get_flags: Callable[[], dict] = lambda: {}
    set_flags: Callable[[dict], None] = lambda flags: None
    progress: Optional[Callable[[str], None]] = None
    # aksi yang menunggu konfirmasi: [{"id": interrupt_id, "ringkasan": ..., "tool_call_id": ...}]
    pending: list[dict] = field(default_factory=list)
    # status penyimpanan riwayat per sesi: {"persistent": bool, "alasan": str, "loaded": bool}
    storage: dict = field(default_factory=dict)
    # tool_call_id -> teks konfirmasi, untuk tool call yang lewat gerbang konfirmasi (diisi predikat HITL `when`)
    gated_calls: dict = field(default_factory=dict)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)[:3500]


def _qty_unit(jumlah: Any, satuan: Any) -> tuple[float | None, str | None]:
    """Normalisasi jumlah + satuan bebas (kg, liter, butir, sdm, ikat) ke g/ml/pcs."""
    if jumlah in (None, "", 0):
        return None, None
    try:
        qty = float(jumlah)
    except (TypeError, ValueError):
        return None, None
    if qty <= 0:
        return None, None
    if not satuan:
        return qty, ("pcs" if qty <= 12 and qty.is_integer() else "g")
    converted = to_base(qty, str(satuan))
    if converted is None:
        return qty, "pcs"
    value, unit = converted
    return round(value, 2), unit


def _local_time(value: Any) -> str:
    """Waktu dari Supabase (UTC) -> waktu lokal komputer, mis. '2026-12-09 11:36'."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(value or "")[:16].replace("T", " ")


def _parse_date(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def move_shopping_to_pantry(shopping: ShoppingListRepository, pantry: PantryRepository,
                            items: list[dict]) -> tuple[list[str], list[str]]:
    """Pindahkan item shopping list ke pantry (gabung bila sudah ada), lalu hapus dari shopping list."""
    moved, skipped = [], []
    for item in items:
        try:
            if item["kategori"] in KATEGORI_BAHAN_MASAK:
                if not item.get("jumlah") or not item.get("satuan"):
                    skipped.append(f"{item['nama']} (isi jumlah dulu)")
                    continue
                payload = PantryRepository.build_payload(item["nama"], item["kategori"], jumlah=item["jumlah"],
                                                         satuan=item["satuan"])
            else:
                payload = PantryRepository.build_payload(item["nama"], item["kategori"], status_bumbu="ada")
            pantry.add_or_merge(payload)
            shopping.delete(item["id"])
            moved.append(item["nama"])
        except Exception as exc:  # noqa: BLE001
            skipped.append(f"{item['nama']} ({exc})")
    return moved, skipped


def rescale_pack(kemasan: str | None, old_qty: float, new_qty: float) -> str | None:
    """Label kemasan saat jumlah diubah: '2 papan' 500 g -> 750 g = '3 papan'; bukan kelipatan -> None."""
    pack = _split_pack(kemasan)
    if not pack or old_qty <= 0 or pack[0] <= 0:
        return None
    count = new_qty / (old_qty / pack[0])
    if abs(count - round(count)) > 1e-6 or round(count) < 1:
        return None
    return f"{int(round(count))} {pack[1]}"


def update_shopping_item(shopping_repo: ShoppingListRepository, user_prices: UserPriceRepository | None, item: dict,
                         jumlah: float | None = None, satuan: str | None = None, harga: float | None = None,
                         sudah_dibeli: bool | None = None, kategori: str | None = None) -> dict:
    """Ubah satu item shopping list dengan aturan yang sama seperti halaman Shopping List:
    - jumlah berubah -> harga ikut menyesuaikan (harga per satuan tetap) kecuali harga baru disebut,
      label kemasan dihitung ulang;
    - ditandai sudah dibeli (atau harga item yang sudah dibeli diubah) -> harga diingat sebagai harga beli
      pengguna untuk resep berikutnya.
    Return field yang diubah (kosong = tidak ada perubahan)."""
    fields: dict[str, Any] = {}
    old_qty = float(item.get("jumlah") or 0)
    price = float(item.get("estimasi_harga_rp") or 0)
    qty, unit = _qty_unit(jumlah, satuan)
    if qty:
        if item.get("satuan") and unit != item["satuan"]:
            converted = convert(qty, unit, item["satuan"], item["nama"])
            if converted is not None:
                qty, unit = converted, item["satuan"]
        qty = round_qty(qty, unit)
        if abs(qty - old_qty) > 1e-9 or unit != item.get("satuan"):
            fields.update(jumlah=qty, satuan=unit, kemasan=rescale_pack(item.get("kemasan"), old_qty, qty)
                          if unit == item.get("satuan") else None)
            if harga is None and old_qty > 0 and price > 0 and unit == item.get("satuan"):
                price = round(price * qty / old_qty)
                fields["estimasi_harga_rp"] = price
    if harga is not None and harga >= 0:
        price = round(harga)
        fields["estimasi_harga_rp"] = price
    if sudah_dibeli is not None and bool(sudah_dibeli) != bool(item.get("sudah_dibeli")):
        fields["sudah_dibeli"] = bool(sudah_dibeli)
    if kategori in KATEGORI_VALID and kategori != item.get("kategori"):
        fields["kategori"] = kategori
    if not fields:
        return {}
    shopping_repo.update(item["id"], fields)
    bought = fields.get("sudah_dibeli", item.get("sudah_dibeli"))
    final_qty = fields.get("jumlah", item.get("jumlah"))
    final_unit = fields.get("satuan", item.get("satuan"))
    if bought and user_prices is not None and price > 0 and final_qty and final_unit and \
            ("sudah_dibeli" in fields or "estimasi_harga_rp" in fields):
        try:
            user_prices.save(item["nama"], final_qty, final_unit, price)
        except Exception as exc:  # noqa: BLE001 - tabel user_prices belum dibuat: item tetap tersimpan
            logger.info("Harga beli tidak bisa diingat: %s", exc)
    return fields


def confirm_menu(result: dict, flags: dict, history_repo: RecipeHistoryRepository, pantry_tool: PantryTool,
                 shopping_repo: ShoppingListRepository) -> list[str]:
    """Konfirmasi menu (tombol di Generate Resep & Asisten Dapur): simpan ke riwayat + kurangi stok pantry +
    masukkan bahan yang perlu dibeli ke shopping list. `flags` diubah langsung, jadi tahap yang sudah berhasil
    tidak diulang walaupun tahap berikutnya gagal. Return ringkasan per tahap."""
    recipe = result["recipe"]
    done: list[str] = []
    if not flags.get("history_saved"):
        history_repo.add(build_history_record(result))
        flags["history_saved"] = True
    done.append("disimpan ke riwayat")
    if not flags.get("stock_deducted"):
        changes = pantry_tool.deduct_after_cooking(recipe["bahan"])
        flags["stock_deducted"] = True
        changed = sum(1 for ch in changes if "sesudah" in ch)
        if changed:
            done.append(f"stok {changed} bahan pantry dikurangi")
    items = result.get("shopping_items") or []
    if items and not flags.get("shopping_saved"):
        shopping_repo.add_many(items, sumber_resep=recipe["nama_resep"])
        flags["shopping_saved"] = True
        done.append(f"{len(items)} bahan masuk shopping list")
    flags["confirmed"] = True
    return done


class KitchenActions:
    def __init__(self, ctx: ChatContext, writer: Optional[Callable[[Any], None]] = None):
        self.ctx = ctx
        self.writer = writer
        self.imap = get_ingredient_map()
        self.shopping_repo = ShoppingListRepository(ctx.client, ctx.user_id)
        self.pantry_repo = PantryRepository(ctx.client, ctx.user_id)
        self.pantry_tool = PantryTool(ctx.client, ctx.user_id)
        self.profile_repo = ProfileRepository(ctx.client, ctx.user_id)
        self.history_repo = RecipeHistoryRepository(ctx.client, ctx.user_id)

    # ------------------------------------------------------------ helper
    def _match(self, query: str, items: list[dict]) -> list[dict]:
        """Cocokkan nama (Indonesia/Inggris/sinonim) dengan item. 'onion' -> 'bawang bombay'."""
        q = normalize_name(query)
        if not q:
            return []
        exact = [i for i in items if self.imap.same_ingredient(i["nama"], query)]
        if exact:
            return exact
        partial = [i for i in items if q in normalize_name(i["nama"]) or normalize_name(i["nama"]) in q]
        if partial:
            return partial
        return [i for i in items if q in (self.imap.english(i["nama"]) or "").lower()]

    def _resolve(self, query: str | None, items: list[dict], what: str, allow_many: bool = False) -> tuple[list[dict], dict | None]:
        """Return (item_cocok, respons_error). Error bila kosong/tidak ditemukan/ambigu."""
        if not query:
            return [], {"status": "error", "pesan": f"Sebutkan nama item {what}."}
        matches = self._match(query, items)
        if not matches:
            return [], {"status": "tidak_ditemukan", "pesan": f"'{query}' tidak ada di {what}.",
                        "item_yang_ada": [i["nama"] for i in items][:40]}
        if len(matches) > 1 and not allow_many:
            return [], {"status": "ambigu", "pesan": f"Ada beberapa item yang cocok dengan '{query}'. Tanyakan yang dimaksud.",
                        "pilihan": [i["nama"] for i in matches]}
        return matches, None

    def _canonical_name(self, nama: str) -> str:
        """Simpan dengan nama baku Indonesia bila dikenal kamus (chicken -> ayam), agar cocok dengan harga & pantry."""
        info = self.imap.lookup(nama)
        return info.nama if info else nama.strip().lower()

    def _progress(self, message: str) -> None:
        """Progres ke custom stream LangGraph (saat dipanggil sebagai tool) atau callback biasa."""
        if self.writer:
            self.writer(message)
        elif self.ctx.progress:
            self.ctx.progress(message)

    # ------------------------------------------------------------ aksi berisiko (butuh konfirmasi)
    def plan_destructive(self, tool_name: str, args: dict) -> tuple[dict | None, dict | None]:
        """Rencanakan aksi hapus/pindah/kurangi stok TANPA menjalankannya.

        Return (rencana, respons). `rencana` = {"jenis", "ringkasan", "params"} bila aksi jelas dan
        perlu konfirmasi; bila tidak (item tidak ada, ambigu, tidak ada resep), `respons` berisi
        jawaban untuk LLM dan tidak ada yang perlu dikonfirmasi.
        """
        aksi = args.get("aksi")
        nama = args.get("nama")
        semua_cocok = bool(args.get("semua_cocok"))
        if tool_name == "kelola_shopping_list":
            items = self.shopping_repo.list()
            if aksi == "hapus":
                matches, error = self._resolve(nama, items, "shopping list", allow_many=semua_cocok)
                if error:
                    return None, error
                names = ", ".join(i["nama"] for i in matches)
                return {"jenis": "hapus_belanja", "ringkasan": f"Hapus {names} dari shopping list",
                        "params": {"ids": [i["id"] for i in matches], "nama": names}}, None
            if aksi == "kosongkan":
                hanya_sudah_dibeli = args.get("hanya_sudah_dibeli", True) is not False
                target = [i for i in items if i["sudah_dibeli"]] if hanya_sudah_dibeli else items
                if not target:
                    return None, {"status": "ok", "pesan": "Tidak ada item yang perlu dihapus."}
                label = "semua item yang sudah dibeli" if hanya_sudah_dibeli else f"SEMUA {len(target)} item"
                return {"jenis": "kosongkan_belanja", "ringkasan": f"Hapus {label} dari shopping list",
                        "params": {"ids": [i["id"] for i in target]}}, None
            if aksi == "pindah_ke_pantry":
                if nama:
                    matches, error = self._resolve(nama, items, "shopping list", allow_many=semua_cocok)
                    if error:
                        return None, error
                else:
                    matches = [i for i in items if i["sudah_dibeli"]]
                    if not matches:
                        return None, {"status": "ok", "pesan": "Belum ada item yang dicentang sudah dibeli."}
                names = ", ".join(i["nama"] for i in matches)
                return {"jenis": "pindah_ke_pantry", "ringkasan": f"Pindahkan {names} dari shopping list ke pantry",
                        "params": {"ids": [i["id"] for i in matches]}}, None
        if tool_name == "kelola_pantry" and aksi == "hapus":
            matches, error = self._resolve(nama, self.pantry_repo.list(), "pantry", allow_many=semua_cocok)
            if error:
                return None, error
            names = ", ".join(i["nama"] for i in matches)
            return {"jenis": "hapus_pantry", "ringkasan": f"Hapus {names} dari pantry",
                    "params": {"ids": [i["id"] for i in matches]}}, None
        if tool_name == "kelola_resep_aktif" and aksi == "kurangi_stok":
            result = self.ctx.get_result()
            if not result or not result.get("recipe"):
                return None, {"status": "tidak_ada_resep", "pesan": "Belum ada resep aktif. Buat resep dulu."}
            recipe = result["recipe"]
            return {"jenis": "kurangi_stok", "ringkasan": f"Kurangi stok pantry untuk resep '{recipe['nama_resep']}'",
                    "params": {"bahan": recipe["bahan"]}}, None
        if tool_name == "kelola_profil" and aksi == "ubah":
            change = self._profile_change(args)
            if not change["ringkasan"]:
                return None, {"status": "ok", "pesan": "Tidak ada yang berubah di profil.",
                              "catatan": change["catatan"]}
            return {"jenis": "ubah_profil",
                    "ringkasan": "Simpan ke profil (berlaku untuk semua resep berikutnya): "
                                 + "; ".join(change["ringkasan"]),
                    "params": {k: change[k] for k in ("alergi", "pantangan", "keterbatasan")}}, None
        if tool_name == "kelola_resep_aktif" and aksi == "hapus_riwayat":
            record, error = self._find_history(args.get("kata_kunci"))
            if error:
                return None, error
            return {"jenis": "hapus_riwayat", "ringkasan": f"Hapus '{record['nama_resep']}' dari riwayat resep",
                    "params": {"id": record["id"]}}, None
        if tool_name == "kelola_resep_aktif" and aksi == "konfirmasi":
            result = self.ctx.get_result()
            if not result or not result.get("recipe"):
                return None, {"status": "tidak_ada_resep", "pesan": "Belum ada resep aktif. Buat resep dulu."}
            name = result["recipe"]["nama_resep"]
            if (self.ctx.get_flags() or {}).get("confirmed"):
                return None, {"status": "ok", "pesan": f"Menu '{name}' sudah dikonfirmasi sebelumnya."}
            return {"jenis": "konfirmasi_menu",
                    "ringkasan": f"Konfirmasi menu '{name}': simpan ke riwayat, kurangi stok pantry, "
                                 "masukkan bahan yang perlu dibeli ke shopping list",
                    "params": {}}, None
        return None, None

    def execute_plan(self, plan: dict) -> dict:
        """Jalankan aksi yang SUDAH dikonfirmasi pengguna."""
        jenis, params, ringkasan = plan["jenis"], plan["params"], plan["ringkasan"]
        try:
            if jenis in ("hapus_belanja", "kosongkan_belanja"):
                self.shopping_repo.delete_many(params["ids"])
                text = f"✅ {ringkasan} — selesai."
            elif jenis == "pindah_ke_pantry":
                items = [i for i in self.shopping_repo.list() if i["id"] in params["ids"]]
                moved, skipped = move_shopping_to_pantry(self.shopping_repo, self.pantry_repo, items)
                text = f"✅ Dipindahkan ke pantry: {', '.join(moved)}." if moved else "Tidak ada yang dipindahkan."
                text += f" Dilewati: {'; '.join(skipped)}." if skipped else ""
            elif jenis == "hapus_pantry":
                for item_id in params["ids"]:
                    self.pantry_repo.delete(item_id)
                text = f"✅ {ringkasan} — selesai."
            elif jenis == "ubah_profil":
                self.profile_repo.upsert(params["alergi"], params["pantangan"], params["keterbatasan"])
                text = "✅ Profil diperbarui: " + ringkasan.split(": ", 1)[-1] + "."
            elif jenis == "hapus_riwayat":
                self.history_repo.delete(params["id"])
                text = f"✅ {ringkasan} — selesai."
            elif jenis == "konfirmasi_menu":
                result = self.ctx.get_result()
                flags = dict(self.ctx.get_flags() or {})
                try:
                    done = confirm_menu(result, flags, self.history_repo, self.pantry_tool, self.shopping_repo)
                finally:
                    self.ctx.set_flags(flags)
                text = "✅ Menu dikonfirmasi: " + ", ".join(done) + "."
            elif jenis == "kurangi_stok":
                changes = self.pantry_tool.deduct_after_cooking(params["bahan"])
                self.ctx.set_flags({**(self.ctx.get_flags() or {}), "stock_deducted": True})
                text = "✅ Stok dikurangi: " + "; ".join(
                    f"{c['nama']} {format_qty(c['sebelum'], c['satuan'])} → {format_qty(c['sesudah'], c['satuan'])}"
                    if "sesudah" in c else f"{c['nama']}: {c['pesan']}" for c in changes
                ) if changes else "Tidak ada bahan masak di pantry yang cocok untuk dikurangi."
            else:
                return {"status": "error", "dikonfirmasi": True, "pesan": f"Aksi tidak dikenal: {jenis}"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Aksi %s gagal", jenis)
            return {"status": "gagal", "dikonfirmasi": True, "pesan": f"❌ Gagal menjalankan '{ringkasan}': {exc}"}
        return {"status": "berhasil", "dikonfirmasi": True, "pesan": text}

    def _destructive(self, tool_name: str, args: dict, tool_call_id: str | None) -> dict:
        plan, response = self.plan_destructive(tool_name, args)
        if plan is None:
            return response or {"status": "error", "pesan": f"Aksi tidak dikenal: {args.get('aksi')}"}
        if tool_call_id is None or tool_call_id not in self.ctx.gated_calls:
            # pengaman: aksi berisiko hanya boleh jalan setelah lewat HumanInTheLoopMiddleware
            return {"status": "error", "pesan": "Aksi ini wajib dikonfirmasi pengguna lebih dulu."}
        return self.execute_plan(plan)

    # ------------------------------------------------------------ shopping list
    def shopping(self, aksi: str, nama: str | None = None, jumlah: float | None = None, satuan: str | None = None,
                 kategori: str | None = None, sudah_dibeli: bool | None = None, semua_cocok: bool = False,
                 hanya_sudah_dibeli: bool = True, harga: float | None = None, tool_call_id: str | None = None) -> dict:
        if aksi in DESTRUCTIVE_ACTIONS["kelola_shopping_list"]:
            return self._destructive("kelola_shopping_list", {"aksi": aksi, "nama": nama, "semua_cocok": semua_cocok,
                                                              "hanya_sudah_dibeli": hanya_sudah_dibeli}, tool_call_id)
        items = self.shopping_repo.list()
        if aksi == "lihat":
            return {
                "status": "ok", "jumlah_item": len(items),
                "total_estimasi": format_rupiah(sum(i["estimasi_harga_rp"] for i in items)),
                "belum_dibeli": format_rupiah(sum(i["estimasi_harga_rp"] for i in items if not i["sudah_dibeli"])),
                "item": [{"nama": i["nama"], "jumlah": format_buy_qty(i["jumlah"], i["satuan"], i.get("kemasan")) if i.get("jumlah") else "-",
                          "kategori": KATEGORI_LABEL.get(i["kategori"]), "harga": format_rupiah(i["estimasi_harga_rp"]),
                          "sudah_dibeli": i["sudah_dibeli"]} for i in items],
            }
        if aksi == "tambah":
            if not nama:
                return {"status": "error", "pesan": "Sebutkan bahan yang ditambahkan."}
            nama = self._canonical_name(nama)
            qty, unit = _qty_unit(jumlah, satuan)
            kat = kategori if kategori in KATEGORI_VALID else self.pantry_tool.detect_category(nama)["kategori"]
            planner = BudgetPlanner(self.ctx.client, allow_firecrawl=False, use_llm=False, user_id=self.ctx.user_id)
            kemasan = ""
            if qty:
                price, _ = planner.item_cost({"nama": nama, "kategori": kat, "jumlah": qty, "satuan": unit}, allow_estimate=False)
                qty = round_qty(qty, unit)
            else:  # tanpa jumlah -> satu kemasan beli yang wajar (mis. 1 ikat, 500 g, 1 liter)
                pack, unit, pack_name = planner.pack_for(nama, kat, "g")
                plan = planner.purchase_plan(nama, kat, pack, unit, planner.lookup_price(nama))
                qty, unit, kemasan = plan["beli_jumlah"], plan["beli_satuan"], plan["kemasan"]
                price = plan["harga"] or 0.0
            item = {"nama": nama, "kategori": kat, "jumlah": qty, "satuan": unit, "kemasan": kemasan,
                    "estimasi_harga_rp": round(price), "alasan": "ditambah lewat asisten"}
            added, merged = self.shopping_repo.add_many([item], sumber_resep=None)
            what = "digabung dengan item yang sudah ada" if merged else "ditambahkan"
            return {"status": "berhasil", "pesan": f"'{nama}' {what} ke shopping list.",
                    "jumlah": format_buy_qty(qty, unit, kemasan), "kategori": KATEGORI_LABEL[kat],
                    "estimasi_harga": format_rupiah(price) if price else "belum diketahui"}
        if aksi in ("ubah", "tandai_dibeli"):
            matches, error = self._resolve(nama, items, "shopping list", allow_many=(aksi == "tandai_dibeli" and semua_cocok))
            if error:
                return error
            user_prices = UserPriceRepository(self.ctx.client, self.ctx.user_id)
            changed = []
            for item in matches:
                if aksi == "tandai_dibeli":
                    fields = update_shopping_item(self.shopping_repo, user_prices, item, harga=harga,
                                                  sudah_dibeli=True if sudah_dibeli is None else bool(sudah_dibeli))
                else:
                    fields = update_shopping_item(self.shopping_repo, user_prices, item, jumlah=jumlah, satuan=satuan,
                                                  harga=harga, sudah_dibeli=sudah_dibeli, kategori=kategori)
                if fields:
                    changed.append(item["nama"])
            if not changed:
                return {"status": "ok", "pesan": "Tidak ada yang berubah."}
            fresh = {i["id"]: i for i in self.shopping_repo.list()}
            return {"status": "berhasil", "pesan": f"Diperbarui: {', '.join(changed)}.",
                    "item": [{"nama": fresh[i["id"]]["nama"],
                              "jumlah": format_buy_qty(fresh[i["id"]]["jumlah"], fresh[i["id"]]["satuan"],
                                                       fresh[i["id"]].get("kemasan")) if fresh[i["id"]].get("jumlah") else "-",
                              "harga": format_rupiah(fresh[i["id"]]["estimasi_harga_rp"]),
                              "sudah_dibeli": fresh[i["id"]]["sudah_dibeli"]}
                             for i in matches if i["id"] in fresh]}
        return {"status": "error", "pesan": f"Aksi shopping list tidak dikenal: {aksi}"}

    # ------------------------------------------------------------ pantry
    def pantry(self, aksi: str, nama: str | None = None, jumlah: float | None = None, satuan: str | None = None,
               status_bumbu: str | None = None, tanggal_kedaluwarsa: str | None = None, kategori: str | None = None,
               semua_cocok: bool = False, tool_call_id: str | None = None) -> dict:
        if aksi in DESTRUCTIVE_ACTIONS["kelola_pantry"]:
            return self._destructive("kelola_pantry", {"aksi": aksi, "nama": nama, "semua_cocok": semua_cocok},
                                     tool_call_id)
        items = self.pantry_repo.list()
        if aksi == "lihat":
            subset = [i for i in items if not kategori or i["kategori"] == kategori]
            return {"status": "ok", "jumlah_item": len(subset), "item": [
                {"nama": i["nama"], "kategori": KATEGORI_LABEL.get(i["kategori"]),
                 "stok": i.get("status_bumbu") if is_bumbu(i["kategori"]) else format_qty(i.get("jumlah"), i.get("satuan")),
                 "kedaluwarsa": i.get("tanggal_kedaluwarsa")} for i in subset]}
        if aksi == "peringatan":
            alerts = self.pantry_tool.alerts(items)
            return {"status": "ok", **{k: [i["nama"] for i in v] for k, v in alerts.items()}}
        if aksi == "tambah":
            if not nama:
                return {"status": "error", "pesan": "Sebutkan bahan yang ditambahkan."}
            nama = self._canonical_name(nama)
            kat = kategori if kategori in KATEGORI_VALID else self.pantry_tool.detect_category(nama)["kategori"]
            exp = _parse_date(tanggal_kedaluwarsa)
            if kat in KATEGORI_BAHAN_MASAK:
                qty, unit = _qty_unit(jumlah, satuan)
                if not qty:
                    return {"status": "perlu_info", "pesan": f"'{nama}' adalah bahan masak ({KATEGORI_LABEL[kat]}); "
                            "tanyakan jumlahnya (g/ml/pcs)."}
                self.pantry_tool.add_item(nama=nama, kategori=kat, jumlah=qty, satuan=unit, tanggal_kedaluwarsa=exp)
                stok = format_qty(qty, unit)
            else:
                status = status_bumbu if status_bumbu in STATUS_BUMBU else "ada"
                self.pantry_tool.add_item(nama=nama, kategori=kat, status_bumbu=status, tanggal_kedaluwarsa=exp)
                stok = status
            return {"status": "berhasil", "pesan": f"'{nama}' disimpan di pantry ({KATEGORI_LABEL[kat]}, {stok})."}
        if aksi == "ubah":
            matches, error = self._resolve(nama, items, "pantry")
            if error:
                return error
            item = matches[0]
            kat = kategori if kategori in KATEGORI_VALID else item["kategori"]
            exp = _parse_date(tanggal_kedaluwarsa) or item.get("tanggal_kedaluwarsa")
            if kat in KATEGORI_BAHAN_MASAK:
                qty, unit = _qty_unit(jumlah, satuan)
                if qty is None:
                    qty, unit = item.get("jumlah"), item.get("satuan")
                if qty is None:
                    return {"status": "perlu_info", "pesan": "Bahan masak butuh jumlah. Tanyakan jumlahnya."}
                self.pantry_tool.update_item(item["id"], nama=item["nama"], kategori=kat, jumlah=qty, satuan=unit or "g",
                                             tanggal_kedaluwarsa=exp, catatan=item.get("catatan"))
                stok = format_qty(qty, unit)
            else:
                status = status_bumbu if status_bumbu in STATUS_BUMBU else (item.get("status_bumbu") or "ada")
                self.pantry_tool.update_item(item["id"], nama=item["nama"], kategori=kat, status_bumbu=status,
                                             tanggal_kedaluwarsa=exp, catatan=item.get("catatan"))
                stok = status
            return {"status": "berhasil", "pesan": f"Pantry '{item['nama']}' diperbarui: {stok}"
                    + (f", kedaluwarsa {exp}" if exp else "") + "."}
        return {"status": "error", "pesan": f"Aksi pantry tidak dikenal: {aksi}"}

    # ------------------------------------------------------------ profil
    @staticmethod
    def _allergy_key(text: str) -> str | None:
        norm = normalize_name(text)
        if norm in ALLERGEN_LABELS:
            return norm
        for key, words in ALLERGY_SYNONYMS.items():
            if any(norm == w or f" {w} " in f" {norm} " for w in words):
                return key
        return None

    def _profile_change(self, args: dict) -> dict:
        """Hitung profil baru dari argumen kelola_profil(ubah) TANPA menyimpan. ringkasan kosong = tidak berubah."""
        prof = self.profile_repo.get()
        alergi = set(prof.get("alergi") or [])
        pantangan = [p.strip() for p in (prof.get("pantangan") or "").split(",") if p.strip()]
        keterbatasan = list(prof.get("keterbatasan") or [])
        before = (set(alergi), list(pantangan), list(keterbatasan))
        catatan: list[str] = []

        def has(items: list[str], text: str) -> bool:
            return normalize_name(text) in {normalize_name(x) for x in items}

        for text in args.get("tambah_alergi") or []:
            key = self._allergy_key(text)
            if key:
                alergi.add(key)
            elif not has(pantangan, text):  # bukan alergen yang dikenal: dicatat sebagai pantangan
                pantangan.append(text.strip().lower())
                catatan.append(f"'{text}' bukan alergen yang dikenal, dicatat sebagai pantangan")
        for text in args.get("tambah_pantangan") or []:
            if text.strip() and not has(pantangan, text):
                pantangan.append(text.strip().lower())
        for text in args.get("hapus_alergi") or []:
            key = self._allergy_key(text)
            if key:
                alergi.discard(key)
        for text in [*(args.get("hapus_pantangan") or []), *(args.get("hapus_alergi") or [])]:
            pantangan = [p for p in pantangan if normalize_name(p) != normalize_name(text)]
        if args.get("pantangan") is not None:  # ganti seluruh teks pantangan
            pantangan = [p.strip().lower() for p in args["pantangan"].split(",") if p.strip()]
        for text in args.get("tambah_keterbatasan") or []:
            item = canonical_keterbatasan(text)
            if item and item not in keterbatasan:
                keterbatasan.append(item)
        for text in args.get("hapus_keterbatasan") or []:
            item = canonical_keterbatasan(text)
            keterbatasan = [k for k in keterbatasan if normalize_name(k) != normalize_name(item)]

        ringkasan = []
        old_alergi, old_pantangan, old_limit = before
        for label, added, removed in (
            ("alergi", [ALLERGEN_LABELS.get(a, a) for a in sorted(alergi - old_alergi)],
             [ALLERGEN_LABELS.get(a, a) for a in sorted(old_alergi - alergi)]),
            ("pantangan", [p for p in pantangan if not has(old_pantangan, p)],
             [p for p in old_pantangan if not has(pantangan, p)]),
            ("keterbatasan memasak", [k for k in keterbatasan if k not in old_limit],
             [k for k in old_limit if k not in keterbatasan]),
        ):
            if added:
                ringkasan.append(f"tambah {label} {', '.join(added)}")
            if removed:
                ringkasan.append(f"hapus {label} {', '.join(removed)}")
        return {"alergi": sorted(alergi), "pantangan": ", ".join(pantangan), "keterbatasan": keterbatasan,
                "ringkasan": ringkasan, "catatan": catatan}

    def profile(self, aksi: str, tool_call_id: str | None = None, **changes: Any) -> dict:
        if aksi == "ubah":
            return self._destructive("kelola_profil", {"aksi": aksi, **changes}, tool_call_id)
        if aksi != "lihat":
            return {"status": "error", "pesan": f"Aksi profil tidak dikenal: {aksi}"}
        prof = self.profile_repo.get()
        return {"status": "ok", "alergi": [ALLERGEN_LABELS.get(a, a) for a in sorted(prof.get("alergi") or [])],
                "pantangan": prof.get("pantangan") or "-",
                "keterbatasan_memasak": prof.get("keterbatasan") or ["tidak ada"]}

    # ------------------------------------------------------------ resep
    @staticmethod
    def recipe_summary(result: dict, with_steps: bool = False) -> dict:
        recipe = result["recipe"]
        per = (result.get("nutrition") or {}).get("per_porsi") or {}
        cost = result.get("cost") or {}
        summary = {
            "nama_resep": recipe["nama_resep"], "porsi": recipe["porsi"], "total_waktu": f"{recipe['total_waktu_menit']} menit",
            "kesulitan": recipe["tingkat_kesulitan"],
            "kalori_per_porsi": f"{format_number(per.get('kalori_kkal'))} kkal" if per else "-",
            "biaya_belanja": format_rupiah(cost.get("total_belanja_rp")) if cost else "-",
            "total_nilai": format_rupiah(cost.get("total_rp")) if cost else "-",
            "bahan": [f"{b['nama']} {format_qty(b['jumlah'], b['satuan'])}" for b in recipe["bahan"]],
            "perlu_dibeli": [i["nama"] for i in result.get("shopping_items", []) if i.get("wajib")],
            "peringatan": (result.get("warnings") or [])[:3],
        }
        if with_steps:
            summary["langkah"] = recipe["langkah"]
        return summary

    def create_recipe(self, porsi: int | None = None, budget: float | None = None, mode: str | None = None,
                      cuisine: str | None = None, waktu_maks: int | None = None, kesulitan: str | None = None,
                      diet: list[str] | None = None, target_kalori: float | None = None, catatan: str | None = None) -> dict:
        from agents.graph import NODE_LABELS, run_generation
        from tools import ToolContext

        last = (self.ctx.get_result() or {}).get("inputs") or {}
        inputs = {**DEFAULT_INPUTS, **last}
        if porsi:
            inputs["porsi"] = max(1, min(20, int(porsi)))
        if budget:
            inputs["budget"] = float(budget)
        if mode:
            inputs["mode"] = MODE_PANTRY if "pantry" in mode.lower() else MODE_BELANJA
        if cuisine:
            match = next((c for c in CUISINE_OPTIONS if c.lower() in cuisine.lower() or cuisine.lower() in c.lower()), None)
            inputs["cuisine"] = match or "Bebas"
            if not match:
                inputs["catatan"] = f"{inputs.get('catatan') or ''} Gaya masakan: {cuisine}".strip()
        if waktu_maks:
            inputs["waktu_maks"] = max(5, min(480, int(waktu_maks)))
        if kesulitan and kesulitan.lower() in TINGKAT_KESULITAN:
            inputs["kesulitan"] = kesulitan.lower()
        if diet is not None:
            inputs["diet"] = [d.lower() for d in diet if d.lower() in DIET_OPTIONS]
        if target_kalori is not None:
            inputs["target_kalori"] = float(target_kalori) or None
        if catatan:
            inputs["catatan"] = catatan
        if inputs["mode"] == MODE_PANTRY:
            inputs["budget"] = None

        def on_update(node: str, message: str) -> None:
            self._progress(f"Resep: {NODE_LABELS.get(node, node)}")

        try:
            result = run_generation(inputs, ToolContext(self.ctx.client, self.ctx.user_id), on_update=on_update)
        except ValueError as exc:
            return {"status": "gagal", "pesan": str(exc)}
        self.ctx.set_result(result)
        return {"status": "berhasil", "resep": self.recipe_summary(result),
                "catatan": "Detail lengkap (nutrisi, biaya, food safety) ada di menu Generate Resep."}

    def active_recipe(self, aksi: str, nama_bahan: str | None = None, alasan: str | None = None,
                      kata_kunci: str | None = None, tool_call_id: str | None = None) -> dict:
        if aksi in DESTRUCTIVE_ACTIONS["kelola_resep_aktif"]:
            return self._destructive("kelola_resep_aktif", {"aksi": aksi, "kata_kunci": kata_kunci}, tool_call_id)
        if aksi == "riwayat":
            records = self.history_repo.list(limit=30)
            if kata_kunci:
                records = [r for r in records if normalize_name(kata_kunci) in normalize_name(r["nama_resep"])]
            return {"status": "ok", "riwayat": [{"nama": r["nama_resep"], "tanggal": str(r.get("created_at"))[:10],
                                                 "porsi": r.get("porsi"), "favorit": bool(r.get("favorit"))}
                                                for r in records[:15]]}
        if aksi in ("daftar_hasil", "pilih"):
            return self._generated(aksi, kata_kunci)
        if aksi in ("favorit", "lepas_favorit", "masak_ulang"):
            return self._history_action(aksi, kata_kunci)
        result = self.ctx.get_result()
        if not result or not result.get("recipe"):
            return {"status": "tidak_ada_resep", "pesan": "Belum ada resep aktif. Buat resep dulu."}
        recipe = result["recipe"]
        flags = dict(self.ctx.get_flags() or {})
        if aksi == "lihat":
            return {"status": "ok", "resep": self.recipe_summary(result, with_steps=True)}
        if aksi == "ganti_bahan":
            from agents.substitution import REASONS, run_substitution
            from tools import ToolContext

            matches, error = self._resolve(nama_bahan, [{"nama": b["nama"], "id": str(i)} for i, b in enumerate(recipe["bahan"])],
                                           "resep aktif")
            if error:
                return error
            reason_text = (alasan or "lebih murah").lower()
            reason = next((r for r in REASONS if r.split()[-1] in reason_text), None)
            if reason is None:
                reason = "food safety" if any(w in reason_text for w in ("aman", "alergi", "safety")) else (
                    "nutrisi" if any(w in reason_text for w in ("sehat", "gizi", "kalori", "protein", "healthy")) else "lebih murah")
            new_state = run_substitution(result, int(matches[0]["id"]), reason,
                                         ToolContext(self.ctx.client, self.ctx.user_id),
                                         on_update=lambda node, message: self._progress(f"Substitusi: {node}"))
            sub = new_state.get("sub_result") or {}
            if not sub.get("berhasil"):
                return {"status": "gagal", "pesan": sub.get("pesan", "Tidak ada pengganti yang cocok.")}
            keep = {"history_saved": True} if flags.get("history_saved") and not flags.get("confirmed") else {}
            self.ctx.set_result(new_state, flags=keep, same_recipe=True)
            return {"status": "berhasil", "pesan": f"{sub['lama']['nama']} diganti {sub['baru']['nama']} "
                    f"({format_qty(sub['baru']['jumlah'], sub['baru']['satuan'])}), alasan: {reason}.",
                    "perbandingan": sub.get("perbandingan"), "resep": self.recipe_summary(new_state)}
        if aksi == "simpan_riwayat":
            if flags.get("history_saved"):
                return {"status": "ok", "pesan": f"'{recipe['nama_resep']}' sudah ada di riwayat."}
            self.history_repo.add(build_history_record(result))
            self.ctx.set_flags({**flags, "history_saved": True})
            return {"status": "berhasil", "pesan": f"'{recipe['nama_resep']}' disimpan ke riwayat."}
        if aksi == "simpan_belanja":
            items = result.get("shopping_items") or []
            if not items:
                return {"status": "ok", "pesan": "Resep ini tidak butuh belanja."}
            if flags.get("shopping_saved"):
                return {"status": "ok", "pesan": "Bahan resep ini sudah dimasukkan ke shopping list."}
            added, merged = self.shopping_repo.add_many(items, sumber_resep=recipe["nama_resep"])
            self.ctx.set_flags({**flags, "shopping_saved": True})
            return {"status": "berhasil", "pesan": f"Shopping list: {added} item baru, {merged} digabung."}
        return {"status": "error", "pesan": f"Aksi resep tidak dikenal: {aksi}"}

    def _find_history(self, kata_kunci: str | None) -> tuple[dict | None, dict | None]:
        """Satu resep di riwayat dari nama. Return (record, respons_error)."""
        if not kata_kunci:
            return None, {"status": "perlu_info", "pesan": "Resep riwayat yang mana? Tanyakan namanya."}
        rows = self.history_repo.list(limit=100)
        matches = self._match(kata_kunci, [{"nama": r["nama_resep"], "row": r} for r in rows])
        if not matches:
            return None, {"status": "tidak_ditemukan", "pesan": f"'{kata_kunci}' tidak ada di riwayat.",
                          "item_yang_ada": [r["nama_resep"] for r in rows[:15]]}
        if len({m["nama"] for m in matches}) > 1:
            return None, {"status": "ambigu", "pesan": "Ada beberapa resep yang cocok. Tanyakan yang dimaksud.",
                          "pilihan": list(dict.fromkeys(m["nama"] for m in matches))}
        return matches[0]["row"], None  # nama sama dimasak beberapa kali -> yang paling atas/terbaru

    def _history_action(self, aksi: str, kata_kunci: str | None) -> dict:
        """Favorit / lepas favorit / masak ulang resep di Riwayat (sama seperti tombol di halaman Riwayat)."""
        record, error = self._find_history(kata_kunci)
        if error:
            return error
        if aksi in ("favorit", "lepas_favorit"):
            try:
                self.history_repo.set_favorite(record["id"], aksi == "favorit")
            except RuntimeError as exc:  # kolom favorit belum ada
                return {"status": "error", "pesan": str(exc)}
            what = "dipin ke atas (favorit)" if aksi == "favorit" else "dilepas dari favorit"
            return {"status": "berhasil", "pesan": f"'{record['nama_resep']}' {what}."}
        # masak ulang: resep riwayat dicocokkan dengan pantry sekarang lalu jadi resep aktif
        from agents.graph import refresh_for_current_pantry
        from tools import ToolContext

        state = {**state_from_record(record), "warnings": []}
        state = refresh_for_current_pantry(state, ToolContext(self.ctx.client, self.ctx.user_id,
                                                              allow_firecrawl=False))
        self.ctx.set_result(state, flags={"history_saved": True})
        return {"status": "berhasil", "pesan": f"'{record['nama_resep']}' dibuka lagi sebagai resep aktif "
                "(dicocokkan dengan pantry sekarang).", "resep": self.recipe_summary(state)}

    def _generated(self, aksi: str, kata_kunci: str | None) -> dict:
        """Hasil Generate Resep yang tersimpan (termasuk yang belum dikonfirmasi)."""
        try:
            rows = GeneratedRecipeRepository(self.ctx.client, self.ctx.user_id).list()
        except Exception as exc:  # noqa: BLE001 - tabel belum dibuat
            logger.info("generated_recipes tidak bisa dibaca: %s", exc)
            return {"status": "error", "pesan": "Hasil generate belum tersimpan di database "
                    "(jalankan ulang database/schema.sql)."}
        if aksi == "daftar_hasil" or not kata_kunci:
            return {"status": "ok", "hasil_generate": [
                {"nama": r["nama_resep"], "dibuat": _local_time(r.get("created_at")),
                 "dikonfirmasi": bool(r.get("dikonfirmasi"))} for r in rows]}
        matches = self._match(kata_kunci, [{"nama": r["nama_resep"], "row": r} for r in rows])
        if not matches:
            return {"status": "tidak_ditemukan", "pesan": f"'{kata_kunci}' tidak ada di hasil generate.",
                    "item_yang_ada": [r["nama_resep"] for r in rows]}
        if len({m["nama"] for m in matches}) > 1:
            return {"status": "ambigu", "pesan": "Ada beberapa resep yang cocok. Tanyakan yang dimaksud.",
                    "pilihan": list(dict.fromkeys(m["nama"] for m in matches))}
        row = matches[0]["row"]  # nama sama dibuat beberapa kali -> yang terbaru
        from agents.graph import refresh_for_current_pantry
        from tools import ToolContext

        state = state_from_record(row["hasil"])
        status = row.get("status") or {}
        if not (status.get("confirmed") or status.get("stock_deducted")):
            try:  # belum dimasak: cocokkan ulang dengan pantry sekarang (status bahan, belanja, biaya)
                state = refresh_for_current_pantry(state, ToolContext(self.ctx.client, self.ctx.user_id,
                                                                      allow_firecrawl=False))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Resep tidak bisa dicocokkan ulang dengan pantry: %s", exc)
        self.ctx.set_result(state, flags=dict(row.get("status") or {}), record_id=row["id"])
        return {"status": "berhasil", "pesan": f"'{row['nama_resep']}' sekarang jadi resep aktif.",
                "resep": self.recipe_summary(state)}

    # ------------------------------------------------------------ harga
    def check_price(self, nama: str, jumlah: float | None = None, satuan: str | None = None) -> dict:
        planner = BudgetPlanner(self.ctx.client, allow_firecrawl=True, user_id=self.ctx.user_id)
        quote = planner.lookup_price(nama)
        result: dict[str, Any] = {"status": "ok", "nama": nama}
        if quote:
            result.update(harga_referensi=quote.referensi, sumber=quote.sumber)
        qty, unit = _qty_unit(jumlah, satuan)
        if qty:
            kat = self.pantry_tool.detect_category(nama, use_llm=False)["kategori"]
            cost, source = planner.item_cost({"nama": nama, "kategori": kat, "jumlah": qty, "satuan": unit})
            result.update(jumlah=format_qty(qty, unit), estimasi_biaya=format_rupiah(cost), sumber=source)
        if not quote and not qty:
            result.update(status="tidak_ditemukan", pesan="Harga tidak ditemukan; sebutkan jumlah untuk estimasi.")
        return result


# ======================================================================= LangChain tools
class ShoppingArgs(BaseModel):
    aksi: Literal["lihat", "tambah", "ubah", "tandai_dibeli", "hapus", "kosongkan", "pindah_ke_pantry"]
    nama: Optional[str] = Field(None, description="Nama bahan seperti diucapkan pengguna (boleh Inggris)")
    jumlah: Optional[float] = None
    satuan: Optional[str] = Field(None, description="g/ml/pcs (kg, liter, butir juga diterima)")
    kategori: Optional[str] = Field(None, description="protein/sayur_buah/karbohidrat/bumbu_rempah/pelengkap_saus")
    sudah_dibeli: Optional[bool] = None
    harga: Optional[float] = Field(None, description="Harga item dalam Rupiah (mis. 18000), untuk 'ubah' atau "
                                                     "harga yang dibayar saat 'tandai_dibeli'")
    semua_cocok: bool = Field(False, description="True bila pengguna minta semua item yang cocok")
    hanya_sudah_dibeli: bool = Field(True, description="Untuk 'kosongkan': False = hapus SEMUA item")


class PantryArgs(BaseModel):
    aksi: Literal["lihat", "peringatan", "tambah", "ubah", "hapus"]
    nama: Optional[str] = None
    jumlah: Optional[float] = None
    satuan: Optional[str] = None
    status_bumbu: Optional[Literal["ada", "hampir habis", "habis"]] = None
    tanggal_kedaluwarsa: Optional[str] = Field(None, description="YYYY-MM-DD")
    kategori: Optional[str] = None
    semua_cocok: bool = False


class ProfileArgs(BaseModel):
    aksi: Literal["lihat", "ubah"]
    tambah_alergi: Optional[list[str]] = Field(
        None, description="HANYA bila pengguna menyebut ALERGI secara eksplisit (mis. 'aku alergi udang'). "
                          "'Tidak suka', 'jangan pakai', 'tanpa' BUKAN alergi.")
    hapus_alergi: Optional[list[str]] = None
    tambah_pantangan: Optional[list[str]] = Field(
        None, description="Bahan yang pengguna minta DISIMPAN sebagai pantangan permanen (mis. 'aku tidak makan babi, "
                          "simpan di profil'). Bukan untuk permintaan satu resep.")
    hapus_pantangan: Optional[list[str]] = None
    tambah_keterbatasan: Optional[list[str]] = Field(
        None, description="Keterbatasan memasak baru, mis. 'Tidak punya oven', 'Tidak bisa membakar / memanggang'. "
                          "Pilihan baku: " + "; ".join(KETERBATASAN_OPTIONS))
    hapus_keterbatasan: Optional[list[str]] = Field(None, description="Keterbatasan yang sudah tidak berlaku")
    pantangan: Optional[str] = Field(None, description="Ganti SELURUH teks pantangan (jarang dipakai)")


class CreateRecipeArgs(BaseModel):
    porsi: Optional[int] = None
    budget: Optional[float] = Field(None, description="Rupiah")
    mode: Optional[Literal["belanja", "pantry"]] = None
    cuisine: Optional[str] = None
    waktu_maks: Optional[int] = Field(None, description="menit")
    kesulitan: Optional[Literal["mudah", "sedang", "sulit"]] = None
    diet: Optional[list[str]] = None
    target_kalori: Optional[float] = None
    catatan: Optional[str] = Field(None, description="Permintaan bebas, mis. bahan yang ingin dipakai")


class RecipeArgs(BaseModel):
    aksi: Literal["lihat", "ganti_bahan", "konfirmasi", "simpan_riwayat", "simpan_belanja", "kurangi_stok",
                  "daftar_hasil", "pilih", "riwayat", "favorit", "lepas_favorit", "masak_ulang", "hapus_riwayat"]
    nama_bahan: Optional[str] = None
    alasan: Optional[Literal["lebih murah", "food safety", "nutrisi"]] = None
    kata_kunci: Optional[str] = None


class PriceArgs(BaseModel):
    nama: str
    jumlah: Optional[float] = None
    satuan: Optional[str] = None


def _run(runtime: ToolRuntime[ChatContext], method: str, **kwargs: Any) -> str:
    """Jalankan satu aksi KitchenActions; hasil JSON untuk LLM. Error ditangani ToolErrorMiddleware."""
    actions = KitchenActions(runtime.context, writer=runtime.stream_writer)
    clean = {k: v for k, v in kwargs.items() if v is not None}
    return _dump(getattr(actions, method)(**clean))


@tool("kelola_shopping_list", args_schema=ShoppingArgs,
      description="Lihat/tambah/ubah/tandai dibeli/hapus/kosongkan shopping list, atau pindahkan item ke pantry.")
def kelola_shopping_list(runtime: ToolRuntime[ChatContext], **kwargs: Any) -> str:
    return _run(runtime, "shopping", tool_call_id=runtime.tool_call_id, **kwargs)


@tool("kelola_pantry", args_schema=PantryArgs,
      description="Lihat isi pantry, peringatan kedaluwarsa/bumbu hampir habis, tambah, ubah stok/status, atau hapus bahan.")
def kelola_pantry(runtime: ToolRuntime[ChatContext], **kwargs: Any) -> str:
    return _run(runtime, "pantry", tool_call_id=runtime.tool_call_id, **kwargs)


@tool("kelola_profil", args_schema=ProfileArgs,
      description="Lihat atau ubah profil PERMANEN pengguna: alergi, pantangan, keterbatasan memasak (mis. tidak punya "
                  "oven). Berlaku untuk semua resep berikutnya. Jangan dipakai untuk permintaan satu resep "
                  "('jangan pakai bawang', 'gak suka pedas') — itu masuk catatan buat_resep.")
def kelola_profil(runtime: ToolRuntime[ChatContext], **kwargs: Any) -> str:
    return _run(runtime, "profile", tool_call_id=runtime.tool_call_id, **kwargs)


@tool("buat_resep", args_schema=CreateRecipeArgs,
      description="Buat SATU resep baru (memakai profil & pantry). Isi hanya parameter yang disebut pengguna.")
def buat_resep(runtime: ToolRuntime[ChatContext], **kwargs: Any) -> str:
    return _run(runtime, "create_recipe", **kwargs)


@tool("kelola_resep_aktif", args_schema=RecipeArgs,
      description="Resep aktif = hasil Generate Resep terakhir (tersimpan otomatis walau belum dikonfirmasi). "
                  "lihat (detail + langkah), ganti_bahan, konfirmasi (= tombol Konfirmasi menu: simpan riwayat + "
                  "kurangi stok + masukkan belanja), simpan_riwayat, simpan_belanja, kurangi_stok; "
                  "daftar_hasil = semua hasil generate yang tersimpan; pilih = jadikan salah satunya resep aktif "
                  "(kata_kunci = nama resep); riwayat = resep yang sudah dikonfirmasi (kata_kunci opsional); "
                  "favorit / lepas_favorit / masak_ulang / hapus_riwayat = untuk satu resep di riwayat "
                  "(kata_kunci = nama resep).")
def kelola_resep_aktif(runtime: ToolRuntime[ChatContext], **kwargs: Any) -> str:
    return _run(runtime, "active_recipe", tool_call_id=runtime.tool_call_id, **kwargs)


@tool("cek_harga", args_schema=PriceArgs, description="Cek harga bahan (Rupiah), opsional untuk jumlah tertentu.")
def cek_harga(runtime: ToolRuntime[ChatContext], **kwargs: Any) -> str:
    return _run(runtime, "check_price", **kwargs)


CHAT_TOOLS = [kelola_shopping_list, kelola_pantry, kelola_profil, buat_resep, kelola_resep_aktif, cek_harga]