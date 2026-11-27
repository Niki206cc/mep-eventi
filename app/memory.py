"""Restituisce al sistema la memoria liberata dopo il lavoro pesante (immagini, PDF).

Su un Raspberry con poca RAM Python tende a tenersi la memoria già usata anche
quando non serve più: questo la riconsegna al sistema operativo invece di
lasciarla finire nello swap.
"""
from __future__ import annotations

import ctypes
import gc
import logging

log = logging.getLogger(__name__)

try:
    _libc = ctypes.CDLL("libc.so.6")
except OSError:  # non Linux/glibc
    _libc = None


def _rss_mb() -> int | None:
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def release(reason: str = "") -> None:
    before = _rss_mb()
    gc.collect()
    try:
        import fitz  # PyMuPDF tiene una cache interna di risorse dei PDF (fino a 256 MB)
        fitz.TOOLS.store_shrink(100)
    except Exception:  # noqa: BLE001
        pass
    if _libc is not None:
        try:
            _libc.malloc_trim(0)
        except Exception:  # noqa: BLE001
            pass
    after = _rss_mb()
    if before is not None and after is not None and reason:
        log.info("memoria liberata (%s): %d MB -> %d MB", reason, before, after)
