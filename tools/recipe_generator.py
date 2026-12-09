"""Tool recipe_generator: cari referensi resep lalu generate SATU resep terstruktur.

API eksternal: TheMealDB (referensi resep, kunci uji publik "1").
Rantai fallback:
- Referensi : TheMealDB -> web search (Firecrawl keyless) -> tanpa referensi
- Penyusun  : LLM model utama -> LLM model cadangan -> resep TheMealDB dikonversi ke format lokal
Setiap resep divalidasi (waktu, kesulitan, diet, keterbatasan memasak, alergi, pantangan, mode pantry).
"""
from __future__ import annotations

import logging
import random
import re
from typing import Any

from agents.schemas import Recipe
from services.api_clients import TheMealDBClient
from services.firecrawl_client import FirecrawlClient
from services.llm import LLMUnavailableError, invoke_structured
from tools.food_safety import ALLERGEN_LABELS, detect_allergens, detect_pantangan, parse_pantangan
from utils.config import KATEGORI_BUMBU, KATEGORI_LABEL
from utils.ingredient_map import IngredientMap, get_ingredient_map, normalize_name
from utils.prompts import BELANJA_RULES, PANTRY_ONLY_RULES, RECIPE_PROMPT, RECIPE_WEB_NOTE
from utils.units import format_qty, format_rupiah, parse_measure

logger = logging.getLogger(__name__)

CUISINE_OPTIONS = [
    "Bebas", "Indonesia", "Jawa", "Sunda", "Padang/Minang", "Betawi", "Bali", "Manado", "Chinese",
    "Japanese", "Korea", "Thai", "Vietnam", "Malaysia", "India", "Timur Tengah", "Italia", "Western", "Meksiko",
]
CUISINE_TO_AREA = {
    "Chinese": "Chinese", "Japanese": "Japanese", "Thai": "Thai", "Vietnam": "Vietnamese", "Malaysia": "Malaysian",
    "India": "Indian", "Timur Tengah": "Moroccan", "Italia": "Italian", "Western": "American", "Meksiko": "Mexican",
}

DIET_OPTIONS = [
    "halal", "vegetarian", "vegan", "rendah gula", "rendah garam", "tinggi protein",
    "rendah lemak", "rendah karbohidrat", "bebas gluten", "bebas laktosa",
]

_MEAT_FISH = [
    "ayam", "daging", "sapi", "kambing", "domba", "babi", "bebek", "ikan", "udang", "cumi", "kepiting", "kerang",
    "teri", "ebi", "terasi", "kaldu ayam", "kaldu sapi", "sosis", "kornet", "bakso", "hati", "ampela", "babat",
    "iga", "tetelan", "sarden", "tuna", "tongkol", "salmon", "lele", "nila", "bandeng", "kembung", "gurame",
    "kakap", "smoked beef", "bacon", "ham", "gelatin", "saus tiram", "kecap ikan", "rajungan", "ceker", "chicken",
    "beef", "pork", "fish", "shrimp",
]
DIET_FORBIDDEN: dict[str, list[str]] = {
    "vegetarian": _MEAT_FISH,
    "vegan": _MEAT_FISH + ["telur", "susu", "keju", "mentega", "butter", "krim", "yogurt", "yoghurt", "madu", "mayones",
                           "whey", "ghee", "susu kental manis", "egg", "milk", "cheese", "honey"],
    "halal": ["babi", "pork", "bacon", "ham", "lard", "angciu", "arak", "ciu", "wine", "mirin", "sake", "rum", "bir",
              "beer", "brandy", "char siu", "lap cheong"],
    "bebas gluten": ["tepung terigu", "terigu", "tepung roti", "tepung panir", "tepung bumbu", "roti", "mie", "mi",
                     "pasta", "spageti", "makaroni", "gandum", "oat", "kecap manis", "kecap asin"],
    "bebas laktosa": ["susu", "keju", "krim", "yogurt", "yoghurt", "susu kental manis", "whey"],
}
DIET_EXCEPTIONS: dict[str, list[str]] = {
    "vegan": ["santan", "susu kedelai", "susu almond", "coconut milk"],
    "bebas laktosa": ["santan", "susu kedelai", "susu almond", "coconut milk"],
    "vegetarian": ["kaldu jamur"],
}

