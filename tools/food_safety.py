"""Tool food_safety: cek alergen (profil pengguna), pantangan, kombinasi bahan berisiko,
cara simpan, dan info recall pangan.

API eksternal: openFDA Food Enforcement (recall) — gratis, tanpa API key.
Rantai fallback:
- Recall        : openFDA -> web search (Firecrawl keyless) + LLM -> dilewati dengan catatan
- Catatan safety: LLM (utama -> cadangan) -> aturan lokal (alergen, risiko, cara simpan)
"""
from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any

from agents.schemas import AllergenHit, FoodSafetyLLMOutput, FoodSafetyReport, RecallInfo, WebRecallExtraction
from services.api_clients import OpenFDAClient
from services.firecrawl_client import FirecrawlClient
from services.llm import LLMUnavailableError, invoke_structured
from utils.ingredient_map import IngredientMap, get_ingredient_map, normalize_name
from utils.prompts import FOOD_SAFETY_PROMPT, RECALL_WEB_PROMPT

logger = logging.getLogger(__name__)

ALLERGEN_LABELS: dict[str, str] = {
    "kacang_tanah": "Kacang tanah",
    "kacang_pohon": "Kacang pohon (almond, mete, kenari, kemiri)",
    "susu": "Susu & produk susu (laktosa)",
    "telur": "Telur",
    "gluten": "Gandum / gluten",
    "kedelai": "Kedelai",
    "ikan": "Ikan",
    "seafood": "Udang, kepiting, kerang & cumi (seafood)",
    "wijen": "Wijen",
}

ALLERGEN_KEYWORDS: dict[str, list[str]] = {
    "kacang_tanah": ["kacang tanah", "selai kacang", "bumbu kacang", "bumbu pecel", "saus kacang", "kacang goreng", "peanut"],
    "kacang_pohon": ["almond", "kacang mete", "mete", "kenari", "walnut", "hazelnut", "pistachio", "pecan", "macadamia", "kemiri", "cashew"],
    "susu": ["susu", "keju", "mentega", "butter", "krim", "cream", "yogurt", "yoghurt", "whey", "ghee", "skm", "laktosa", "cheese", "milk"],
    "telur": ["telur", "mayones", "mayonnaise", "egg", "eggs"],
    "gluten": ["tepung terigu", "terigu", "tepung roti", "tepung panir", "tepung bumbu", "roti", "mie", "mi", "pasta",
               "spageti", "spaghetti", "makaroni", "kecap", "gandum", "oat", "barley", "wheat", "bread"],
    "kedelai": ["kedelai", "tahu", "tempe", "kecap", "tauco", "miso", "edamame", "soy", "tofu", "tempeh"],
    "ikan": ["ikan", "teri", "tongkol", "tuna", "salmon", "lele", "nila", "bandeng", "kembung", "kakap", "gurame",
             "sarden", "cakalang", "fish", "anchovy"],
    "seafood": ["udang", "kepiting", "rajungan", "kerang", "cumi", "sotong", "gurita", "lobster", "terasi", "ebi",
                "rebon", "saus tiram", "shrimp", "prawn", "crab", "squid", "oyster", "mussel", "clam"],
    "wijen": ["wijen", "tahini", "sesame"],
}

# Frasa yang menyebabkan salah deteksi (mis. "coconut milk" bukan susu sapi)
ALLERGEN_EXCLUDE_PHRASES: dict[str, list[str]] = {
    "susu": ["coconut milk", "susu kedelai", "soy milk", "peanut butter", "almond milk", "susu almond", "santan"],
    "gluten": ["kecap ikan", "fish sauce"],
    "kedelai": ["kecap ikan", "fish sauce"],
}

