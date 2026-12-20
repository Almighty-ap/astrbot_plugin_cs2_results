"""v2.0 Storage Layer facade (``StorageBundle``) and repository exports.

Zero module-level global connections and zero import-time disk side effects.
``PluginRuntime`` explicitly creates one :class:`StorageBundle` per ``data_dir``,
calls ``await storage.initialize()`` during startup, and ``await storage.close()``
during shutdown.
"""

from __future__ import annotations

from pathlib import Path

from .cache import (
    DEFAULT_LOGO_MEM_MAX_BYTES,
    DEFAULT_PAGE_MEM_MAX_BYTES,
    FileCache,
    logo_key,
    sniff_mime,
)
from .catalog import CatalogRepo
from .db import SCHEMA_VERSION, Database, group_id_from_umo
from .outbox import (
    VALID_OUTBOX_KINDS,
    VALID_PAYLOAD_KINDS,
    OutboxRepo,
    OutboxStatus,
    OutboxTarget,
    group_target_umo,
    make_batch_key,
)
from .subscriptions import SubscriptionRepo, compute_mute_end_ts, normalize_group_ids


class StorageBundle:
    """Explicitly owned facade holding ``db``, ``subs``, ``catalog``, ``cache``, and ``outbox``."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        db_filename: str = "state.sqlite3",
        page_mem_max_bytes: int = DEFAULT_PAGE_MEM_MAX_BYTES,
        logo_mem_max_bytes: int = DEFAULT_LOGO_MEM_MAX_BYTES,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.db = Database(self.data_dir, db_filename=db_filename)
        self.outbox = OutboxRepo(self.db, self.data_dir)
        self.subs = SubscriptionRepo(
            self.db,
            on_unmute_wake=self.outbox.wake_muted_group,
        )
        self.catalog = CatalogRepo(self.db)
        self.cache = FileCache(
            self.data_dir,
            db_filename=db_filename,
            page_mem_max_bytes=page_mem_max_bytes,
            logo_mem_max_bytes=logo_mem_max_bytes,
        )

    async def initialize(self) -> int:
        """Initialize directories, migrate SQLite to v10, import legacy JSON, and warm origin cache."""
        self.cache.ensure_dirs()
        version = await self.db.initialize()
        await self.subs.preload_origins()
        return version

    async def close(self) -> None:
        """Cleanly close the SQLite connection and single-writer executor."""
        await self.db.close()

    async def __aenter__(self) -> StorageBundle:
        await self.initialize()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


__all__ = [
    "DEFAULT_LOGO_MEM_MAX_BYTES",
    "DEFAULT_PAGE_MEM_MAX_BYTES",
    "SCHEMA_VERSION",
    "VALID_OUTBOX_KINDS",
    "VALID_PAYLOAD_KINDS",
    "CatalogRepo",
    "Database",
    "FileCache",
    "OutboxRepo",
    "OutboxStatus",
    "OutboxTarget",
    "StorageBundle",
    "SubscriptionRepo",
    "compute_mute_end_ts",
    "group_id_from_umo",
    "group_target_umo",
    "logo_key",
    "make_batch_key",
    "normalize_group_ids",
    "sniff_mime",
]