KITCHEN_TOOLS: dict[str, list[str]] = {
    "kompor": ["kompor", "kompor gas", "kompor listrik", "kompor induksi", "stove"],
    "wajan": ["wajan", "teflon", "penggorengan", "wok", "kuali", "frying pan", "pan", "wajan anti lengket"],
    "panci": ["panci", "pot", "saucepan", "panci sup"],
    "rice cooker": ["rice cooker", "magic com", "magic jar", "penanak nasi"],
    "kukusan": ["kukusan", "dandang", "steamer", "pengukus"],
    "oven": ["oven", "oven listrik", "oven tangkring", "oven gas"],
    "microwave": ["microwave", "microwave oven"],
    "air fryer": ["air fryer", "airfryer"],
    "blender": ["blender", "chopper", "food processor", "penghalus"],
    "ulekan": ["ulekan", "cobek", "lumpang"],
    "panci presto": ["panci presto", "presto", "pressure cooker"],
    "grill": ["grill", "panggangan", "alat panggang", "grill pan", "griddle", "pemanggang"],
    "mixer": ["mixer", "hand mixer", "stand mixer"],
    "slow cooker": ["slow cooker"],
    "toaster": ["toaster", "pemanggang roti"],
}
ALAT_OPTIONS = list(KITCHEN_TOOLS.keys())

# Keterbatasan memasak di profil -> alat yang tidak boleh dipakai & kata kunci teknik di langkah
KETERBATASAN_OPTIONS: dict[str, dict[str, list[str]]] = {
    "Tidak punya oven": {"alat": ["oven"]},
    "Tidak punya microwave": {"alat": ["microwave"]},
    "Tidak punya air fryer": {"alat": ["air fryer"]},
    "Tidak punya blender": {"alat": ["blender"]},
    "Tidak punya mixer": {"alat": ["mixer"]},
    "Tidak punya kukusan": {"alat": ["kukusan"]},
    "Tidak punya rice cooker": {"alat": ["rice cooker"]},
    "Tidak punya panci presto": {"alat": ["panci presto"]},
    "Tidak punya ulekan": {"alat": ["ulekan"]},
    "Tidak bisa membakar / memanggang": {"alat": ["grill", "oven", "toaster"],
                                         "teknik": ["bakar", "dibakar", "panggang", "dipanggang", "memanggang"]},
    "Tidak bisa menggoreng banyak minyak (deep fry)": {"teknik": ["deep fry", "deep-fry", "minyak banyak",
                                                                 "terendam minyak"]},
    "Hanya punya 1 kompor": {},
}
_NEGATION = ("tidak punya", "tak punya", "gak punya", "ga punya", "nggak punya", "enggak punya", "tanpa", "no ",
             "don't have", "dont have")


def canonical_keterbatasan(text: str) -> str:
    """Rapikan teks keterbatasan: 'gak punya oven' -> 'Tidak punya oven'; teks lain dipertahankan."""
    raw = (text or "").strip()
    norm = normalize_name(raw)
    for option in KETERBATASAN_OPTIONS:
        if normalize_name(option) == norm:
            return option
    if "bakar" in norm or "panggang" in norm:
        return "Tidak bisa membakar / memanggang"
    tool = canonical_tool(norm)
    if tool and any(neg.strip() in norm for neg in _NEGATION):
        option = f"Tidak punya {tool}"
        if option in KETERBATASAN_OPTIONS:
            return option
    return raw[:1].upper() + raw[1:]


