"""Thread-safe atomic file + byte-bounded LRU RAM cache for HLTV pages and logos.

Implements ``core.scraper.fetcher.PageCacheProtocol`` with zero direct coupling to the
scraper or database modules.

Key v2.0 fixes:
- Atomic writes via ``tempfile.mkstemp`` + ``os.replace`` for BOTH page HTML and logo
  ``.img`` files (eliminating partial-write logo corruption).
- Byte-bounded thread-safe LRU RAM caches: ``_page_mem`` (default 32 MiB) and
  ``_logo_uri_cache`` (default 16 MiB).
- Fixed SWR self-sabotage bug: ``cache_get(url, max_age)`` NEVER deletes an entry from
  RAM just because ``age > max_age``, so an immediate follow-up ``cache_get(url, stale_age)``
  hits RAM with zero disk reads.
- ``prune()`` cleans BOTH disk files AND expired RAM entries.
- ``cache_overview()`` reports page cache, logo cache, outbox directory, and
  ``state.sqlite3`` / ``-wal`` / ``-shm`` sizes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger("cs2_results.storage.cache")

DEFAULT_PAGE_MEM_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB
DEFAULT_LOGO_MEM_MAX_BYTES = 16 * 1024 * 1024  # 16 MiB
DEFAULT_PAGE_MEM_MAX_ENTRIES = 256
DEFAULT_LOGO_MEM_MAX_ENTRIES = 1024

_LOGO_KEY_RE = re.compile(r"/(teamlogo|eventlogo)/([^/.?&]+)")


def logo_key(url: str) -> str | None:
    """Derive a collision-safe cache stem from an HLTV img-cdn URL.

    Preserves ``_i`` suffix for ``invert=true`` dark-variant team logos that share the same
    path hash as their light variant.
    """
    m = _LOGO_KEY_RE.search(url or "")
    if not m:
        return None
    suffix = "_i" if "invert=true" in (url or "") else ""
    return f"{m.group(1)}_{m.group(2)}{suffix}"


def sniff_mime(data: bytes) -> str:
    """Sniff image MIME type from magic bytes (PNG / WEBP / JPEG / GIF / SVG)."""
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    head = data[:256].lstrip().lstrip(b"\xef\xbb\xbf").lstrip().lower()
    if head[:5] == b"<?xml" or head[:4] == b"<svg" or b"<svg" in head:
        return "image/svg+xml"
    return "image/webp"


def _atomic_write_bytes(path: Path, data: bytes, *, fsync: bool = False) -> None:
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _atomic_write_text(path: Path, text: str, *, fsync: bool = False) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), fsync=fsync)


def _page_stem(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]


def _scan_dir_stats(
    directory: Path,
    suffixes: tuple[str, ...] | None = None,
) -> tuple[int, int]:
    count = 0
    total_bytes = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if not entry.is_file():
                    continue
                if suffixes is not None and not entry.name.endswith(suffixes):
                    continue
                count += 1
                try:
                    total_bytes += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return count, total_bytes


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class FileCache:
    """Thread-safe disk + byte-bounded LRU RAM cache for pages and team/event logos."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        db_filename: str = "state.sqlite3",
        page_mem_max_bytes: int = DEFAULT_PAGE_MEM_MAX_BYTES,
        logo_mem_max_bytes: int = DEFAULT_LOGO_MEM_MAX_BYTES,
        page_mem_max_entries: int = DEFAULT_PAGE_MEM_MAX_ENTRIES,
        logo_mem_max_entries: int = DEFAULT_LOGO_MEM_MAX_ENTRIES,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.cache_dir = self.data_dir / "cache"
        self.logo_dir = self.data_dir / "logos"
        self.outbox_dir = self.data_dir / "outbox"
        self.db_path = self.data_dir / db_filename

        self._page_mem_max_bytes = max(1024, int(page_mem_max_bytes))
        self._logo_mem_max_bytes = max(1024, int(logo_mem_max_bytes))
        self._page_mem_max_entries = max(1, int(page_mem_max_entries))
        self._logo_mem_max_entries = max(1, int(logo_mem_max_entries))

        # key -> (ts, html_str, utf8_byte_len)
        self._page_mem: OrderedDict[str, tuple[float, str, int]] = OrderedDict()
        self._page_mem_bytes = 0
        self._page_lock = threading.Lock()

        # logo_key -> (data_uri_str, byte_len)
        self._logo_uri_cache: OrderedDict[str, tuple[str, int]] = OrderedDict()
        self._logo_mem_bytes = 0
        self._logo_touched: set[str] = set()
        self._logo_lock = threading.Lock()

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.logo_dir.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)

    # ———————————————————— Page HTML Cache (SWR-Safe) ————————————————————

    def _page_path(self, key: str) -> Path:
        return self.cache_dir / f"{_page_stem(key)}.html"

    def _legacy_json_path(self, key: str) -> Path:
        return self.cache_dir / f"{_page_stem(key)}.json"

    def _page_mem_put(self, key: str, ts: float, data: str) -> None:
        if not data:
            return
        size = len(data.encode("utf-8"))
        with self._page_lock:
            old = self._page_mem.pop(key, None)
            if old is not None:
                self._page_mem_bytes -= old[2]
            # Never wedge the RAM cache with a single entry exceeding the entire cap.
            if size > self._page_mem_max_bytes:
                return
            while self._page_mem and (
                self._page_mem_bytes + size > self._page_mem_max_bytes
                or len(self._page_mem) >= self._page_mem_max_entries
            ):
                _, (_, _, evicted_size) = self._page_mem.popitem(last=False)
                self._page_mem_bytes -= evicted_size
            self._page_mem[key] = (ts, data, size)
            self._page_mem_bytes += size

    def _page_mem_lookup(self, key: str, max_age: float, now: float) -> tuple[bool, float, str | None]:
        """Look up ``key`` in RAM WITHOUT deleting stale entries (SWR-safe).

        Returns ``(found_in_ram, ts, data_if_fresh_else_None)``.
        """
        with self._page_lock:
            hit = self._page_mem.get(key)
            if hit is None:
                return False, 0.0, None
            ts, data, _ = hit
            if now - ts <= max_age:
                self._page_mem.move_to_end(key)
                return True, ts, data
            # CRITICAL SWR FIX: keep the entry in RAM so an immediately following
            # cache_get(url, stale_age) hits RAM instead of forcing a disk read!
            return True, ts, None

    def cache_get_with_ts(self, url: str, max_age: float) -> tuple[float, str] | None:
        """Return ``(write_ts, html)`` if cached within ``max_age`` seconds; else ``None``."""
        if max_age <= 0:
            return None
        now = time.time()
        in_ram, ram_ts, ram_data = self._page_mem_lookup(url, max_age, now)
        if ram_data is not None:
            return ram_ts, ram_data

        path = self._page_path(url)
        try:
            disk_ts = path.stat().st_mtime
            if now - disk_ts <= max_age and (not in_ram or disk_ts > ram_ts):
                data = path.read_text("utf-8")
                if data:
                    self._page_mem_put(url, disk_ts, data)
                    return disk_ts, data
                return None
            if in_ram:
                return None
        except OSError:
            if in_ram:
                return None

        # Read-only fallback for legacy v1 JSON envelope cache files.
        legacy = self._legacy_json_path(url)
        if legacy.exists():
            try:
                obj = json.loads(legacy.read_text("utf-8"))
                if isinstance(obj, dict):
                    ts = float(obj.get("ts") or 0)
                    data = obj.get("data")
                    if data and isinstance(data, str) and now - ts <= max_age:
                        self._page_mem_put(url, ts, data)
                        return ts, data
            except Exception as exc:  # noqa: BLE001
                logger.warning("[cs2.storage] 读取旧页面缓存 %s 失败: %s", legacy.name, exc)
        return None

    def cache_get(self, url: str, max_age: float) -> str | None:
        hit = self.cache_get_with_ts(url, max_age)
        return hit[1] if hit else None

    def cache_set_mem(self, url: str, html: str, *, ts: float | None = None) -> None:
        if html:
            self._page_mem_put(url, time.time() if ts is None else float(ts), html)

    def cache_write_disk(self, url: str, html: str) -> None:
        if not html:
            return
        path = self._page_path(url)
        try:
            _atomic_write_text(path, html, fsync=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.storage] 写入页面缓存失败 %s: %s", path.name, exc)

    def cache_set(self, url: str, html: str) -> None:
        """Write page HTML into RAM LRU and atomically onto disk."""
        if not html:
            return
        now = time.time()
        self._page_mem_put(url, now, html)
        self.cache_write_disk(url, html)

    def _iter_page_files(self) -> Iterator[Path]:
        try:
            with os.scandir(self.cache_dir) as it:
                for entry in it:
                    if entry.is_file() and entry.name.endswith((".html", ".json", ".tmp")):
                        yield Path(entry.path)
        except OSError:
            return

    def prune_page_cache(self, max_age: float = 86400.0, *, now: float | None = None) -> int:
        """Remove expired page files from disk AND expired entries from RAM."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - float(max_age)
        disk_removed = 0
        for p in self._iter_page_files():
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    disk_removed += 1
            except OSError:
                pass
        with self._page_lock:
            expired_keys = [k for k, (entry_ts, _, _) in self._page_mem.items() if entry_ts < cutoff]
            for k in expired_keys:
                evicted = self._page_mem.pop(k, None)
                if evicted is not None:
                    self._page_mem_bytes -= evicted[2]
        return disk_removed

    # ———————————————————— Logo Cache (Atomic + Byte-Bounded LRU) ————————————————————

    def _logo_path(self, url: str) -> Path | None:
        k = logo_key(url)
        return (self.logo_dir / f"{k}.img") if k else None

    def has_logo(self, url: str) -> bool:
        p = self._logo_path(url)
        return bool(p and p.is_file())

    def save_logo(self, url: str, data: bytes) -> None:
        """Atomically persist logo bytes and invalidate any stale cached data URI."""
        p = self._logo_path(url)
        if not (p and data):
            return
        try:
            _atomic_write_bytes(p, data, fsync=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cs2.storage] 保存 logo 失败 %s: %s", url, exc)
            return
        k = logo_key(url)
        if k:
            with self._logo_lock:
                old = self._logo_uri_cache.pop(k, None)
                if old is not None:
                    self._logo_mem_bytes -= old[1]
                self._logo_touched.discard(k)

    def _touch_logo_locked(self, key: str) -> None:
        if key in self._logo_touched:
            return
        self._logo_touched.add(key)
        p = self.logo_dir / f"{key}.img"
        try:
            os.utime(p)
        except OSError:
            pass

    def _logo_mem_put_locked(self, key: str, uri: str) -> None:
        size = len(uri.encode("ascii", errors="ignore"))
        old = self._logo_uri_cache.pop(key, None)
        if old is not None:
            self._logo_mem_bytes -= old[1]
        if size > self._logo_mem_max_bytes:
            return
        while self._logo_uri_cache and (
            self._logo_mem_bytes + size > self._logo_mem_max_bytes
            or len(self._logo_uri_cache) >= self._logo_mem_max_entries
        ):
            _, (_, evicted_size) = self._logo_uri_cache.popitem(last=False)
            self._logo_mem_bytes -= evicted_size
        self._logo_uri_cache[key] = (uri, size)
        self._logo_mem_bytes += size

    def logo_data_uri(self, url: str | None) -> str | None:
        """Return a base64 ``data:image/...`` URI for a cached logo, or ``None`` if absent."""
        if not url:
            return None
        k = logo_key(url)
        if not k:
            return None
        with self._logo_lock:
            cached = self._logo_uri_cache.get(k)
            if cached is not None:
                self._logo_uri_cache.move_to_end(k)
                self._touch_logo_locked(k)
                return cached[0]

        p = self._logo_path(url)
        if not (p and p.is_file()):
            return None
        try:
            data = p.read_bytes()
        except OSError:
            return None
        if not data:
            return None

        mime = sniff_mime(data)
        uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        with self._logo_lock:
            self._logo_mem_put_locked(k, uri)
            self._touch_logo_locked(k)
        return uri

    def end_render_touches(self) -> None:
        with self._logo_lock:
            self._logo_touched.clear()

    def prune_logos(self, keep_days: int = 45, *, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(0, int(keep_days)) * 86400.0
        removed = 0
        try:
            with os.scandir(self.logo_dir) as it:
                entries = list(it)
        except OSError:
            return 0
        for entry in entries:
            if not entry.is_file():
                continue
            if not entry.name.endswith((".img", ".tmp")):
                continue
            p = Path(entry.path)
            try:
                if entry.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
                    if entry.name.endswith(".img"):
                        stem = p.stem
                        with self._logo_lock:
                            old = self._logo_uri_cache.pop(stem, None)
                            if old is not None:
                                self._logo_mem_bytes -= old[1]
                            self._logo_touched.discard(stem)
                        removed += 1
            except OSError:
                pass
        return removed

    # ———————————————————— Combined Maintenance & Diagnostics ————————————————————

    def prune(
        self,
        *,
        page_max_age: float = 86400.0,
        logo_keep_days: int = 45,
        now: float | None = None,
    ) -> dict[str, int]:
        """Prune expired disk AND RAM entries across page and logo caches."""
        ts = time.time() if now is None else float(now)
        with self._page_lock:
            mem_before = len(self._page_mem)
        pages_disk = self.prune_page_cache(page_max_age, now=ts)
        with self._page_lock:
            pages_mem = max(0, mem_before - len(self._page_mem))
        logos_disk = self.prune_logos(logo_keep_days, now=ts)
        return {
            "pages_disk": pages_disk,
            "pages_mem": pages_mem,
            "logos_disk": logos_disk,
        }

    def cache_overview(self) -> dict[str, Any]:
        """Report disk & RAM sizes for pages, logos, outbox, and ``state.sqlite3`` + ``-wal``."""
        logos, logos_bytes = _scan_dir_stats(self.logo_dir, (".img",))
        pages, pages_bytes = _scan_dir_stats(self.cache_dir, (".html", ".json"))
        outbox_files, outbox_bytes = _scan_dir_stats(self.outbox_dir, (".bin",))

        db_bytes = _file_size(self.db_path)
        wal_bytes = _file_size(Path(f"{self.db_path}-wal"))
        shm_bytes = _file_size(Path(f"{self.db_path}-shm"))
        total_bytes = logos_bytes + pages_bytes + outbox_bytes + db_bytes + wal_bytes + shm_bytes

        with self._page_lock:
            page_mem_entries = len(self._page_mem)
            page_mem_bytes = self._page_mem_bytes
        with self._logo_lock:
            logo_mem_entries = len(self._logo_uri_cache)
            logo_mem_bytes = self._logo_mem_bytes

        return {
            "logos": logos,
            "logos_bytes": logos_bytes,
            "pages": pages,
            "pages_bytes": pages_bytes,
            "page_mem_entries": page_mem_entries,
            "page_mem_bytes": page_mem_bytes,
            "logo_mem_entries": logo_mem_entries,
            "logo_mem_bytes": logo_mem_bytes,
            "outbox_files": outbox_files,
            "outbox_bytes": outbox_bytes,
            "db_bytes": db_bytes,
            "wal_bytes": wal_bytes,
            "shm_bytes": shm_bytes,
            "total_bytes": total_bytes,
            "kb": (logos_bytes + pages_bytes) // 1024,
            "total_kb": total_bytes // 1024,
        }


__all__ = [
    "DEFAULT_LOGO_MEM_MAX_BYTES",
    "DEFAULT_PAGE_MEM_MAX_BYTES",
    "FileCache",
    "logo_key",
    "sniff_mime",
]
