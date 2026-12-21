"""SQLite-backed, read-only-queryable chat archive.

Only normalized text and allow-listed attachment metadata are persisted; message
payloads, attachment bytes, URLs, and local paths are never copied.
"""
from __future__ import annotations

import atexit
import json
import logging
import math
import os
import queue
import sqlite3
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Any

MAX_MESSAGES_PER_SESSION = 700
MAX_PAGE_SIZE = 100
MAX_PENDING_WRITES = 2048

_LOGGER = logging.getLogger("XcBot")
_ACTIVE_ARCHIVES: weakref.WeakSet["ChatArchive"] = weakref.WeakSet()
_ACTIVE_LOCK = threading.Lock()


def _flush_all_archives() -> None:
    with _ACTIVE_LOCK:
        archives = list(_ACTIVE_ARCHIVES)
    for archive in archives:
        try:
            archive.close(timeout=3.0)
        except Exception:
            pass


atexit.register(_flush_all_archives)


def _safe_media(media: Any) -> list[dict[str, str]]:
    if not isinstance(media, (list, tuple)):
        return []
    safe = []
    for item in media[:100]:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if not isinstance(kind, str) or len(kind) > 32:
            continue
        entry = {"type": kind}
        # These are descriptive identifiers, not URLs, filenames or binary data.
        for key in ("summary", "id"):
            value = item.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                entry[key] = str(value)[:128]
        safe.append(entry)
    return safe


def _bound_page(value: Any, default: int = 50) -> int:
    try:
        return max(1, min(int(value), MAX_PAGE_SIZE))
    except (TypeError, ValueError, OverflowError):
        return default


def _prepare_record_params(*, account_id, chat_type, chat_id, message_id=None, direction,
                           sender_id="", sender_name="", chat_name="", text="", media=None,
                           timestamp=None, status=None, error=None) -> tuple[Any, ...] | None:
    account_id, chat_id = str(account_id or ""), str(chat_id or "")
    if not account_id or not chat_id or chat_type not in ("group", "private"):
        return None
    if direction not in ("incoming", "outgoing"):
        raise ValueError("invalid_direction")
    if status is None:
        status = "received" if direction == "incoming" else "sent"
    if status not in ("received", "sent", "failed"):
        raise ValueError("invalid_status")
    mid = str(message_id) if message_id not in (None, "") else f"local-{uuid.uuid4().hex}"
    clean_text = str(text or "")[:3000]
    media_json = json.dumps(_safe_media(media), ensure_ascii=False, separators=(",", ":"))
    stamp = float(timestamp) if timestamp is not None else time.time()
    return (
        account_id,
        chat_type,
        chat_id,
        mid,
        direction,
        str(sender_id or "")[:128],
        str(sender_name or "")[:256],
        str(chat_name or "")[:256],
        clean_text,
        media_json,
        stamp,
        status,
        str(error)[:80] if error else None,
    )


