"""Retry dengan exponential backoff + jitter untuk Groq dan API eksternal."""
from __future__ import annotations

import functools
import logging
import random
import time
from typing import Any, Callable, TypeVar

import requests

logger = logging.getLogger(__name__)

T = TypeVar("T")

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 522, 524}


class NonRetryableError(Exception):
    """Kesalahan yang tidak perlu dicoba ulang (mis. 400/401/404)."""

    def __init__(self, message: str, status_code: int | None = None, response: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.response = response


def _status_from_exception(exc: BaseException) -> int | None:
    """Ambil kode status HTTP dari berbagai jenis exception (requests, groq, httpx)."""
    for attr in ("status_code", "http_status", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    if response is not None:
        value = getattr(response, "status_code", None)
        if isinstance(value, int):
            return value
    return None


def _retry_after_seconds(exc: BaseException) -> float | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if not headers:
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def is_retryable(exc: BaseException) -> bool:
    """Tentukan apakah exception layak dicoba ulang."""
    if isinstance(exc, NonRetryableError):
        return False
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    status = _status_from_exception(exc)
    if status is not None:
        return status in RETRYABLE_STATUS
    name = type(exc).__name__.lower()
    retry_words = ("ratelimit", "timeout", "connection", "internalserver", "serviceunavailable", "overloaded")
    if any(word in name for word in retry_words):
        return True
    message = str(exc).lower()
    return any(word in message for word in ("rate limit", "rate_limit", "429", "timed out", "temporarily", "503", "502"))


def retry_call(
    func: Callable[..., T],
    *args: Any,
    max_attempts: int = 4,
    base_delay: float = 1.5,
    max_delay: float = 30.0,
    **kwargs: Any,
) -> T:
    """Panggil func dengan exponential backoff bila errornya bisa dicoba ulang."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - diteruskan bila tidak retryable
            if attempt >= max_attempts or not is_retryable(exc):
                raise
            wait = _retry_after_seconds(exc)
            if wait is None:
                wait = min(max_delay, base_delay * (2 ** (attempt - 1)))
                wait = wait * (0.75 + random.random() * 0.5)
            wait = min(wait, max_delay)
            logger.warning(
                "Percobaan %s/%s gagal (%s: %s). Coba lagi dalam %.1f detik.",
                attempt, max_attempts, type(exc).__name__, str(exc)[:200], wait,
            )
            time.sleep(wait)


def with_retry(max_attempts: int = 4, base_delay: float = 1.5, max_delay: float = 30.0):
    """Dekorator versi retry_call."""

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            return retry_call(
                func, *args, max_attempts=max_attempts, base_delay=base_delay, max_delay=max_delay, **kwargs
            )

        return wrapper

    return decorator


class Cooldown:
    """Penanda sederhana: lewati sebuah API sementara setelah kena batas kuota (429/403)."""

    def __init__(self) -> None:
        self.until = 0.0

    def active(self) -> bool:
        return time.time() < self.until

    def trigger(self, seconds: float) -> None:
        self.until = time.time() + seconds


def status_of(exc: BaseException) -> int | None:
    return _status_from_exception(exc)


def http_request(
    method: str,
    url: str,
    *,
    timeout: int = 20,
    max_attempts: int = 4,
    raise_for_status: bool = True,
    retry_on_429: bool = True,
    session: requests.Session | None = None,
    **kwargs: Any,
) -> requests.Response:
    """requests.request dengan retry + backoff. Status 4xx (selain 408/425/429) tidak diulang.

    retry_on_429=False untuk API dengan kuota harian (mis. DEMO_KEY/keyless): menunggu tidak ada gunanya.
    """
    http = session or requests

    def _do() -> requests.Response:
        response = http.request(method, url, timeout=timeout, **kwargs)
        if response.status_code == 429 and not retry_on_429:
            raise NonRetryableError(f"HTTP 429 (kuota habis) untuk {url}", status_code=429, response=response)
        if response.status_code in RETRYABLE_STATUS:
            response.raise_for_status()
        if raise_for_status and response.status_code >= 400:
            raise NonRetryableError(
                f"HTTP {response.status_code} untuk {url}: {response.text[:300]}",
                status_code=response.status_code,
                response=response,
            )
        return response

    return retry_call(_do, max_attempts=max_attempts)