RISK_RULES: list[tuple[list[str], str]] = [
    (["telur", "egg"], "Telur: masak hingga putih dan kuning telur padat (±71°C) untuk mencegah Salmonella; jangan pakai telur retak/kotor."),
    (["ayam", "bebek", "unggas", "chicken"], "Unggas: masak hingga suhu inti 74°C (tidak ada cairan merah muda); cuci tangan, pisau, dan talenan setelah memegang ayam mentah."),
    (["daging giling", "daging sapi giling", "daging cincang"], "Daging giling: masak hingga suhu inti 71°C karena bakteri permukaan tercampur ke seluruh daging."),
    (["kerang", "cumi", "udang", "kepiting", "rajungan"], "Seafood: gunakan yang segar dan disimpan dingin; kerang yang tidak membuka setelah dimasak harus dibuang."),
    (["tongkol", "tuna", "kembung", "cakalang"], "Ikan tongkol/tuna/kembung harus sangat segar dan selalu dingin; ikan yang tidak segar dapat memicu keracunan histamin (scombroid)."),
    (["nasi", "beras"], "Nasi matang jangan dibiarkan di suhu ruang lebih dari 2 jam (risiko Bacillus cereus); dinginkan dan simpan di kulkas."),
    (["singkong", "daun singkong"], "Singkong dan daun singkong wajib dimasak matang sempurna untuk menghilangkan senyawa sianida alami."),
    (["kacang merah"], "Kacang merah kering: rendam lalu rebus mendidih minimal 10 menit untuk menonaktifkan lektin."),
    (["tauge", "kecambah"], "Tauge mentah berisiko membawa bakteri; seduh atau rebus sebentar, terutama untuk anak, lansia, dan ibu hamil."),
    (["santan"], "Masakan bersantan cepat basi: dinginkan dengan cepat, simpan di kulkas, dan habiskan dalam 1-2 hari."),
    (["madu"], "Madu tidak boleh diberikan kepada bayi di bawah 1 tahun (risiko botulisme)."),
    (["kentang"], "Buang bagian kentang yang berwarna hijau atau bertunas (mengandung solanin)."),
    (["jamur"], "Gunakan jamur budidaya dari penjual tepercaya; jangan memakai jamur liar."),
]

RAW_PROTEIN_WORDS = ["ayam", "daging", "ikan", "udang", "cumi", "kerang", "kepiting", "hati", "ceker", "iga"]
RAW_VEG_WORDS = ["timun", "mentimun", "selada", "kemangi", "lalapan", "kol", "kubis", "tomat"]

STORAGE_BY_CATEGORY: dict[str, str] = {
    "protein": "Protein mentah (daging/ayam/ikan): simpan di kulkas ≤4°C maksimal 1-2 hari, atau freezer -18°C; cairkan di kulkas, bukan di suhu ruang.",
    "sayur_buah": "Sayur & buah: simpan di laci sayur kulkas dalam wadah berventilasi; cuci tepat sebelum dipakai.",
    "karbohidrat": "Beras, tepung, mie kering: simpan di wadah kedap udara, tempat kering dan sejuk.",
    "bumbu_rempah": "Bumbu segar (bawang, cabai, jahe) di tempat kering berventilasi atau kulkas; bumbu bubuk di wadah tertutup rapat.",
    "pelengkap_saus": "Saus/kecap yang sudah dibuka simpan tertutup (sebagian perlu kulkas, cek label); santan segar harus di kulkas.",
}
STORAGE_COOKED = "Hasil masakan: dinginkan maksimal 2 jam setelah matang, simpan di wadah tertutup di kulkas 3-4 hari; panaskan ulang hingga mendidih/74°C."


def _contains_word(text: str, keyword: str) -> bool:
    return re.search(rf"(?<![a-z]){re.escape(keyword)}(?![a-z])", text) is not None


def _ingredient_text(item: dict) -> str:
    return normalize_name(f"{item.get('nama', '')} {item.get('nama_en', '')}")


def allergens_of(item: dict, imap: IngredientMap | None = None) -> set[str]:
    """Semua kunci alergen yang terkandung pada satu bahan."""
    imap = imap or get_ingredient_map()
    found = set(imap.allergens(item.get("nama", "")))
    base_text = _ingredient_text(item)
    for key, keywords in ALLERGEN_KEYWORDS.items():
        text = base_text
        for phrase in ALLERGEN_EXCLUDE_PHRASES.get(key, []):
            text = text.replace(phrase, " ")
        if any(_contains_word(text, kw) for kw in keywords):
            found.add(key)
    return found


def detect_allergens(ingredients: list[dict], alergi_keys: list[str], imap: IngredientMap | None = None) -> list[AllergenHit]:
    hits: list[AllergenHit] = []
    wanted = set(alergi_keys or [])
    if not wanted:
        return hits
    for item in ingredients:
        for key in sorted(allergens_of(item, imap) & wanted):
            hits.append(
                AllergenHit(bahan=item.get("nama", ""), alergen=ALLERGEN_LABELS.get(key, key),
                            keterangan="Mengandung/berisiko mengandung alergen dari profil Anda")
            )
    return hits


