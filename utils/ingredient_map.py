"""Kamus sinonim/terjemahan bahan Indonesia–Inggris (data/ingredient_map.csv).

Dipakai untuk:
- lookup API eksternal (nama Inggris),
- pencocokan nama bahan resep dengan pantry,
- penentuan kategori otomatis,
- konversi satuan (berat per pcs, densitas g/ml) dan deteksi alergen.
"""
from __future__ import annotations

import csv
import difflib
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from utils.config import INGREDIENT_MAP_PATH, KATEGORI_VALID

# Kata keterangan olahan yang tidak mengubah identitas bahan
DESCRIPTOR_WORDS = {
    "segar", "cincang", "dicincang", "iris", "diiris", "irisan", "potong", "dipotong", "potongan",
    "halus", "kasar", "dihaluskan", "geprek", "digeprek", "memarkan", "dimemarkan", "kupas", "dikupas",
    "utuh", "secukupnya", "matang", "mentah", "rebus", "direbus", "goreng", "digoreng", "parut", "diparut",
    "serut", "tipis", "tebal", "kecil", "besar", "sedang", "dadu", "korek", "bersih", "dibersihkan",
    "beku", "dingin", "hangat", "panas", "untuk", "menumis", "taburan", "taburan", "sesuai", "selera",
    "opsional", "fresh", "chopped", "sliced", "minced", "diced", "large", "small", "medium",
}


def normalize_name(name: str) -> str:
    """Huruf kecil, buang isi kurung, tanda baca, dan spasi ganda."""
    text = (name or "").lower().strip()
    text = re.sub(r"\(.*?\)", " ", text)
    text = re.sub(r"[^a-z0-9à-ÿ\s/-]", " ", text)
    text = text.replace("/", " ").replace("-", " ")
    return re.sub(r"\s+", " ", text).strip()


def strip_descriptors(name: str) -> str:
    words = [w for w in normalize_name(name).split() if w not in DESCRIPTOR_WORDS]
    return " ".join(words).strip()


def _to_float(value: str | None) -> float | None:
    if value is None:
        return None
    value = str(value).strip().replace(",", ".")
    if not value:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number > 0 else None


@dataclass
class IngredientInfo:
    nama: str
    sinonim: list[str] = field(default_factory=list)
    nama_en: str = ""
    kategori: str = "pelengkap_saus"
    gram_per_pcs: float | None = None
    gram_per_ml: float | None = None
    alergen: list[str] = field(default_factory=list)

    def all_names(self) -> list[str]:
        return [self.nama, *self.sinonim]


class IngredientMap:
    def __init__(self, path: Path | str = INGREDIENT_MAP_PATH):
        self.path = Path(path)
        self.items: list[IngredientInfo] = []
        self._index: dict[str, IngredientInfo] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                nama = (row.get("nama") or "").strip()
                if not nama:
                    continue
                kategori = (row.get("kategori") or "").strip()
                if kategori not in KATEGORI_VALID:
                    kategori = "pelengkap_saus"
                info = IngredientInfo(
                    nama=nama.lower(),
                    sinonim=[s.strip().lower() for s in (row.get("sinonim") or "").split("|") if s.strip()],
                    nama_en=(row.get("nama_en") or "").strip(),
                    kategori=kategori,
                    gram_per_pcs=_to_float(row.get("gram_per_pcs")),
                    gram_per_ml=_to_float(row.get("gram_per_ml")),
                    alergen=[a.strip() for a in (row.get("alergen") or "").split("|") if a.strip()],
                )
                self.items.append(info)
                for alias in info.all_names():
                    key = normalize_name(alias)
                    if key and key not in self._index:
                        self._index[key] = info
                en_key = normalize_name(info.nama_en)
                if en_key and en_key not in self._index:
                    self._index[en_key] = info
        # Kunci terpanjang dicek lebih dulu untuk pencocokan "mengandung"
        self._keys_by_length = sorted(self._index.keys(), key=len, reverse=True)

    def lookup(self, name: str) -> IngredientInfo | None:
        """Cari info bahan berdasarkan nama/sinonim (Indonesia atau Inggris)."""
        if not name:
            return None
        key = normalize_name(name)
        if key in self._index:
            return self._index[key]
        stripped = strip_descriptors(name)
        if stripped in self._index:
            return self._index[stripped]
        # Pencocokan berbasis kata utuh: "bawang putih cincang halus" -> "bawang putih"
        padded = f" {stripped or key} "
        for candidate in self._keys_by_length:
            if len(candidate) >= 3 and f" {candidate} " in padded:
                return self._index[candidate]
        close = difflib.get_close_matches(stripped or key, self._index.keys(), n=1, cutoff=0.86)
        if close:
            return self._index[close[0]]
        singular = self._singular(stripped or key)
        if singular and singular != (stripped or key):
            return self.lookup(singular)
        return None

    @staticmethod
    def _singular(text: str) -> str | None:
        """Bentuk tunggal kata Inggris terakhir: eggs -> egg, tomatoes -> tomato, onions -> onion."""
        words = text.split()
        if not words:
            return None
        last = words[-1]
        if len(last) > 4 and last.endswith("oes"):
            last = last[:-2]
        elif len(last) > 4 and last.endswith("ies"):
            last = last[:-3] + "y"
        elif len(last) > 3 and last.endswith("s") and not last.endswith("ss"):
            last = last[:-1]
        else:
            return None
        return " ".join([*words[:-1], last])

    def canonical(self, name: str) -> str:
        info = self.lookup(name)
        return info.nama if info else (strip_descriptors(name) or normalize_name(name))

    def kategori(self, name: str) -> str | None:
        info = self.lookup(name)
        return info.kategori if info else None

    def english(self, name: str) -> str | None:
        info = self.lookup(name)
        return info.nama_en if info and info.nama_en else None

    def gram_per_pcs(self, name: str) -> float | None:
        info = self.lookup(name)
        return info.gram_per_pcs if info else None

    def gram_per_ml(self, name: str) -> float | None:
        info = self.lookup(name)
        return info.gram_per_ml if info else None

    def allergens(self, name: str) -> list[str]:
        info = self.lookup(name)
        return list(info.alergen) if info else []

    def reverse_english(self, english_name: str) -> str | None:
        """Terjemahkan nama Inggris (mis. dari TheMealDB) ke nama Indonesia bila ada."""
        info = self.lookup(english_name)
        return info.nama if info else None

    def same_ingredient(self, name_a: str, name_b: str) -> bool:
        """True bila dua nama merujuk ke bahan yang sama."""
        if not name_a or not name_b:
            return False
        info_a, info_b = self.lookup(name_a), self.lookup(name_b)
        if info_a and info_b:
            return info_a.nama == info_b.nama
        a, b = strip_descriptors(name_a), strip_descriptors(name_b)
        if not a or not b:
            return False
        if a == b:
            return True
        return difflib.SequenceMatcher(None, a, b).ratio() >= 0.88


@lru_cache(maxsize=1)
def get_ingredient_map() -> IngredientMap:
    return IngredientMap()
