"""Logika satuan universal: hanya gram (g), mililiter (ml), dan pcs.

- Normalisasi alias satuan (kg, liter, butir, siung, sdm, ...) ke g/ml/pcs
- Konversi antar satuan memakai data berat per pcs & densitas dari ingredient_map.csv
- Perbandingan stok pantry vs kebutuhan resep
- Format angka (pemisah ribuan koma, mis. 100,000) & Rupiah
"""
from __future__ import annotations

import math
import re
from fractions import Fraction

from utils.ingredient_map import IngredientMap, get_ingredient_map

BASE_UNITS = ("g", "ml", "pcs")

# alias -> (satuan dasar, faktor pengali)
UNIT_ALIASES: dict[str, tuple[str, float]] = {
    "g": ("g", 1), "gr": ("g", 1), "grm": ("g", 1), "gram": ("g", 1), "grams": ("g", 1),
    "kg": ("g", 1000), "kilo": ("g", 1000), "kilogram": ("g", 1000), "ons": ("g", 100),
    "mg": ("g", 0.001), "oz": ("g", 28.35), "ounce": ("g", 28.35), "lb": ("g", 453.6), "lbs": ("g", 453.6),
    "pound": ("g", 453.6),
    "ml": ("ml", 1), "mililiter": ("ml", 1), "milliliter": ("ml", 1), "cc": ("ml", 1),
    "l": ("ml", 1000), "lt": ("ml", 1000), "ltr": ("ml", 1000), "liter": ("ml", 1000), "litre": ("ml", 1000),
    "pcs": ("pcs", 1), "pc": ("pcs", 1), "piece": ("pcs", 1), "pieces": ("pcs", 1), "buah": ("pcs", 1),
    "butir": ("pcs", 1), "biji": ("pcs", 1), "siung": ("pcs", 1), "lembar": ("pcs", 1), "lbr": ("pcs", 1),
    "batang": ("pcs", 1), "btg": ("pcs", 1), "ekor": ("pcs", 1), "potong": ("pcs", 1), "ptg": ("pcs", 1),
    "bungkus": ("pcs", 1), "bks": ("pcs", 1), "sachet": ("pcs", 1), "saset": ("pcs", 1),
    "kaleng": ("pcs", 1), "papan": ("pcs", 1), "keping": ("pcs", 1), "clove": ("pcs", 1),
    "cloves": ("pcs", 1), "slice": ("pcs", 1), "slices": ("pcs", 1), "whole": ("pcs", 1),
    "tangkai": ("pcs", 1), "bonggol": ("pcs", 1), "sisir": ("pcs", 1),
}

# Ukuran rumah tangga -> (satuan dasar, faktor)
HOUSEHOLD_UNITS: dict[str, tuple[str, float]] = {
    "sdm": ("ml", 15), "sendok makan": ("ml", 15), "tbsp": ("ml", 15), "tbs": ("ml", 15),
    "tablespoon": ("ml", 15), "tablespoons": ("ml", 15),
    "sdt": ("ml", 5), "sendok teh": ("ml", 5), "tsp": ("ml", 5), "teaspoon": ("ml", 5), "teaspoons": ("ml", 5),
    "gelas": ("ml", 240), "cangkir": ("ml", 240), "cup": ("ml", 240), "cups": ("ml", 240),
    "mangkuk": ("ml", 300), "centong": ("g", 100),
    "ikat": ("g", 250), "genggam": ("g", 30), "ruas": ("g", 10), "jumput": ("g", 0.5),
    "sejumput": ("g", 0.5), "pinch": ("g", 0.5), "dash": ("ml", 0.6),
}

# Pengganti bila densitas tidak diketahui
DEFAULT_GRAM_PER_ML = 1.0


def normalize_unit(unit: str | None) -> tuple[str, float] | None:
    """Kembalikan (satuan dasar, faktor) untuk sebuah alias satuan, atau None bila tidak dikenal."""
    if unit is None:
        return None
    key = re.sub(r"\s+", " ", str(unit).strip().lower().rstrip("."))
    if not key:
        return None
    if key in UNIT_ALIASES:
        return UNIT_ALIASES[key]
    if key in HOUSEHOLD_UNITS:
        return HOUSEHOLD_UNITS[key]
    return None


