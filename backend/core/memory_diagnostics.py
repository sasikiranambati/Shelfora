"""
Lightweight process memory diagnostics, cleanup helpers, and shared concurrency
guarding for memory-constrained container deployments (e.g. 512 MB Render).

Design goals:
- Stdlib-only RSS inspection (no psutil dependency) safe across Linux and Windows.
- Concise structured logging around heavy imaging / PDF / OCR stages without ever
  logging invoice text, customer PII, or sensitive payloads.
- A reentrant-per-thread process-wide concurrency semaphore so concurrent OCR,
  document-preparation, PDF generation, and disk cache rehydration jobs serialize
  cleanly while lightweight CRUD/auth/product/notification routes stay responsive.
"""

from __future__ import annotations

import gc
import logging
import os
import sys
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from fastapi import HTTPException, status

logger = logging.getLogger(__name__)

_slot_local = threading.local()
_semaphore_guard = threading.Lock()


def _resolve_heavy_job_limit() -> int:
    raw = os.environ.get("DOC_PREP_MAX_CONCURRENT_JOBS")
    if raw is not None:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    is_prod = os.environ.get("ENVIRONMENT", "").strip().lower() == "production"
    return 1 if is_prod else 2


_heavy_job_limit = _resolve_heavy_job_limit()
_heavy_job_semaphore = threading.BoundedSemaphore(_heavy_job_limit)


def configure_heavy_job_limit(limit: Optional[int] = None) -> int:
    """Reconfigure the shared heavy imaging/OCR semaphore limit (primarily for tests)."""
    global _heavy_job_limit, _heavy_job_semaphore
    new_limit = max(1, int(limit)) if limit is not None else _resolve_heavy_job_limit()
    with _semaphore_guard:
        _heavy_job_limit = new_limit
        _heavy_job_semaphore = threading.BoundedSemaphore(new_limit)
    return new_limit


def get_heavy_job_limit() -> int:
    return _heavy_job_limit


@contextmanager
def heavy_ocr_slot(
    wait_seconds: float = 90.0,
    busy_detail: str = "The scanner is currently busy with another document. Please try again in a moment.",
) -> Iterator[None]:
    """Serialize heavy imaging/PDF/OCR jobs across routes, reentrant within the same thread."""
    depth = getattr(_slot_local, "depth", 0)
    if depth > 0:
        _slot_local.depth = depth + 1
        try:
            yield
        finally:
            _slot_local.depth -= 1
        return

    sem = _heavy_job_semaphore
    acquired = sem.acquire(timeout=max(0.0, float(wait_seconds)))
    if not acquired:
        log_memory_stage(logger, "heavy_ocr_slot_busy", level=logging.WARNING, wait_seconds=round(float(wait_seconds), 1))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=busy_detail,
        )

    _slot_local.depth = 1
    try:
        yield
    finally:
        _slot_local.depth = 0
        try:
            sem.release()
        except ValueError:
            # Guard against semaphore swap via configure_heavy_job_limit() during tests.
            pass


def get_process_rss_mb() -> Optional[float]:
    """Return current process resident set size (RSS) in MiB, or None if unavailable."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/self/status", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return float(parts[1]) / 1024.0
        elif sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            handle = kernel32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return float(counters.WorkingSetSize) / (1024.0 * 1024.0)
    except Exception:
        return None
    return None


def log_memory_stage(
    log: logging.Logger,
    stage: str,
    *,
    level: int = logging.INFO,
    **fields: Any,
) -> Optional[float]:
    """Log current RSS and safe numeric/technical telemetry for a processing stage."""
    rss_mb = get_process_rss_mb()
    rss_text = f"{rss_mb:.1f}MB" if rss_mb is not None else "n/a"
    safe_fields = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
    if safe_fields:
        log.log(level, "Memory stage [%s]: rss=%s %s", stage, rss_text, safe_fields)
    else:
        log.log(level, "Memory stage [%s]: rss=%s", stage, rss_text)
    return rss_mb


def release_memory(*, collect: bool = False) -> None:
    """Trigger garbage collection after dropping large imaging/PDF references."""
    if collect:
        gc.collect()