def keterbatasan_rules(items: list[str]) -> tuple[set[str], list[str]]:
    """(alat terlarang, kata kunci teknik terlarang) dari daftar keterbatasan (pilihan baku atau teks bebas)."""
    tools: set[str] = set()
    techniques: list[str] = []
    for item in items or []:
        rule = KETERBATASAN_OPTIONS.get(item)
        if rule is None:
            text = normalize_name(item)
            rule = {"alat": [], "teknik": []}
            tool = canonical_tool(text)
            if tool and any(text.startswith(neg.strip()) or neg in text for neg in _NEGATION):
                rule["alat"].append(tool)
            if "bakar" in text or "panggang" in text:
                rule = {"alat": [*rule["alat"], "grill"], "teknik": KETERBATASAN_OPTIONS["Tidak bisa membakar / memanggang"]["teknik"]}
        tools.update(rule.get("alat", []))
        techniques.extend(t for t in rule.get("teknik", []) if t not in techniques)
    return tools, techniques


def _contains_word(text: str, keyword: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(keyword)}(?![a-z])", text) is not None


def canonical_tool(name: str) -> str | None:
    text = normalize_name(name)
    best: tuple[int, str] | None = None
    for canonical, aliases in KITCHEN_TOOLS.items():
        for alias in aliases:
            if _contains_word(text, alias) and (best is None or len(alias) > best[0]):
                best = (len(alias), canonical)
    return best[1] if best else None


def diet_violations(ingredients: list[dict], diets: list[str]) -> list[str]:
    problems = []
    for diet in diets:
        forbidden = DIET_FORBIDDEN.get(diet)
        if not forbidden:
            continue
        for item in ingredients:
            text = normalize_name(f"{item.get('nama', '')} {item.get('nama_en', '')}")
            for exception in DIET_EXCEPTIONS.get(diet, []):
                text = text.replace(exception, " ")
            hit = next((kw for kw in forbidden if _contains_word(text, kw)), None)
            if hit:
                problems.append(f"Bahan '{item.get('nama')}' tidak sesuai diet {diet} (mengandung '{hit}')")
    return problems


def validate_recipe(recipe: Recipe, constraints: dict, pantry_check: list[dict] | None = None,
                    imap: IngredientMap | None = None) -> list[str]:
    """Kembalikan daftar pelanggaran batasan (kosong = valid)."""
    imap = imap or get_ingredient_map()
    bahan = [b.model_dump() for b in recipe.bahan]
    problems: list[str] = []

    max_time = constraints.get("waktu_maks")
    if max_time and recipe.total_waktu_menit > max_time:
        problems.append(f"Total waktu {recipe.total_waktu_menit} menit melebihi batas {max_time} menit")
    if constraints.get("kesulitan") and recipe.tingkat_kesulitan != constraints["kesulitan"]:
        problems.append(f"Tingkat kesulitan '{recipe.tingkat_kesulitan}' harus '{constraints['kesulitan']}'")

    for hit in detect_allergens(bahan, constraints.get("alergi", []), imap):
        problems.append(f"Bahan '{hit.bahan}' mengandung alergen pengguna: {hit.alergen}")
    for hit in detect_pantangan(bahan, parse_pantangan(constraints.get("pantangan")), imap):
        problems.append(f"Bahan pantangan dipakai: {hit}")
    problems.extend(diet_violations(bahan, constraints.get("diet", [])))

    forbidden_tools, forbidden_techniques = keterbatasan_rules(constraints.get("keterbatasan") or [])
    for alat in recipe.alat_masak:
        canonical = canonical_tool(alat)
        if canonical and canonical in forbidden_tools:
            problems.append(f"Alat '{alat}' tidak bisa dipakai pengguna (keterbatasan memasak)")
    steps_text = normalize_name(" ".join(recipe.langkah))
    for keyword in forbidden_techniques:
        if _contains_word(steps_text, keyword):
            problems.append(f"Langkah memakai teknik '{keyword}' yang tidak bisa dilakukan pengguna")
            break

    if constraints.get("pantry_only") and pantry_check:
        for entry in pantry_check:
            status = entry.get("status")
            if status == "tidak_ada":
                problems.append(f"Bahan '{entry['nama']}' tidak ada di pantry (mode hanya dari pantry)")
            elif status == "kurang":
                problems.append(
                    f"Jumlah '{entry['nama']}' melebihi stok pantry (stok {entry.get('stok_teks')}, kurang {entry.get('kurang'):g})"
                )
            elif status in ("bumbu_habis", "kedaluwarsa"):
                problems.append(f"Bahan '{entry['nama']}' berstatus {status.replace('_', ' ')} di pantry")
    return problems