def parse_pantangan(text: str | list[str] | None) -> list[str]:
    if not text:
        return []
    if isinstance(text, list):
        parts = text
    else:
        parts = re.split(r"[,;\n]+", text)
    return [normalize_name(p) for p in parts if normalize_name(p)]


def detect_pantangan(ingredients: list[dict], pantangan: list[str], imap: IngredientMap | None = None) -> list[str]:
    imap = imap or get_ingredient_map()
    hits = []
    for item in ingredients:
        text = _ingredient_text(item)
        canonical = imap.canonical(item.get("nama", ""))
        for term in pantangan:
            if _contains_word(text, term) or imap.same_ingredient(canonical, term):
                hits.append(f"{item.get('nama')} (pantangan: {term})")
                break
    return hits


class FoodSafetyChecker:
    def __init__(self, fda: OpenFDAClient | None = None, imap: IngredientMap | None = None, use_llm: bool = True,
                 web: FirecrawlClient | None = None):
        self.fda = fda or OpenFDAClient()
        self.web = web or FirecrawlClient()
        self.imap = imap or get_ingredient_map()
        self.use_llm = use_llm

    # ------------------------------------------------------------ aturan lokal
    def local_risks(self, ingredients: list[dict]) -> list[str]:
        texts = [_ingredient_text(i) for i in ingredients]
        notes: list[str] = []
        for keywords, message in RISK_RULES:
            if any(_contains_word(t, kw) for t in texts for kw in keywords):
                notes.append(message)
        has_raw_protein = any(_contains_word(t, w) for t in texts for w in RAW_PROTEIN_WORDS)
        has_raw_veg = any(_contains_word(t, w) for t in texts for w in RAW_VEG_WORDS)
        if has_raw_protein and has_raw_veg:
            notes.append(
                "Kontaminasi silang: gunakan talenan & pisau terpisah untuk protein mentah dan sayur yang dimakan mentah (lalapan/timun/selada)."
            )
        return notes

    def local_storage(self, ingredients: list[dict]) -> list[str]:
        categories = []
        for item in ingredients:
            kategori = item.get("kategori")
            if kategori in STORAGE_BY_CATEGORY and kategori not in categories:
                categories.append(kategori)
        return [STORAGE_BY_CATEGORY[k] for k in categories] + [STORAGE_COOKED]

    # ------------------------------------------------------------ recall (API)
    def recalls(self, ingredients: list[dict], max_terms: int = 4) -> tuple[list[RecallInfo], str]:
        terms: list[tuple[str, str]] = []
        for item in ingredients:
            if item.get("kategori") not in ("protein", "sayur_buah", "pelengkap_saus"):
                continue
            english = self.imap.english(item.get("nama", "")) or item.get("nama_en") or ""
            english = re.sub(r"\b(raw|whole|fresh|dry|cooked|meat|white|long grain)\b", "", english.lower()).strip()
            english = re.sub(r"\s+", " ", english)
            if english and english not in [t[1] for t in terms]:
                terms.append((item.get("nama", ""), english))
            if len(terms) >= max_terms:
                break
        results: list[RecallInfo] = []
        try:
            for nama, term in terms:
                for recall in self.fda.food_recalls(term, days=365, limit=2):
                    results.append(
                        RecallInfo(
                            bahan=nama, produk=recall["produk"], alasan=recall["alasan"],
                            tanggal=recall["tanggal"], status=recall["status"],
                        )
                    )
            return results, "openFDA (data recall AS, 12 bulan terakhir)"
        except Exception as exc:  # noqa: BLE001
            logger.warning("openFDA gagal: %s — mencoba web search", exc)
        web_results = self.recalls_from_web([nama for nama, _ in terms])
        if web_results is not None:
            return results + web_results, "Web search + LLM (fallback openFDA)"
        return results, "openFDA & web search tidak tersedia (dilewati)"

    def recalls_from_web(self, names: list[str]) -> list[RecallInfo] | None:
        """Fallback recall: web search berita penarikan/peringatan lalu disaring LLM. None = gagal total."""
        if not names or not self.web.ready:
            return None
        query = f"penarikan produk recall BPOM {' '.join(names[:3])} {date.today().year}"
        try:
            text, urls = self.web.web_context(query, limit=5, max_chars=2000)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Web search recall gagal: %s", exc)
            return None
        if not text:
            return []
        if self.use_llm:
            try:
                extracted = invoke_structured(
                    WebRecallExtraction, RECALL_WEB_PROMPT, {"bahan": ", ".join(names), "cuplikan": text}, temperature=0.0,
                )
                return [
                    RecallInfo(bahan=r.bahan, produk=r.produk, alasan=r.alasan, tanggal=r.tanggal,
                               status="dari web", sumber="Web search", url=r.url)
                    for r in extracted.recall[:5]
                ]
            except Exception as exc:  # noqa: BLE001
                logger.warning("LLM gagal menyaring recall web: %s", exc)
        return []

    # ------------------------------------------------------------ LLM
    def llm_notes(self, recipe: dict, profile: dict) -> FoodSafetyLLMOutput | None:
        if not self.use_llm:
            return None
        bahan = ", ".join(f"{b['nama']} {b['jumlah']:g} {b['satuan']}" for b in recipe.get("bahan", []))
        langkah = " | ".join(recipe.get("langkah", [])[:12])
        alergi = ", ".join(ALLERGEN_LABELS.get(a, a) for a in profile.get("alergi", [])) or "tidak ada"
        variables = {"resep": recipe.get("nama_resep"), "bahan": bahan, "langkah": langkah[:1800], "alergi": alergi,
                     "pantangan": profile.get("pantangan") or "tidak ada"}
        try:
            return invoke_structured(FoodSafetyLLMOutput, FOOD_SAFETY_PROMPT, variables, temperature=0.2)
        except (LLMUnavailableError, Exception) as exc:  # noqa: BLE001
            logger.warning("LLM food safety gagal, memakai aturan lokal: %s", exc)
            return None

    # ------------------------------------------------------------ utama
    def check(self, recipe: dict, profile: dict, pantry_check: list[dict] | None = None, include_recall: bool = True) -> dict:
        ingredients = recipe.get("bahan", [])
        alergen = detect_allergens(ingredients, profile.get("alergi", []), self.imap)
        pantangan = detect_pantangan(ingredients, parse_pantangan(profile.get("pantangan")), self.imap)
        local_risk = self.local_risks(ingredients)
        storage = self.local_storage(ingredients)
        sources = ["Aturan keamanan pangan lokal"]

        recalls: list[RecallInfo] = []
        if include_recall:
            recalls, recall_source = self.recalls(ingredients)
            sources.append(recall_source)

        expiry = []
        for entry in pantry_check or []:
            if entry.get("kedaluwarsa_dekat"):
                expiry.append(
                    f"{entry.get('pantry_nama') or entry.get('nama')} mendekati kedaluwarsa "
                    f"({entry.get('tanggal_kedaluwarsa')}) — cek aroma/tekstur sebelum dipakai."
                )

        llm = self.llm_notes(recipe, profile)
        combos = list(local_risk)
        tips: list[str] = []
        note = "Ikuti prinsip 5 kunci keamanan pangan WHO: bersih, pisahkan mentah-matang, masak tuntas, suhu aman, bahan aman."
        if llm:
            sources.append("Analisis LLM")
            combos.extend(x for x in llm.kombinasi_berisiko if x not in combos)
            storage = [*llm.cara_simpan, *[s for s in storage if s not in llm.cara_simpan]][:8]
            tips = llm.tips_higiene
            note = llm.catatan_umum or note
        else:
            tips = [
                "Cuci tangan dengan sabun minimal 20 detik sebelum dan sesudah memegang bahan mentah.",
                "Cuci sayur di air mengalir; jangan mencuci ayam mentah di wastafel agar tidak memercik.",
            ]

        report = FoodSafetyReport(
            aman_untuk_profil=not alergen and not pantangan,
            alergen_terdeteksi=alergen,
            pantangan_terdeteksi=pantangan,
            kombinasi_berisiko=combos,
            cara_simpan=storage,
            tips_higiene=tips,
            peringatan_kedaluwarsa=expiry,
            recall=recalls,
            catatan=note,
            sumber=sources,
        )
        return report.model_dump()


def build_tool(ctx: Any):
    from langchain_core.tools import tool

    checker = FoodSafetyChecker()

    @tool("food_safety")
    def food_safety(recipe: dict, profile: dict, pantry_check: list[dict] | None = None) -> dict:
        """Cek keamanan pangan resep: alergen profil, pantangan, risiko & kombinasi bahan, cara simpan,
        tips higiene, dan bahan hampir kedaluwarsa."""
        # recall openFDA tidak ditampilkan lagi di aplikasi -> tidak dipanggil (lebih cepat)
        return checker.check(recipe, profile, pantry_check, include_recall=False)

    return food_safety
