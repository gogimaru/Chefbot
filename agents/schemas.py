"""Model Pydantic untuk output terstruktur LLM dan data antar-node."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from utils.units import coerce_unit, to_base

Satuan = Literal["g", "ml", "pcs"]
Kategori = Literal["protein", "sayur_buah", "karbohidrat", "bumbu_rempah", "pelengkap_saus"]
Kesulitan = Literal["mudah", "sedang", "sulit"]


def _clean_unit(value: object) -> str:
    return coerce_unit(str(value) if value is not None else None, default="g")


def _clean_kategori(value: object) -> str:
    text = str(value or "").strip().lower().replace(" ", "_").replace("&", "")
    aliases = {
        "sayur": "sayur_buah", "buah": "sayur_buah", "sayuran": "sayur_buah", "sayur_dan_buah": "sayur_buah",
        "bumbu": "bumbu_rempah", "rempah": "bumbu_rempah", "bumbu_dan_rempah": "bumbu_rempah",
        "saus": "pelengkap_saus", "pelengkap": "pelengkap_saus", "pelengkap_dan_saus": "pelengkap_saus",
        "karbo": "karbohidrat",
    }
    text = aliases.get(text, text)
    return text if text in {"protein", "sayur_buah", "karbohidrat", "bumbu_rempah", "pelengkap_saus"} else "pelengkap_saus"


def _normalize_qty_unit(data: object) -> object:
    """Bila LLM memakai satuan non-standar (sdm, kg, butir), ubah jumlah+satuan ke g/ml/pcs."""
    if not isinstance(data, dict):
        return data
    data = dict(data)
    try:
        qty = float(data.get("jumlah"))
    except (TypeError, ValueError):
        qty = 0.0
    if qty <= 0:  # mis. "garam secukupnya" -> takaran minimal
        qty = 1.0
        data["jumlah"] = qty
        data.setdefault("ukuran_rumah_tangga", "secukupnya")
    unit = data.get("satuan")
    if unit in ("g", "ml", "pcs"):
        return data
    try:
        converted = to_base(qty, str(unit))
    except (TypeError, ValueError):
        return data
    if converted:
        new_qty, new_unit = converted
        if not data.get("ukuran_rumah_tangga"):
            data["ukuran_rumah_tangga"] = f"{qty:g} {unit}"
        data["jumlah"] = round(new_qty, 2)
        data["satuan"] = new_unit
    return data


# ---------------------------------------------------------------- Resep
class RecipeIngredient(BaseModel):
    nama: str = Field(description="Nama bahan dalam Bahasa Indonesia baku, mis. 'bawang putih'")
    nama_en: str = Field(default="", description="Nama bahan dalam Bahasa Inggris untuk lookup API, mis. 'garlic'")
    jumlah: float = Field(gt=0, description="Jumlah dalam satuan g/ml/pcs")
    satuan: Satuan = Field(description="Hanya 'g', 'ml', atau 'pcs'")
    ukuran_rumah_tangga: Optional[str] = Field(default=None, description="Opsional, mis. '1 sdm' atau '3 siung'")
    kategori: Kategori = Field(description="protein/sayur_buah/karbohidrat/bumbu_rempah/pelengkap_saus")
    catatan: Optional[str] = Field(default=None, description="Cara potong/olah singkat, mis. 'cincang halus'")

    _qty = model_validator(mode="before")(lambda cls, data: _normalize_qty_unit(data))
    _unit = field_validator("satuan", mode="before")(lambda cls, v: _clean_unit(v))
    _kat = field_validator("kategori", mode="before")(lambda cls, v: _clean_kategori(v))


class Recipe(BaseModel):
    nama_resep: str
    deskripsi: str = Field(description="1-2 kalimat deskripsi hidangan")
    cuisine: str
    porsi: int = Field(ge=1, le=20)
    waktu_persiapan_menit: int = Field(ge=0)
    waktu_masak_menit: int = Field(ge=0)
    total_waktu_menit: int = Field(ge=0)
    tingkat_kesulitan: Kesulitan
    alat_masak: list[str] = Field(default_factory=list, description="Alat masak utama yang dipakai")
    bahan: list[RecipeIngredient] = Field(min_length=1)
    langkah: list[str] = Field(min_length=1, description="Langkah memasak berurutan, tanpa nomor di depan")
    tips: list[str] = Field(default_factory=list)
    label_diet: list[str] = Field(default_factory=list)

    @field_validator("tingkat_kesulitan", mode="before")
    @classmethod
    def _kesulitan(cls, value: object) -> str:
        text = str(value or "").strip().lower()
        return text if text in {"mudah", "sedang", "sulit"} else "sedang"


# ---------------------------------------------------------------- Nutrisi
class NutrientValues(BaseModel):
    kalori_kkal: float = 0.0
    protein_g: float = 0.0
    lemak_g: float = 0.0
    karbohidrat_g: float = 0.0
    serat_g: float = 0.0

    def add(self, other: "NutrientValues") -> "NutrientValues":
        return NutrientValues(**{k: getattr(self, k) + getattr(other, k) for k in type(self).model_fields})

    def scale(self, factor: float) -> "NutrientValues":
        return NutrientValues(**{k: round(getattr(self, k) * factor, 1) for k in type(self).model_fields})


class IngredientNutrientEstimate(BaseModel):
    nama: str
    kalori_kkal: float = Field(ge=0)
    protein_g: float = Field(ge=0)
    lemak_g: float = Field(ge=0)
    karbohidrat_g: float = Field(ge=0)
    serat_g: float = Field(ge=0)


class NutritionLLMOutput(BaseModel):
    estimasi_bahan: list[IngredientNutrientEstimate] = Field(
        default_factory=list,
        description="Estimasi nutrisi TOTAL untuk jumlah bahan yang disebutkan (bukan per 100 g)",
    )
    khasiat: list[str] = Field(default_factory=list, description="3-5 poin khasiat nutrisi hidangan")
    catatan: str = ""


class IngredientNutrition(BaseModel):
    nama: str
    jumlah_g: Optional[float] = None
    nilai: NutrientValues
    sumber: Literal["usda", "wger", "web_llm", "estimasi_llm", "data_lokal"]


class NutritionInfo(BaseModel):
    per_porsi: NutrientValues
    total: NutrientValues
    rincian: list[IngredientNutrition] = Field(default_factory=list)
    khasiat: list[str] = Field(default_factory=list)
    catatan: str = ""
    target_kalori: Optional[float] = None
    rentang_target: Optional[list[float]] = None
    dalam_target: Optional[bool] = None
    sumber_data: str = ""


# ---------------------------------------------------------------- Biaya
class PriceEstimate(BaseModel):
    nama: str
    harga_rp: float = Field(ge=0, description="Harga dalam Rupiah untuk jumlah_per_satuan_harga")
    jumlah_per_satuan_harga: float = Field(gt=0)
    satuan: Satuan
    alasan: str = ""

    _unit = field_validator("satuan", mode="before")(lambda cls, v: _clean_unit(v))


class PriceEstimateList(BaseModel):
    items: list[PriceEstimate] = Field(default_factory=list)


class ExtractedPrice(BaseModel):
    ditemukan: bool = Field(description="True bila harga yang masuk akal ditemukan di teks")
    harga_rp: Optional[float] = Field(default=None, description="Harga Rupiah untuk jumlah_per_satuan_harga")
    jumlah_per_satuan_harga: Optional[float] = Field(default=None, description="Mis. 1000 untuk per kg")
    satuan: Optional[Satuan] = None
    url: Optional[str] = None
    keterangan: str = ""

    @field_validator("satuan", mode="before")
    @classmethod
    def _unit(cls, value: object) -> Optional[str]:
        return None if value in (None, "") else _clean_unit(value)


class CostItem(BaseModel):
    nama: str
    kategori: Kategori
    jumlah: float
    satuan: Satuan
    harga_referensi: str = ""
    biaya_rp: float = 0.0
    perlu_beli_jumlah: float = 0.0
    biaya_belanja_rp: float = 0.0
    beli_jumlah: Optional[float] = None      # dibulatkan ke kemasan beli
    beli_satuan: Optional[Satuan] = None
    kemasan: str = ""                        # mis. "2 ikat"
    kebutuhan: Optional[float] = None        # kebutuhan dalam beli_satuan
    dari_pantry: bool = False
    sumber: Literal["csv", "firecrawl", "price_cache", "estimasi", "gratis", "harga_saya"]
    url_sumber: Optional[str] = None


class CostBreakdown(BaseModel):
    items: list[CostItem] = Field(default_factory=list)
    total_rp: float = 0.0
    total_belanja_rp: float = 0.0
    nilai_pantry_rp: float = 0.0
    per_porsi_rp: float = 0.0
    budget_rp: Optional[float] = None
    dalam_budget: Optional[bool] = None
    selisih_rp: Optional[float] = None
    mode: Literal["belanja", "pantry"] = "belanja"
    catatan: str = ""


# ---------------------------------------------------------------- Food safety
class FoodSafetyLLMOutput(BaseModel):
    kombinasi_berisiko: list[str] = Field(default_factory=list)
    cara_simpan: list[str] = Field(default_factory=list)
    tips_higiene: list[str] = Field(default_factory=list)
    catatan_umum: str = ""


class AllergenHit(BaseModel):
    bahan: str
    alergen: str
    keterangan: str = ""


class RecallInfo(BaseModel):
    bahan: str
    produk: str
    alasan: str
    tanggal: str = ""
    status: str = ""
    sumber: str = "openFDA (AS)"
    url: Optional[str] = None


class WebRecallItem(BaseModel):
    bahan: str = Field(description="Nama bahan resep yang terkait")
    produk: str = Field(description="Produk/merek yang ditarik atau diperingatkan")
    alasan: str = Field(description="Alasan penarikan/peringatan, singkat")
    tanggal: str = Field(default="", description="Tanggal (YYYY-MM-DD) bila disebut")
    url: Optional[str] = None


class WebRecallExtraction(BaseModel):
    recall: list[WebRecallItem] = Field(
        default_factory=list,
        description="HANYA penarikan/peringatan keamanan pangan nyata dari teks; kosongkan bila tidak ada",
    )


class FoodSafetyReport(BaseModel):
    aman_untuk_profil: bool = True
    alergen_terdeteksi: list[AllergenHit] = Field(default_factory=list)
    pantangan_terdeteksi: list[str] = Field(default_factory=list)
    kombinasi_berisiko: list[str] = Field(default_factory=list)
    cara_simpan: list[str] = Field(default_factory=list)
    tips_higiene: list[str] = Field(default_factory=list)
    peringatan_kedaluwarsa: list[str] = Field(default_factory=list)
    recall: list[RecallInfo] = Field(default_factory=list)
    catatan: str = ""
    sumber: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- Shopping list
class ShoppingItem(BaseModel):
    nama: str
    kategori: Kategori
    jumlah: Optional[float] = None
    satuan: Optional[Satuan] = None
    estimasi_harga_rp: float = 0.0
    alasan: str = ""
    wajib: bool = True
    kemasan: str = ""
    kebutuhan: Optional[float] = None


# ---------------------------------------------------------------- Pantry & substitusi
class CategoryGuess(BaseModel):
    kategori: Kategori
    nama_baku: str = Field(description="Nama bahan baku dalam Bahasa Indonesia, huruf kecil")
    nama_en: str = ""
    alasan: str = ""

    _kat = field_validator("kategori", mode="before")(lambda cls, v: _clean_kategori(v))


class SubstituteCandidate(BaseModel):
    nama: str
    nama_en: str = ""
    jumlah: float = Field(gt=0)
    satuan: Satuan
    ukuran_rumah_tangga: Optional[str] = None
    kategori: Kategori
    alasan: str = ""
    penyesuaian_langkah: Optional[str] = Field(
        default=None, description="Penyesuaian kecil cara masak bila perlu, mis. 'masak 3 menit lebih lama'"
    )

    _qty = model_validator(mode="before")(lambda cls, data: _normalize_qty_unit(data))
    _unit = field_validator("satuan", mode="before")(lambda cls, v: _clean_unit(v))
    _kat = field_validator("kategori", mode="before")(lambda cls, v: _clean_kategori(v))


class SubstituteCandidates(BaseModel):
    kandidat: list[SubstituteCandidate] = Field(default_factory=list)


class ProductInfoLLM(BaseModel):
    ditemukan: bool = Field(description="True bila teks memuat info produk yang relevan")
    nama_produk: str = ""
    merek: str = ""
    kategori_produk: str = ""
    alergen: list[str] = Field(default_factory=list)
    kalori_100g: Optional[float] = None
    protein_100g: Optional[float] = None
    lemak_100g: Optional[float] = None
    karbohidrat_100g: Optional[float] = None
    url: Optional[str] = None
