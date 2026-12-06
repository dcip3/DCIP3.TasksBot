"""Runtime state for preview workflows."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# A preview held for its render can wait for days; older rows are leftovers.
_MESSAGE_ROW_MAX_AGE_SECONDS = 14 * 24 * 3600


class PreviewMessageRegistry(dict):
    """preview_job_id -> (chat_id, message_id), kept on disk once attached.

    The progress message is how a preview's video replaces "queued" in the
    chat. Held in memory only, every restart - every deploy - forgot it: the
    video then arrived as a new message and "✅ Preview job queued", with its
    cancel button, stayed in the chat for good. Writes go through to SQLite;
    `attach` loads what was there before the restart. Until attached it is a
    plain dict, which keeps tests and tools off the real database.
    """

    def __init__(self) -> None:
        super().__init__()
        self._db_path: Optional[str] = None

    def attach(self, db_path: str) -> int:
        self._db_path = db_path
        try:
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(
                    "DELETE FROM preview_messages WHERE created_at < ?",
                    (int(time.time()) - _MESSAGE_ROW_MAX_AGE_SECONDS,),
                )
                rows = conn.execute(
                    "SELECT job_id, chat_id, message_id FROM preview_messages"
                ).fetchall()
        except Exception as exc:
            logger.warning("Could not load preview progress messages: %s", exc)
            return 0
        for job_id, chat_id, message_id in rows:
            dict.__setitem__(self, str(job_id), (int(chat_id), int(message_id)))
        return len(rows)

    def detach(self) -> None:
        self._db_path = None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS preview_messages (
                job_id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        return conn

    def _write(self, sql: str, params: tuple) -> None:
        if not self._db_path:
            return
        try:
            # closing(): the connection's own context manager only commits.
            with contextlib.closing(self._connect()) as conn, conn:
                conn.execute(sql, params)
        except Exception as exc:
            # Losing the row only costs the clean-up after a restart.
            logger.warning("Could not store preview progress message: %s", exc)

    def __setitem__(self, job_id: str, value: tuple[int, int]) -> None:
        super().__setitem__(job_id, value)
        chat_id, message_id = value
        self._write(
            "INSERT OR REPLACE INTO preview_messages (job_id, chat_id, message_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (str(job_id), int(chat_id), int(message_id), int(time.time())),
        )

    def __delitem__(self, job_id: str) -> None:
        super().__delitem__(job_id)
        self._write("DELETE FROM preview_messages WHERE job_id = ?", (str(job_id),))

    _MISSING = object()

    def pop(self, job_id, default=_MISSING):
        if job_id in self:
            value = super().pop(job_id)
            self._write("DELETE FROM preview_messages WHERE job_id = ?", (str(job_id),))
            return value
        if default is PreviewMessageRegistry._MISSING:
            raise KeyError(job_id)
        return default

    def popitem(self):
        job_id, value = super().popitem()
        self._write("DELETE FROM preview_messages WHERE job_id = ?", (str(job_id),))
        return job_id, value

    def clear(self) -> None:
        super().clear()
        self._write("DELETE FROM preview_messages", ())

    def setdefault(self, job_id, default=None):
        if job_id not in self:
            self[job_id] = default
        return self[job_id]

    def update(self, *args, **kwargs) -> None:
        for job_id, value in dict(*args, **kwargs).items():
            self[job_id] = value

    def forget_in_memory(self) -> None:
        """What a process restart does: the rows stay, memory is emptied."""
        super().clear()


@dataclass
class PreviewRuntimeState:
    message_registry: PreviewMessageRegistry = field(default_factory=PreviewMessageRegistry)
    animation_tasks: dict[str, asyncio.Task] = field(default_factory=dict)
    upload_wait_notice_jobs: set[str] = field(default_factory=set)
    # Preview jobs the watcher follows without a progress message in chat
    # (auto previews): preview_job_id -> (telegram_user_id, source_job_id).
    tracked_previews: dict[str, tuple[int, str | None]] = field(default_factory=dict)
    # Consecutive lookups where a followed preview job was not found in Deadline.
    missing_preview_strikes: dict[str, int] = field(default_factory=dict)


preview_state = PreviewRuntimeState()