def to_base(qty: float, unit: str | None) -> tuple[float, str] | None:
    """Ubah jumlah + satuan apa pun ke (jumlah, satuan dasar g/ml/pcs)."""
    normalized = normalize_unit(unit)
    if normalized is None:
        return None
    base, factor = normalized
    return float(qty) * factor, base


def coerce_unit(unit: str | None, default: str = "g") -> str:
    """Paksa satuan menjadi salah satu dari g/ml/pcs (untuk input yang tidak rapi)."""
    normalized = normalize_unit(unit)
    return normalized[0] if normalized else default


def convert(
    qty: float,
    from_unit: str,
    to_unit: str,
    ingredient: str | None = None,
    imap: IngredientMap | None = None,
) -> float | None:
    """Konversi jumlah antar satuan. None bila konversi tidak mungkin dilakukan."""
    base = to_base(qty, from_unit)
    target = normalize_unit(to_unit)
    if base is None or target is None:
        return None
    amount, src = base
    dst, dst_factor = target
    if src == dst:
        return amount / dst_factor

    imap = imap or get_ingredient_map()
    gram_per_pcs = imap.gram_per_pcs(ingredient) if ingredient else None
    gram_per_ml = (imap.gram_per_ml(ingredient) if ingredient else None) or DEFAULT_GRAM_PER_ML

    grams: float | None
    if src == "g":
        grams = amount
    elif src == "ml":
        grams = amount * gram_per_ml
    else:  # pcs
        grams = amount * gram_per_pcs if gram_per_pcs else None
    if grams is None:
        return None

    if dst == "g":
        result = grams
    elif dst == "ml":
        result = grams / gram_per_ml
    else:  # pcs
        if not gram_per_pcs:
            return None
        result = grams / gram_per_pcs
    return result / dst_factor


def to_grams(qty: float, unit: str, ingredient: str | None = None, imap: IngredientMap | None = None) -> float | None:
    return convert(qty, unit, "g", ingredient, imap)


def compare_stock(
    available_qty: float,
    available_unit: str,
    needed_qty: float,
    needed_unit: str,
    ingredient: str | None = None,
    imap: IngredientMap | None = None,
) -> tuple[bool | None, float | None, float | None]:
    """Bandingkan stok vs kebutuhan.

    Return (cukup, stok_dalam_satuan_kebutuhan, kekurangan_dalam_satuan_kebutuhan).
    cukup=None berarti satuan tidak bisa dibandingkan.
    """
    available_in_need_unit = convert(available_qty, available_unit, needed_unit, ingredient, imap)
    if available_in_need_unit is None:
        return None, None, None
    shortage = max(0.0, float(needed_qty) - available_in_need_unit)
    # toleransi pembulatan 1%
    enough = shortage <= max(0.01 * float(needed_qty), 1e-6)
    return enough, available_in_need_unit, (0.0 if enough else shortage)


def round_qty(qty: float, unit: str) -> float:
    """Pembulatan yang wajar: pcs ke 0,5 terdekat (minimal 0,5), g/ml ke 1 desimal/bilangan bulat."""
    if qty is None:
        return 0.0
    if unit == "pcs":
        return max(0.5, math.ceil(qty * 2) / 2)
    if qty >= 10:
        return float(round(qty))
    return round(qty, 1)


def format_number(value: float | int | None, decimals: int = 0) -> str:
    """Format angka dengan pemisah ribuan koma: 1234567.5 -> '1,234,567.5'."""
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if decimals == 0 or number.is_integer():
        return f"{round(number):,}"
    text = f"{number:,.{decimals}f}"
    integer, _, fraction = text.partition(".")
    fraction = fraction.rstrip("0")
    return f"{integer}.{fraction}" if fraction else integer


