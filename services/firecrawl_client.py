"""Klien REST Firecrawl (search & scrape) — juga dipakai sebagai "web search" fallback semua tool.

- Tanpa FIRECRAWL_API_KEY  : mode KEYLESS (POST /v2/search & /v2/scrape tanpa header Authorization),
                              gratis dan dibatasi per IP per hari.
- Dengan FIRECRAWL_API_KEY : kuota akun. Bila key ditolak (401/403), otomatis pindah ke keyless.
- Kena batas (429)         : Firecrawl "didinginkan" 30 menit; tool pindah ke fallback berikutnya (LLM).
"""
from __future__ import annotations

import logging
import re

from utils.config import get_settings
from utils.retry import Cooldown, http_request, status_of

logger = logging.getLogger(__name__)

PRICE_PATTERN = re.compile(r"rp\.?\s?\d{1,3}(?:[.,]\d{3})+|rp\.?\s?\d{3,7}", re.IGNORECASE)


class FirecrawlError(RuntimeError):
    pass


class FirecrawlClient:
    cooldown = Cooldown()
    _key_rejected = False  # True setelah API key ditolak -> pakai keyless

    def __init__(self, api_key: str | None = None, base_url: str | None = None, timeout: int | None = None):
        settings = get_settings()
        self.api_key = api_key if api_key is not None else settings.firecrawl_api_key
        self.base_url = (base_url or settings.firecrawl_base_url).rstrip("/")
        self.timeout = max(30, timeout or settings.http_timeout)

    # ------------------------------------------------------------ status
    @property
    def ready(self) -> bool:
        """Selalu bisa dipakai (keyless) kecuali sedang didinginkan karena kuota habis."""
        return not self.cooldown.active()

    @property
    def mode(self) -> str:
        if self.api_key and not FirecrawlClient._key_rejected:
            return "API key"
        return "keyless (tanpa API key)"

    def _headers(self, use_key: bool) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if use_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        # keyless: header Authorization harus DIHILANGKAN (token kosong -> 401)
        return headers

    def _post(self, path: str, body: dict, timeout: int, max_attempts: int = 2) -> dict:
        if self.cooldown.active():
            raise FirecrawlError("Kuota Firecrawl sedang habis (didinginkan sementara)")
        use_key = bool(self.api_key) and not FirecrawlClient._key_rejected
        for attempt in range(2):
            try:
                response = http_request(
                    "POST", f"{self.base_url}{path}", json=body, headers=self._headers(use_key),
                    timeout=timeout, max_attempts=max_attempts, retry_on_429=False,
                )
                payload = response.json() or {}
                if payload.get("success") is False:
                    raise FirecrawlError(str(payload.get("error") or "Firecrawl gagal"))
                return payload
            except FirecrawlError:
                raise
            except Exception as exc:
                status = status_of(exc)
                if status in (401, 403) and use_key and attempt == 0:
                    logger.warning("FIRECRAWL_API_KEY ditolak (%s) — pindah ke mode keyless", status)
                    FirecrawlClient._key_rejected = True
                    use_key = False
                    continue
                if status in (402, 429):
                    self.cooldown.trigger(1800)
                raise FirecrawlError(f"Firecrawl gagal: {str(exc)[:200]}") from exc
        raise FirecrawlError("Firecrawl gagal")

    # ------------------------------------------------------------ endpoint
    def search(self, query: str, limit: int = 5) -> list[dict]:
        """Cari di web. Return list {url, title, description}. Tanpa scrape agar hemat kredit."""
        payload = self._post("/v2/search", {"query": query, "limit": limit}, timeout=self.timeout)
        data = payload.get("data")
        if isinstance(data, dict):
            items = data.get("web") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        return [
            {
                "url": item.get("url", ""),
                "title": item.get("title", "") or (item.get("metadata") or {}).get("title", ""),
                "description": item.get("description", "") or item.get("snippet", ""),
                "markdown": item.get("markdown", ""),
            }
            for item in items
            if isinstance(item, dict)
        ]

    def scrape(self, url: str) -> str:
        """Ambil konten markdown satu halaman."""
        payload = self._post(
            "/v2/scrape", {"url": url, "formats": ["markdown"], "onlyMainContent": True, "timeout": 30000},
            timeout=self.timeout + 30, max_attempts=1,
        )
        data = payload.get("data") or {}
        return data.get("markdown", "") if isinstance(data, dict) else ""

    def credit_usage(self) -> dict:
        response = http_request(
            "GET", f"{self.base_url}/v2/team/credit-usage", headers=self._headers(True), timeout=self.timeout,
            max_attempts=2,
        )
        return (response.json() or {}).get("data") or {}

    # ------------------------------------------------------------ helper web search
    def web_context(self, query: str, limit: int = 5, max_chars: int = 2500, scrape_if_empty: bool = False) -> tuple[str, list[str]]:
        """Hasil web search ringkas (judul + cuplikan) untuk dibaca LLM. Return (teks, daftar_url)."""
        results = self.search(query, limit=limit)
        lines, urls = [], []
        for item in results:
            snippet = re.sub(r"\s+", " ", f"{item.get('title', '')} — {item.get('description', '')}").strip(" —")
            if snippet:
                lines.append(f"[{item.get('url')}] {snippet}")
                urls.append(item.get("url", ""))
        text = "\n".join(lines)
        if scrape_if_empty and len(text) < 200 and results:
            try:
                markdown = re.sub(r"\s+", " ", self.scrape(results[0]["url"]))
                text = f"{text}\n[{results[0]['url']}] {markdown}"
                urls = urls or [results[0]["url"]]
            except FirecrawlError as exc:
                logger.info("Scrape untuk konteks web gagal: %s", exc)
        return text[:max_chars], urls

    @staticmethod
    def price_snippets(text: str, window: int = 140, max_snippets: int = 8) -> list[str]:
        """Potong teks di sekitar kemunculan 'Rp' agar konteks untuk LLM tetap kecil."""
        snippets: list[str] = []
        if not text:
            return snippets
        for match in PRICE_PATTERN.finditer(text):
            start = max(0, match.start() - window)
            end = min(len(text), match.end() + window // 2)
            snippet = re.sub(r"\s+", " ", text[start:end]).strip()
            if snippet and snippet not in snippets:
                snippets.append(snippet)
            if len(snippets) >= max_snippets:
                break
        return snippets

    def ping(self) -> tuple[bool, str]:
        if self.api_key and not FirecrawlClient._key_rejected:
            try:
                usage = self.credit_usage()
                remaining = usage.get("remainingCredits", usage.get("remaining_credits"))
                return True, f"OK (API key) — sisa kredit: {remaining}"
            except Exception as exc:  # noqa: BLE001
                if status_of(exc) in (401, 403):
                    FirecrawlClient._key_rejected = True
                else:
                    return False, f"Gagal: {str(exc)[:150]}"
        try:
            results = self.search("harga beras hari ini", limit=1)
            note = " (API key ditolak, memakai keyless)" if self.api_key else ""
            return True, f"OK — mode keyless{note}, {len(results)} hasil uji"
        except FirecrawlError as exc:
            return False, f"Keyless gagal/kuota habis: {str(exc)[:150]}"