def _main_protein_terms(pantry_items: list[dict], imap: IngredientMap) -> list[str]:
    terms = []
    for item in pantry_items:
        if item.get("kategori") != "protein":
            continue
        english = imap.english(item.get("nama", "")) or ""
        english = re.sub(r"\b(raw|whole|meat|dry|fresh|cooked|canned|plain|milk)\b", "", english.lower())
        english = re.sub(r"\s+", " ", english).strip()
        if english and english not in terms:
            terms.append(english)
    return terms


class RecipeGenerator:
    def __init__(self, mealdb: TheMealDBClient | None = None, imap: IngredientMap | None = None,
                 web: FirecrawlClient | None = None):
        self.mealdb = mealdb or TheMealDBClient()
        self.web = web or FirecrawlClient()
        self.imap = imap or get_ingredient_map()

    # ------------------------------------------------------------ referensi TheMealDB
    def fetch_references(self, constraints: dict, pantry_items: list[dict]) -> dict:
        """Ambil maks. 5 nama resep + 1 detail sebagai inspirasi. Tidak pernah raise."""
        result: dict[str, Any] = {"nama": [], "detail": None, "sumber": "TheMealDB", "error": None, "kandidat": [],
                                  "web": ""}
        try:
            candidates: list[dict] = []
            diets = constraints.get("diet", [])
            if "vegan" in diets:
                candidates = self.mealdb.filter_by_category("Vegan")
            elif "vegetarian" in diets:
                candidates = self.mealdb.filter_by_category("Vegetarian")
            area = CUISINE_TO_AREA.get(constraints.get("cuisine") or "")
            if not candidates and area:
                candidates = self.mealdb.filter_by_area(area)
            if not candidates:
                for term in _main_protein_terms(pantry_items, self.imap)[:2]:
                    candidates = self.mealdb.filter_by_ingredient(term)
                    if candidates:
                        break
            if not candidates:
                candidates = self.mealdb.search_by_name("chicken" if "vegetarian" not in diets else "vegetable")
            random.shuffle(candidates)
            result["kandidat"] = candidates[:8]
            result["nama"] = [c.get("strMeal") for c in candidates[:5] if c.get("strMeal")]
            if candidates:
                detail = self.mealdb.lookup(candidates[0]["idMeal"])
                if detail:
                    result["detail"] = detail
        except Exception as exc:  # noqa: BLE001
            logger.warning("TheMealDB tidak tersedia: %s", exc)
            result["error"] = str(exc)[:200]
        if not result["nama"]:
            self._web_references(constraints, pantry_items, result)
        return result

    def _web_references(self, constraints: dict, pantry_items: list[dict], result: dict) -> None:
        """Fallback: cari ide resep lewat web search (Firecrawl keyless)."""
        if not self.web.ready:
            return
        main = next((p["nama"] for p in pantry_items if p.get("kategori") == "protein"), "")
        cuisine = "" if (constraints.get("cuisine") or "Bebas") == "Bebas" else constraints["cuisine"]
        diet = " ".join(d for d in constraints.get("diet", []) if d in ("vegetarian", "vegan", "halal"))
        query = re.sub(r"\s+", " ", f"resep {cuisine} {main} {diet} {constraints.get('kesulitan', '')} rumahan").strip()
        try:
            results = self.web.search(query, limit=5)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Web search referensi resep gagal: %s", exc)
            return
        titles = [r["title"] for r in results if r.get("title")]
        if titles:
            result["nama"] = titles[:5]
            result["web"] = "\n".join(f"- {r['title']}: {r.get('description', '')[:160]}" for r in results[:5])
            result["sumber"] = "web search"

    @staticmethod
    def _reference_text(refs: dict) -> str:
        if not refs.get("nama"):
            return "(tidak ada referensi; buat resep orisinal)"
        if refs.get("web"):
            return f"{RECIPE_WEB_NOTE}\n{refs['web'][:1200]}"
        text = "Nama resep: " + ", ".join(refs["nama"])
        detail = refs.get("detail")
        if detail:
            ingredients = ", ".join(f"{n} ({m})" for n, m in TheMealDBClient.ingredients_of(detail)[:15])
            text += f"\nContoh detail '{detail.get('strMeal')}' ({detail.get('strArea')}): {ingredients}"
        return text

    # ------------------------------------------------------------ prompt
    def build_prompt(self, constraints: dict, pantry_items: list[dict], refs: dict, feedback: list[str],
                     avoid_names: list[str]) -> dict:
        """Variabel untuk RECIPE_PROMPT (ChatPromptTemplate)."""
        porsi = constraints["porsi"]
        lines = [
            f"Jumlah porsi: {porsi}",
            f"Cuisine: {constraints.get('cuisine') or 'Bebas'}",
            f"Waktu total maksimal: {constraints.get('waktu_maks')} menit",
            f"Tingkat kesulitan: {constraints.get('kesulitan')}",
            f"Preferensi diet: {', '.join(constraints.get('diet') or []) or 'tidak ada'}",
            f"Keterbatasan memasak (WAJIB dipatuhi, jangan pakai alat/teknik ini): "
            f"{'; '.join(constraints.get('keterbatasan') or []) or 'tidak ada'}",
            f"Alergi (WAJIB dihindari): {', '.join(ALLERGEN_LABELS.get(a, a) for a in constraints.get('alergi', [])) or 'tidak ada'}",
            f"Pantangan lain (WAJIB dihindari): {constraints.get('pantangan') or 'tidak ada'}",
        ]
        if constraints.get("rentang_kalori"):
            low, high = constraints["rentang_kalori"]
            lines.append(f"Target kalori per porsi: {constraints['target_kalori']:.0f} kkal (rentang {low:.0f}-{high:.0f} kkal)")
        if constraints.get("catatan"):
            lines.append(f"Catatan tambahan pengguna: {constraints['catatan']}")

        if constraints.get("pantry_only"):
            mode_text = PANTRY_ONLY_RULES
        else:
            budget = constraints.get("budget")
            mode_text = BELANJA_RULES.format(budget=format_rupiah(budget) if budget else "(tidak dibatasi)")

        pantry_lines = []
        for item in pantry_items:
            kategori = KATEGORI_LABEL.get(item.get("kategori"), item.get("kategori"))
            if item.get("kategori") in KATEGORI_BUMBU:
                stok = f"status: {item.get('status_bumbu')}"
            else:
                stok = f"stok: {format_qty(item.get('jumlah'), item.get('satuan'))}"
            exp = f", kedaluwarsa {item['tanggal_kedaluwarsa']}" if item.get("tanggal_kedaluwarsa") else ""
            pantry_lines.append(f"- {item['nama']} [{kategori}] {stok}{exp}")
        pantry_text = "\n".join(pantry_lines[:60]) or "(pantry kosong)"

        extra = []
        if avoid_names:
            extra.append("JANGAN membuat resep yang sama dengan: " + ", ".join(avoid_names[-5:]))
        if feedback:
            extra.append("PERBAIKI DARI PERCOBAAN SEBELUMNYA:\n" + "\n".join(f"- {f}" for f in feedback))
        return {
            "batasan": "\n".join(lines),
            "aturan_mode": mode_text,
            "pantry": pantry_text,
            "sumber_referensi": refs.get("sumber", "TheMealDB"),
            "referensi": self._reference_text(refs),
            "tambahan": "".join(f"{part}\n\n" for part in extra),
        }

    # ------------------------------------------------------------ pasca-proses
    @staticmethod
    def normalize(recipe: Recipe, constraints: dict) -> Recipe:
        recipe.porsi = int(constraints["porsi"])
        recipe.total_waktu_menit = max(1, recipe.total_waktu_menit, recipe.waktu_persiapan_menit + recipe.waktu_masak_menit)
        recipe.langkah = [re.sub(r"^\s*(langkah\s*)?\d+[\.\)\:-]\s*", "", s, flags=re.IGNORECASE).strip() for s in recipe.langkah if s.strip()]
        if not recipe.cuisine:
            recipe.cuisine = constraints.get("cuisine") or "Bebas"
        merged: dict[str, Any] = {}
        for item in recipe.bahan:  # gabungkan bahan duplikat
            key = f"{normalize_name(item.nama)}|{item.satuan}"
            if key in merged:
                merged[key].jumlah += item.jumlah
            else:
                merged[key] = item
        recipe.bahan = list(merged.values())
        return recipe

    def remove_unavailable_bumbu(self, recipe: Recipe, pantry_check: list[dict]) -> tuple[Recipe, list[str]]:
        """Mode pantry: buang bumbu yang tidak tersedia (bila masih melanggar setelah koreksi)."""
        removed = []
        keep = []
        for item, entry in zip(recipe.bahan, pantry_check):
            if entry.get("tipe") == "bumbu" and entry.get("status") in ("tidak_ada", "bumbu_habis", "kedaluwarsa"):
                removed.append(item.nama)
                continue
            keep.append(item)
        if removed and keep:
            recipe.bahan = keep
        return recipe, removed

    # ------------------------------------------------------------ fallback tanpa LLM
    def recipe_from_mealdb(self, refs: dict, constraints: dict) -> Recipe | None:
        details = [refs.get("detail")] if refs.get("detail") else []
        for cand in refs.get("kandidat", [])[1:3]:
            try:
                detail = self.mealdb.lookup(cand["idMeal"])
                if detail:
                    details.append(detail)
            except Exception:  # noqa: BLE001
                break
        for detail in details:
            bahan = []
            for name, measure in TheMealDBClient.ingredients_of(detail):
                qty, unit = parse_measure(measure)
                info = self.imap.lookup(name)
                bahan.append(
                    {
                        "nama": info.nama if info else name.lower(), "nama_en": name, "jumlah": max(qty, 0.1), "satuan": unit,
                        "ukuran_rumah_tangga": measure or None, "kategori": info.kategori if info else "pelengkap_saus",
                    }
                )
            steps = [s.strip() for s in re.split(r"[\r\n]+|(?<=\.)\s+(?=[A-Z])", detail.get("strInstructions") or "") if len(s.strip()) > 3]
            try:
                recipe = Recipe(
                    nama_resep=detail.get("strMeal") or "Resep cadangan",
                    deskripsi="Resep cadangan dari TheMealDB (LLM sedang tidak tersedia; teks asli berbahasa Inggris).",
                    cuisine=detail.get("strArea") or constraints.get("cuisine") or "Bebas",
                    porsi=constraints["porsi"],
                    waktu_persiapan_menit=10,
                    waktu_masak_menit=max(5, int(constraints.get("waktu_maks") or 45) - 10),
                    total_waktu_menit=int(constraints.get("waktu_maks") or 45),
                    tingkat_kesulitan=constraints.get("kesulitan") or "sedang",
                    alat_masak=["kompor", "wajan"],
                    bahan=bahan,
                    langkah=steps[:15] or ["Ikuti instruksi pada sumber resep TheMealDB."],
                    tips=["Takaran asli resep biasanya untuk ±4 porsi; sesuaikan dengan kebutuhan."],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Konversi resep TheMealDB gagal: %s", exc)
                continue
            problems = [p for p in validate_recipe(recipe, constraints, None, self.imap) if "alergen" in p or "diet" in p or "pantangan" in p]
            if not problems:
                return recipe
        return None

    # ------------------------------------------------------------ utama
    def generate(self, constraints: dict, pantry_items: list[dict], feedback: list[str] | None = None,
                 avoid_names: list[str] | None = None, matcher: Any = None) -> dict:
        """Generate satu resep. `matcher(bahan) -> pantry_check` dipakai untuk validasi mode pantry."""
        feedback = list(feedback or [])
        warnings: list[str] = []
        refs = self.fetch_references(constraints, pantry_items)
        if refs.get("error"):
            if refs.get("web"):
                warnings.append("TheMealDB tidak dapat diakses; referensi resep diambil dari web search.")
            else:
                warnings.append("TheMealDB dan web search tidak tersedia; resep dibuat oleh LLM tanpa referensi.")

        prompt = self.build_prompt(constraints, pantry_items, refs, feedback, avoid_names or [])
        try:
            recipe = invoke_structured(Recipe, RECIPE_PROMPT, prompt)
        except (LLMUnavailableError, Exception) as exc:  # noqa: BLE001
            logger.error("LLM gagal membuat resep: %s", exc)
            fallback = self.recipe_from_mealdb(refs, constraints)
            if fallback is None:
                raise RuntimeError(f"Gagal membuat resep: LLM dan TheMealDB tidak tersedia ({exc})") from exc
            fallback = self.normalize(fallback, constraints)
            warnings.append("LLM tidak tersedia; menampilkan resep cadangan dari TheMealDB (perlu penyesuaian manual).")
            return {"recipe": fallback.model_dump(), "sumber": "TheMealDB (fallback)", "warnings": warnings, "violations": []}

        recipe = self.normalize(recipe, constraints)
        check = matcher([b.model_dump() for b in recipe.bahan]) if matcher else None
        problems = validate_recipe(recipe, constraints, check, self.imap)
        if problems:
            logger.info("Resep melanggar batasan, minta koreksi: %s", problems)
            correction = self.build_prompt(constraints, pantry_items, refs, feedback + problems, avoid_names or [])
            correction["tambahan"] += "Resep sebelumnya MELANGGAR batasan di atas. Buat ulang dengan memperbaiki semua pelanggaran.\n\n"
            try:
                fixed = self.normalize(invoke_structured(Recipe, RECIPE_PROMPT, correction), constraints)
                fixed_check = matcher([b.model_dump() for b in fixed.bahan]) if matcher else None
                fixed_problems = validate_recipe(fixed, constraints, fixed_check, self.imap)
                if len(fixed_problems) <= len(problems):
                    recipe, check, problems = fixed, fixed_check, fixed_problems
            except Exception as exc:  # noqa: BLE001
                logger.warning("Koreksi resep gagal: %s", exc)

        if problems and constraints.get("pantry_only") and check:
            recipe, removed = self.remove_unavailable_bumbu(recipe, check)
            if removed:
                warnings.append("Bumbu yang tidak ada di pantry dihapus dari resep: " + ", ".join(removed))
                check = matcher([b.model_dump() for b in recipe.bahan]) if matcher else None
                problems = validate_recipe(recipe, constraints, check, self.imap)

        if constraints.get("kesulitan") and recipe.tingkat_kesulitan != constraints["kesulitan"]:
            problems = [p for p in problems if "Tingkat kesulitan" not in p]
            warnings.append(f"LLM menilai resep ini '{recipe.tingkat_kesulitan}', bukan '{constraints['kesulitan']}'.")
        for problem in problems:
            warnings.append(f"Belum terpenuhi: {problem}")

        if refs.get("web"):
            sumber = "Web search + LLM"
        elif refs.get("nama"):
            sumber = "TheMealDB + LLM"
        else:
            sumber = "LLM"
        return {"recipe": recipe.model_dump(), "sumber": sumber, "warnings": warnings, "violations": problems,
                "referensi": refs.get("nama", [])}


def build_tool(ctx: Any):
    from langchain_core.tools import tool

    from tools.pantry import PantryTool

    generator = RecipeGenerator()
    matcher_tool = PantryTool()

    @tool("recipe_generator")
    def recipe_generator(constraints: dict, pantry_items: list[dict] | None = None, feedback: list[str] | None = None,
                         avoid_names: list[str] | None = None) -> dict:
        """Generate SATU resep (Bahasa Indonesia, satuan g/ml/pcs) memakai referensi TheMealDB/web search dan LLM,
        patuh pada waktu, kesulitan, diet, keterbatasan memasak, alergi, dan mode pantry."""
        items = pantry_items or []
        matcher = (lambda bahan: matcher_tool.match_recipe(bahan, items)) if constraints.get("pantry_only") else None
        return generator.generate(constraints, items, feedback, avoid_names, matcher)

    return recipe_generator