def format_qty(qty: float | None, unit: str | None) -> str:
    if qty is None or unit is None:
        return "-"
    decimals = 1 if (unit == "pcs" or qty < 10) else 0
    return f"{format_number(qty, decimals)} {unit}"


def format_buy_qty(qty: float | None, unit: str | None, kemasan: str | None = None) -> str:
    """Jumlah belanja yang enak dibaca: 1000 g -> '1 kg', 1000 ml -> '1 liter', 2 ikat -> '2 ikat (500 g)'."""
    if qty is None or unit is None:
        return "-"
    if unit == "g" and qty >= 1000:
        text = f"{format_number(qty / 1000, 2)} kg"
    elif unit == "ml" and qty >= 1000:
        text = f"{format_number(qty / 1000, 2)} liter"
    else:
        text = format_qty(qty, unit)
    if kemasan:
        return kemasan if unit == "pcs" else f"{kemasan} ({text})"
    return text


def format_rupiah(value: float | int | None) -> str:
    if value is None:
        return "-"
    return f"Rp{format_number(round(float(value)))}"


def parse_money(text: str | float | int | None) -> float | None:
    """Baca input uang bebas: '90,000', '90.000', '90000', 'Rp 90.000', '90rb', '1,5jt' -> angka."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    raw = str(text).strip().lower().replace("rp", "").replace(" ", "")
    if not raw:
        return None
    multiplier = 1.0
    for suffix, factor in (("ribu", 1e3), ("rb", 1e3), ("k", 1e3), ("juta", 1e6), ("jt", 1e6)):
        if raw.endswith(suffix):
            raw, multiplier = raw[: -len(suffix)], factor
            break
    if multiplier > 1 and re.fullmatch(r"\d+[.,]\d{1,2}", raw):
        raw = raw.replace(",", ".")          # 1,5jt / 1.5jt -> 1.5 juta
    else:
        raw = raw.replace(",", "").replace(".", "")  # 90,000 / 90.000 -> 90000
    try:
        return float(raw) * multiplier
    except ValueError:
        return None


_UNICODE_FRACTIONS = {"½": "1/2", "⅓": "1/3", "⅔": "2/3", "¼": "1/4", "¾": "3/4", "⅛": "1/8"}


def _parse_number(text: str) -> float | None:
    text = text.strip()
    for uni, ascii_frac in _UNICODE_FRACTIONS.items():
        text = text.replace(uni, f" {ascii_frac}")
    text = text.replace(",", ".").strip()
    if not text:
        return None
    total = 0.0
    try:
        for part in text.split():
            total += float(Fraction(part))
    except (ValueError, ZeroDivisionError):
        return None
    return total


def parse_measure(measure: str | None) -> tuple[float, str]:
    """Parse takaran bebas (mis. dari TheMealDB: '2 tbsp', '200g', '1 1/2 cups') -> (jumlah, satuan dasar)."""
    if not measure or not str(measure).strip():
        return 1.0, "pcs"
    text = str(measure).strip().lower()
    match = re.match(r"^\s*([\d\s./½⅓⅔¼¾⅛,]+)?\s*([a-zA-Z ]+)?", text)
    qty = None
    unit_text = ""
    if match:
        if match.group(1):
            qty = _parse_number(match.group(1))
        unit_text = (match.group(2) or "").strip()
    qty = qty if qty and qty > 0 else 1.0
    words = unit_text.split()
    for length in (2, 1):
        if len(words) >= length:
            candidate = " ".join(words[:length])
            normalized = normalize_unit(candidate)
            if normalized:
                base, factor = normalized
                return qty * factor, base
    return qty, "pcs"


def household_hint(qty: float, unit: str) -> str | None:
    """Saran ukuran rumah tangga untuk jumlah kecil dalam ml (mis. 15 ml -> '1 sdm')."""
    if unit != "ml" or qty <= 0:
        return None
    if qty < 15 and qty >= 2.5:
        return f"{format_number(qty / 5, 1)} sdt"
    if 15 <= qty < 120:
        return f"{format_number(qty / 15, 1)} sdm"
    if qty >= 120:
        return f"{format_number(qty / 240, 1)} gelas"
    return None