class ChatArchive:
    """Thread-safe SQLite archive with WAL mode and bounded non-blocking write queue."""

    def __init__(self, db_path: str | os.PathLike | None = None, *, max_pending: int = MAX_PENDING_WRITES):
        self.db_path = Path(db_path) if db_path is not None else Path(__file__).resolve().parents[1] / "data" / "chat_archive.sqlite3"
        self._lock = threading.RLock()
        self._initialized = False
        self._max_pending = max(1, int(max_pending or MAX_PENDING_WRITES))
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=self._max_pending)
        self._worker_lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._closed = False
        self._pending_count = 0
        self._dropped_count = 0
        self._write_error_count = 0
        self._last_drop_warn = 0.0
        with _ACTIVE_LOCK:
            _ACTIVE_ARCHIVES.add(self)

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    @property
    def write_error_count(self) -> int:
        return self._write_error_count

    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self, conn):
        if self._initialized:
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        except Exception:
            pass
        conn.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL,
            chat_type TEXT NOT NULL CHECK(chat_type IN ('group','private')),
            chat_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            direction TEXT NOT NULL CHECK(direction IN ('incoming','outgoing')),
            sender_id TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            chat_name TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL DEFAULT '',
            media_json TEXT NOT NULL DEFAULT '[]',
            timestamp REAL NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('received','sent','failed')),
            error TEXT
        )""")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_archive_message
            ON messages(account_id, chat_type, chat_id, direction, message_id)""")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_chat_archive_session ON messages(account_id, chat_type, chat_id, id DESC)")
        conn.commit()
        self._initialized = True

    def _insert_prepared(self, conn, params: tuple[Any, ...]) -> int | None:
        account_id, chat_type, chat_id, mid, direction = params[0], params[1], params[2], params[3], params[4]
        found = conn.execute(
            """SELECT id FROM messages WHERE account_id=? AND chat_type=?
            AND chat_id=? AND direction=? AND message_id=?""",
            (account_id, chat_type, chat_id, direction, mid),
        ).fetchone()
        if found:
            return None
        cursor = conn.execute(
            """INSERT INTO messages
            (account_id,chat_type,chat_id,message_id,direction,sender_id,sender_name,chat_name,
             text,media_json,timestamp,status,error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            params,
        )
        rowid = int(cursor.lastrowid)
        conn.execute(
            """DELETE FROM messages WHERE id IN (
                SELECT id FROM messages WHERE account_id=? AND chat_type=? AND chat_id=?
                ORDER BY id DESC LIMIT -1 OFFSET ?
            )""",
            (account_id, chat_type, chat_id, MAX_MESSAGES_PER_SESSION),
        )
        return rowid

    def _write_batch(self, batch: list[tuple[Any, ...]]) -> None:
        if not batch:
            return
        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                for params in batch:
                    self._insert_prepared(conn, params)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _ensure_worker(self) -> None:
        with self._worker_lock:
            if self._closed:
                return
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=self._writer_loop, name="ChatArchiveWriter", daemon=True)
            self._worker.start()

    def _writer_loop(self) -> None:
        while True:
            kind, payload = self._queue.get()
            if kind == "stop":
                if isinstance(payload, threading.Event):
                    payload.set()
                self._queue.task_done()
                return
            if kind == "flush":
                if isinstance(payload, threading.Event):
                    payload.set()
                self._queue.task_done()
                continue

            batch: list[tuple[Any, ...]] = [payload]
            flushes: list[threading.Event] = []
            stop_event: threading.Event | None = None
            # Drain immediately available items into one transaction for throughput & clean closing.
            while len(batch) < 64:
                try:
                    nk, np = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nk == "record":
                    batch.append(np)
                elif nk == "flush":
                    if isinstance(np, threading.Event):
                        flushes.append(np)
                    self._queue.task_done()
                    break
                elif nk == "stop":
                    stop_event = np if isinstance(np, threading.Event) else threading.Event()
                    self._queue.task_done()
                    break
            try:
                self._write_batch(batch)
            except Exception as exc:
                self._write_error_count += len(batch)
                try:
                    _LOGGER.warning("聊天归档异步写入失败(%d条): %s", len(batch), type(exc).__name__)
                except Exception:
                    pass
            finally:
                with self._worker_lock:
                    self._pending_count = max(0, self._pending_count - len(batch))
                for _ in batch:
                    self._queue.task_done()
                for ev in flushes:
                    ev.set()
                if stop_event is not None:
                    stop_event.set()
                    return

    def enqueue_record(self, **kwargs) -> bool:
        """Non-blocking archive write for async event loops. Bounded queue; never blocks caller."""
        params = _prepare_record_params(**kwargs)
        if params is None:
            return False
        if self._closed:
            return False
        self._ensure_worker()
        try:
            with self._worker_lock:
                self._queue.put_nowait(("record", params))
                self._pending_count += 1
            return True
        except queue.Full:
            self._dropped_count += 1
            now = time.monotonic()
            if now - self._last_drop_warn >= 30.0:
                self._last_drop_warn = now
                try:
                    _LOGGER.warning("聊天归档写入队列已满(%d)，已丢弃 %d 条归档消息", self._max_pending, self._dropped_count)
                except Exception:
                    pass
            return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for queued async writes to commit to SQLite."""
        with self._worker_lock:
            worker = self._worker
            if worker is None or not worker.is_alive():
                return True
        done = threading.Event()
        try:
            self._queue.put(("flush", done), timeout=max(0.1, float(timeout)))
        except queue.Full:
            return False
        return done.wait(timeout=max(0.1, float(timeout)))

    def close(self, timeout: float = 5.0) -> None:
        """Drain pending writes and stop the background writer thread."""
        with self._worker_lock:
            self._closed = True
            worker = self._worker
        if worker is None or not worker.is_alive():
            return
        done = threading.Event()
        try:
            self._queue.put(("stop", done), timeout=max(0.1, float(timeout)))
            done.wait(timeout=max(0.1, float(timeout)))
        except queue.Full:
            pass
        worker.join(timeout=max(0.1, float(timeout)))

    def record(self, *, account_id, chat_type, chat_id, message_id=None, direction,
               sender_id="", sender_name="", chat_name="", text="", media=None,
               timestamp=None, status=None, error=None) -> int | None:
        """Synchronously insert an event and trim that account+chat to the latest 700 rows.

        Returns row id, or None for an already-seen directional message ID. Errors are
        intentionally raised here so callers can isolate/log them without breaking send.
        """
        params = _prepare_record_params(
            account_id=account_id, chat_type=chat_type, chat_id=chat_id,
            message_id=message_id, direction=direction, sender_id=sender_id,
            sender_name=sender_name, chat_name=chat_name, text=text, media=media,
            timestamp=timestamp, status=status, error=error,
        )
        if params is None:
            return None
        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                rowid = self._insert_prepared(conn, params)
                conn.commit()
                return rowid
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _rows(self, sql, params=()):
        if self._pending_count > 0:
            self.flush(timeout=3.0)
        with self._lock:
            conn = self._connect()
            try:
                self._ensure_schema(conn)
                return [dict(row) for row in conn.execute(sql, params).fetchall()]
            finally:
                conn.close()

    @staticmethod
    def _decode(row):
        row["media"] = json.loads(row.pop("media_json") or "[]")
        return row

    def list_accounts(self) -> list[dict]:
        return self._rows("""SELECT account_id,COUNT(*) AS message_count,MAX(timestamp) AS last_message_at
            FROM messages GROUP BY account_id ORDER BY last_message_at DESC, account_id""")

    @staticmethod
    def _time_clauses(start_time=None, end_time=None):
        clauses, params = [], []
        if start_time is not None:
            try:
                start_time = float(start_time)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("invalid_start_time") from None
            if not math.isfinite(start_time):
                raise ValueError("invalid_start_time")
            clauses.append("timestamp>=?"); params.append(start_time)
        if end_time is not None:
            try:
                end_time = float(end_time)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("invalid_end_time") from None
            if not math.isfinite(end_time):
                raise ValueError("invalid_end_time")
            clauses.append("timestamp<=?"); params.append(end_time)
        if start_time is not None and end_time is not None and start_time > end_time:
            raise ValueError("invalid_time_range")
        return clauses, params

    def list_sessions(self, account_id=None, *, chat_type=None, chat_id=None, search="", object_search="",
                      keyword="", start_time=None, end_time=None, limit=50, offset=0) -> dict:
        """List matching sessions; times are inclusive Unix epoch seconds.

        object_search matches chat id/name, keyword matches message body. Legacy search
        is kept as an alias that matches either object metadata or text.
        """
        limit, offset = _bound_page(limit), max(0, int(offset or 0))
        clauses, params = self._time_clauses(start_time, end_time)
        if account_id is not None:
            clauses.append("account_id=?"); params.append(str(account_id))
        if chat_type is not None:
            if chat_type not in ("group", "private"):
                raise ValueError("invalid_chat_type")
            clauses.append("chat_type=?"); params.append(chat_type)
        if chat_id is not None:
            clauses.append("chat_id=?"); params.append(str(chat_id))
        if object_search:
            term = f"%{str(object_search)[:128]}%"
            clauses.append("(chat_id LIKE ? OR chat_name LIKE ?)"); params.extend((term, term))
        effective_keyword = keyword if keyword else ""
        legacy_search = search if not object_search and not effective_keyword else ""
        if effective_keyword:
            clauses.append("text LIKE ?"); params.append(f"%{str(effective_keyword)[:128]}%")
        elif legacy_search:
            term = f"%{str(legacy_search)[:128]}%"
            clauses.append("(chat_id LIKE ? OR chat_name LIKE ? OR text LIKE ?)")
            params.extend((term, term, term))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        count = self._rows(f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM messages{where} GROUP BY account_id,chat_type,chat_id)", params)[0]["n"]
        rows = self._rows(f"""SELECT account_id,chat_type,chat_id,
            COALESCE(NULLIF(MAX(chat_name), ''), '') AS chat_name,
            COUNT(*) AS message_count,MAX(timestamp) AS last_message_at
            FROM messages{where} GROUP BY account_id,chat_type,chat_id
            ORDER BY last_message_at DESC,account_id,chat_type,chat_id LIMIT ? OFFSET ?""", (*params, limit, offset))
        return {"items": rows, "total": count, "limit": limit, "offset": offset}

    def list_messages(self, account_id, chat_type, chat_id, *, search="", keyword="", before_id=None,
                      start_time=None, end_time=None, limit=50, offset=0) -> dict:
        if chat_type not in ("group", "private"):
            raise ValueError("invalid_chat_type")
        limit, offset = _bound_page(limit), max(0, int(offset or 0))
        # Business filters determine total (stable across cursor pagination).
        base = ["account_id=?", "chat_type=?", "chat_id=?"]
        base_params: list[Any] = [str(account_id), chat_type, str(chat_id)]
        time_clauses, time_params = self._time_clauses(start_time, end_time)
        base.extend(time_clauses); base_params.extend(time_params)
        effective_keyword = keyword if keyword else search
        if effective_keyword:
            base.append("text LIKE ?"); base_params.append(f"%{str(effective_keyword)[:128]}%")
        base_where = " WHERE " + " AND ".join(base)
        total = self._rows(f"SELECT COUNT(*) AS n FROM messages{base_where}", base_params)[0]["n"]

        page_clauses = list(base)
        page_params = list(base_params)
        if before_id is not None:
            page_clauses.append("id<?"); page_params.append(int(before_id))
        page_where = " WHERE " + " AND ".join(page_clauses)
        # Fetch limit + 1 to determine accurately whether older rows remain.
        rows = self._rows(
            f"SELECT * FROM messages{page_where} ORDER BY id DESC LIMIT ? OFFSET ?",
            (*page_params, limit + 1, offset),
        )
        has_more = len(rows) > limit
        items = [self._decode(row) for row in rows[:limit]]
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "next_before_id": items[-1]["id"] if (has_more and items) else None,
        }


_default_archive: ChatArchive | None = None
_default_lock = threading.Lock()


def get_chat_archive() -> ChatArchive:
    global _default_archive
    with _default_lock:
        if _default_archive is None:
            _default_archive = ChatArchive()
        return _default_archive


def set_default_chat_archive(archive: ChatArchive | None) -> ChatArchive | None:
    """Replace default archive instance (used by tests to isolate from data/chat_archive.sqlite3)."""
    global _default_archive
    with _default_lock:
        previous = _default_archive
        _default_archive = archive
        return previous
