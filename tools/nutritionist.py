"""Tool nutritionist: hitung nutrisi per porsi (kalori, protein, lemak, karbo, serat) + khasiat.

Rantai sumber per bahan (semuanya tanpa API key pribadi):
  1. USDA FoodData Central (kunci publik DEMO_KEY, per 100 g)
  2. wger (endpoint publik, per 100 g)
  3. Web search (Firecrawl keyless) -> angka gizi dibaca LLM
  4. Estimasi LLM (model utama -> model cadangan)
  5. Data lokal kasar per kategori
"""
from __future__ import annotations

import logging
from typing import Any

from agents.schemas import IngredientNutrition, NutrientValues, NutritionInfo, NutritionLLMOutput
from services.api_clients import USDAClient, WgerClient
from services.firecrawl_client import FirecrawlClient
from services.llm import invoke_structured
from utils.ingredient_map import IngredientMap, get_ingredient_map, normalize_name
from utils.prompts import NUTRITION_PROMPT, WEB_NOTE
from utils.units import format_qty, to_grams

logger = logging.getLogger(__name__)

FREE_INGREDIENTS = {"air"}

# Data lokal kasar per 100 g (fallback terakhir): kkal, protein, lemak, karbo, serat
LOCAL_PER_100G: dict[str, tuple[float, float, float, float, float]] = {
    "minyak": (884, 0, 100, 0, 0),
    "mentega": (717, 0.9, 81, 0.1, 0),
    "margarin": (717, 0.2, 80, 0.7, 0),
    "gula": (387, 0, 0, 100, 0),
    "santan": (230, 2.3, 24, 6, 2.2),
    "kecap manis": (280, 5, 0.5, 65, 0),
    "susu kental manis": (321, 7.9, 8.7, 54, 0),
    "mayones": (680, 1, 75, 0.6, 0),
    "nasi": (130, 2.7, 0.3, 28, 0.4),
    "beras": (360, 6.7, 0.7, 79, 1.3),
    "telur": (143, 12.6, 9.5, 0.7, 0),
    "tahu": (80, 8, 4.8, 1.9, 0.3),
    "tempe": (192, 20, 11, 7.6, 1.4),
}
CATEGORY_PER_100G: dict[str, tuple[float, float, float, float, float]] = {
    "protein": (170, 20, 9, 1, 0),
    "sayur_buah": (35, 1.5, 0.3, 7, 2.2),
    "karbohidrat": (330, 8, 1.5, 70, 3),
    "bumbu_rempah": (120, 4, 2, 22, 6),
    "pelengkap_saus": (150, 2, 8, 15, 0.5),
}
DEFAULT_GRAM_PER_PCS = 50.0
MAX_WEB_LOOKUPS = 3  # batas web search per resep agar hemat kuota keyless
SOURCE_LABEL = {
    "usda": "USDA FoodData Central",
    "wger": "wger",
    "web_llm": "web search + LLM",
    "estimasi_llm": "estimasi LLM",
    "data_lokal": "data lokal (perkiraan kasar)",
}


def _values_from_tuple(values: tuple[float, ...], grams: float) -> NutrientValues:
    factor = grams / 100.0
    kcal, protein, fat, carb, fiber = values
    return NutrientValues(
        kalori_kkal=kcal * factor, protein_g=protein * factor, lemak_g=fat * factor,
        karbohidrat_g=carb * factor, serat_g=fiber * factor,
    )


class Nutritionist:
    def __init__(self, usda: USDAClient | None = None, wger: WgerClient | None = None,
                 web: FirecrawlClient | None = None, imap: IngredientMap | None = None,
                 use_llm: bool = True, use_web: bool = True):
        self.usda = usda or USDAClient()
        self.wger = wger or WgerClient()
        self.web = web or FirecrawlClient()
        self.imap = imap or get_ingredient_map()
        self.use_llm = use_llm
        self.use_web = use_web
        self.reset()

    def reset(self) -> None:
        self._failed: set[str] = set()  # API yang gagal pada run ini -> dilewati
        self.notes: list[str] = []

    def _grams(self, item: dict) -> float | None:
        return to_grams(float(item.get("jumlah") or 0), item.get("satuan") or "g", item.get("nama"), self.imap)

    def _english(self, item: dict) -> str:
        return self.imap.english(item.get("nama", "")) or (item.get("nama_en") or "").strip()

    def _api_lookup(self, item: dict, grams: float) -> IngredientNutrition | None:
        """USDA -> wger. Kegagalan satu API membuat API itu dilewati untuk bahan berikutnya."""
        query = self._english(item)
        if not query:
            return None
        for source, client in (("usda", self.usda), ("wger", self.wger)):
            if source in self._failed:
                continue
            try:
                data = client.nutrients_per_100g(query)
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s gagal (%s): %s — beralih ke fallback", source.upper(), query, exc)
                self._failed.add(source)
                self.notes.append(f"{SOURCE_LABEL[source]} tidak tersedia; memakai sumber cadangan.")
                continue
            if data:
                per100 = data["per_100g"]
                values = _values_from_tuple(
                    (per100["kalori_kkal"], per100["protein_g"], per100["lemak_g"], per100["karbohidrat_g"],
                     per100["serat_g"]), grams,
                )
                return IngredientNutrition(nama=item["nama"], jumlah_g=round(grams, 1), nilai=values, sumber=source)
        return None

    def _web_snippets(self, item: dict) -> str:
        """Fallback web search: cuplikan kandungan gizi per 100 g."""
        if not self.use_web or "web" in self._failed or not self.web.ready:
            return ""
        query = f"kandungan gizi per 100 gram {item['nama']} kalori protein lemak karbohidrat serat"
        try:
            text, _ = self.web.web_context(query, limit=4, max_chars=900)
            return text
        except Exception as exc:  # noqa: BLE001
            logger.warning("Web search nutrisi gagal: %s", exc)
            self._failed.add("web")
            return ""

    def _local_estimate(self, item: dict, grams: float | None) -> IngredientNutrition:
        grams = grams if grams is not None else float(item.get("jumlah") or 1) * DEFAULT_GRAM_PER_PCS
        name = normalize_name(item.get("nama", ""))
        values = None
        for key, tup in LOCAL_PER_100G.items():
            if key in name:
                values = tup
                break
        if values is None:
            values = CATEGORY_PER_100G.get(item.get("kategori", ""), CATEGORY_PER_100G["pelengkap_saus"])
        return IngredientNutrition(
            nama=item["nama"], jumlah_g=round(grams, 1), nilai=_values_from_tuple(values, grams), sumber="data_lokal"
        )

    @staticmethod
    def _fallback_benefits(bahan: list[dict]) -> list[str]:
        categories = {b.get("kategori") for b in bahan}
        notes = []
        if "protein" in categories:
            notes.append("Sumber protein untuk membangun dan memperbaiki jaringan otot serta menjaga rasa kenyang.")
        if "sayur_buah" in categories:
            notes.append("Sayur/buah menyumbang serat, vitamin, dan mineral yang mendukung pencernaan dan daya tahan tubuh.")
        if "karbohidrat" in categories:
            notes.append("Karbohidrat menjadi sumber energi utama untuk aktivitas sehari-hari.")
        if "bumbu_rempah" in categories:
            notes.append("Bumbu dan rempah (bawang, jahe, kunyit, dll.) mengandung senyawa antioksidan alami.")
        return notes or ["Hidangan memberikan energi dan zat gizi dari bahan-bahan alami."]

    def analyze(self, recipe: dict, target_kalori: float | None = None) -> dict:
        self.reset()
        bahan = [b for b in recipe.get("bahan", []) if self.imap.canonical(b.get("nama", "")) not in FREE_INGREDIENTS]
        porsi = max(1, int(recipe.get("porsi") or 1))
        rincian: list[IngredientNutrition] = []
        missing: list[tuple[dict, float | None]] = []

        for item in bahan:
            grams = self._grams(item)
            found = self._api_lookup(item, grams) if grams else None
            if found:
                rincian.append(found)
            else:
                missing.append((item, grams))

        # Fallback web search untuk bahan utama yang belum ditemukan (bumbu kecil tidak perlu)
        web_text: dict[str, str] = {}
        important = sorted(
            (m for m in missing if m[0].get("kategori") in ("protein", "sayur_buah", "karbohidrat")),
            key=lambda m: -(m[1] or 0),
        )[:MAX_WEB_LOOKUPS]
        for item, _ in important:
            snippet = self._web_snippets(item)
            if snippet:
                web_text[item["nama"]] = snippet

        khasiat: list[str] = []
        catatan = ""
        llm_ok = False
        if self.use_llm:
            lines = []
            for item, grams in missing:
                line = f"- {item['nama']}: {format_qty(item['jumlah'], item['satuan'])}" + (f" (±{grams:.0f} g)" if grams else "")
                if item["nama"] in web_text:
                    line += f"\n  CUPLIKAN WEB: {web_text[item['nama']]}"
                lines.append(line)
            variables = {
                "resep": recipe.get("nama_resep"),
                "porsi": porsi,
                "semua_bahan": ", ".join(f"{b['nama']} {format_qty(b['jumlah'], b['satuan'])}" for b in bahan),
                "perlu_estimasi": ("\n".join(lines) or "(tidak ada)")[:6000],
                "catatan_web": WEB_NOTE if web_text else "",
            }
            try:
                result = invoke_structured(NutritionLLMOutput, NUTRITION_PROMPT, variables, temperature=0.1)
                llm_ok = True
                khasiat = result.khasiat
                catatan = result.catatan
                estimates = {normalize_name(e.nama): e for e in result.estimasi_bahan}
                still_missing = []
                for idx, (item, grams) in enumerate(missing):
                    est = estimates.get(normalize_name(item["nama"]))
                    if est is None and len(result.estimasi_bahan) == len(missing):
                        est = result.estimasi_bahan[idx]
                    if est is None:
                        still_missing.append((item, grams))
                        continue
                    values = NutrientValues(
                        kalori_kkal=est.kalori_kkal, protein_g=est.protein_g, lemak_g=est.lemak_g,
                        karbohidrat_g=est.karbohidrat_g, serat_g=est.serat_g,
                    )
                    source = "web_llm" if item["nama"] in web_text else "estimasi_llm"
                    rincian.append(IngredientNutrition(nama=item["nama"], jumlah_g=grams, nilai=values, sumber=source))
                missing = still_missing
            except Exception as exc:  # noqa: BLE001
                logger.warning("LLM nutrisi gagal: %s", exc)
                self.notes.append("LLM tidak tersedia; sebagian nilai gizi memakai perkiraan lokal.")

        for item, grams in missing:
            rincian.append(self._local_estimate(item, grams))

        total = NutrientValues()
        for entry in rincian:
            total = total.add(entry.nilai)
        total = total.scale(1.0)
        per_porsi = total.scale(1.0 / porsi)

        sources = [s for s in SOURCE_LABEL if s in {e.sumber for e in rincian}]
        sumber_data = ", ".join(SOURCE_LABEL[s] for s in sources) if sources else "-"

        rentang = None
        dalam_target = None
        if target_kalori:
            rentang = [round(target_kalori * 0.9, 1), round(target_kalori * 1.1, 1)]
            dalam_target = rentang[0] <= per_porsi.kalori_kkal <= rentang[1]

        order = [b["nama"] for b in bahan]
        notes = list(dict.fromkeys(self.notes))
        if catatan:
            notes.insert(0, catatan)
        info = NutritionInfo(
            per_porsi=per_porsi,
            total=total,
            rincian=sorted(rincian, key=lambda e: order.index(e.nama) if e.nama in order else 99),
            khasiat=khasiat or self._fallback_benefits(bahan),
            catatan=" ".join(notes) if (llm_ok or notes) else "Sebagian nilai gizi memakai perkiraan lokal.",
            target_kalori=target_kalori,
            rentang_target=rentang,
            dalam_target=dalam_target,
            sumber_data=sumber_data,
        )
        return info.model_dump()

    def nutrients_for(self, item: dict) -> NutrientValues:
        """Nilai gizi satu bahan (untuk menilai kandidat substitusi): USDA/wger -> data lokal, tanpa LLM."""
        grams = self._grams(item)
        found = self._api_lookup(item, grams) if grams else None
        return (found or self._local_estimate(item, grams)).nilai


def build_tool(ctx: Any):
    from langchain_core.tools import tool

    nutritionist = Nutritionist()

    @tool("nutritionist")
    def nutritionist_tool(recipe: dict, target_kalori: float | None = None) -> dict:
        """Hitung kalori, protein, lemak, karbohidrat, serat per porsi (USDA -> wger -> web search -> LLM)
        dan jelaskan khasiat nutrisinya."""
        return nutritionist.analyze(recipe, target_kalori)

    return nutritionist_tool
