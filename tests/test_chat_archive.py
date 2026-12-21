import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bot.chat_archive import ChatArchive


class ChatArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "archive.sqlite3"
        self.archive = ChatArchive(self.db)
        self.addCleanup(self.archive.close)

    def record(self, mid, *, direction="incoming", **kw):
        text = kw.pop("text", f"message {mid}")
        return self.archive.record(
            account_id="1", chat_type="group", chat_id="2",
            message_id=mid, direction=direction, text=text, **kw
        )

    def test_direction_in_unique_key_and_duplicate_idempotent(self):
        self.assertIsNotNone(self.record("42"))
        self.assertIsNone(self.record("42"))
        self.assertIsNotNone(self.record("42", direction="outgoing", status="sent"))
        page = self.archive.list_messages("1", "group", "2")
        self.assertEqual({m["direction"] for m in page["items"]}, {"incoming", "outgoing"})
        self.assertEqual(page["total"], 2)

    def test_attachment_metadata_is_allowlisted(self):
        self.record(
            "1",
            media=[{"type": "image", "summary": "cat", "url": "https://secret.invalid/x",
                    "file": "C:/secret", "bytes": b"not copied"}],
        )
        media = self.archive.list_messages("1", "group", "2")["items"][0]["media"]
        self.assertEqual(media, [{"type": "image", "summary": "cat"}])
        self.assertNotIn("secret", str(media))

    def test_time_filters_are_inclusive_and_session_aggregates_match(self):
        for mid, stamp in (("early", 100.0), ("start", 200.0), ("middle", 250.0), ("end", 300.0), ("late", 400.0)):
            self.archive.record(
                account_id="1", chat_type="group", chat_id="2", message_id=mid,
                direction="incoming", timestamp=stamp, text=f"time {mid}",
            )
        sessions = self.archive.list_sessions(account_id="1", chat_type="group", start_time=200, end_time=300)
        self.assertEqual(sessions["total"], 1)
        self.assertEqual(sessions["items"][0]["message_count"], 3)
        self.assertEqual(sessions["items"][0]["last_message_at"], 300)
        msgs = self.archive.list_messages("1", "group", "2", start_time=200, end_time=300)
        self.assertEqual({m["message_id"] for m in msgs["items"]}, {"start", "middle", "end"})
        filtered = self.archive.list_sessions(chat_id="2", start_time=300, end_time=300)
        self.assertEqual(filtered["items"][0]["message_count"], 1)
        self.assertEqual(self.archive.list_sessions(chat_id="missing")["total"], 0)
        with self.assertRaises(ValueError):
            self.archive.list_messages("1", "group", "2", start_time=301, end_time=300)

    def test_per_session_rolls_to_700_without_cross_account_or_chat_trim(self):
        for i in range(705):
            self.record(str(i))
        self.archive.record(account_id="1", chat_type="private", chat_id="2", direction="incoming", message_id="x")
        self.archive.record(account_id="9", chat_type="group", chat_id="2", direction="incoming", message_id="x")
        page = self.archive.list_messages("1", "group", "2", limit=100)
        self.assertEqual(page["total"], 700)
        self.assertEqual(page["items"][0]["message_id"], "704")
        self.assertEqual(page["items"][-1]["message_id"], "605")
        self.assertIsNotNone(page["next_before_id"])
        self.assertEqual(self.archive.list_messages("1", "private", "2")["total"], 1)
        self.assertEqual(self.archive.list_messages("9", "group", "2")["total"], 1)

    def test_cursor_pagination_keeps_total_stable_with_no_duplicates_or_gaps(self):
        for i in range(12):
            self.record(f"m{i}", text=f"msg-{i}", chat_name="测试群")
        seen = []
        before_id = None
        for _ in range(5):
            page = self.archive.list_messages("1", "group", "2", before_id=before_id, limit=5)
            # Total MUST stay 12 across every page instead of shrinking by before_id!
            self.assertEqual(page["total"], 12)
            seen.extend(m["message_id"] for m in page["items"])
            before_id = page["next_before_id"]
            if before_id is None:
                break
        self.assertEqual(len(seen), 12)
        self.assertEqual(len(set(seen)), 12)
        self.assertEqual(seen, [f"m{i}" for i in range(11, -1, -1)])
        # Object search matches chat_name and chat_id
        by_name = self.archive.list_sessions(object_search="测试")
        self.assertEqual(by_name["total"], 1)
        self.assertEqual(by_name["items"][0]["chat_name"], "测试群")

    def test_async_enqueue_does_not_block_event_loop_under_slow_sqlite_write(self):
        # Artificially stall SQLite batch write and prove asyncio heartbeat still progresses immediately.
        gate = threading.Event()
        orig_write_batch = self.archive._write_batch

        def slow_write(batch):
            gate.wait(timeout=2.0)
            return orig_write_batch(batch)

        self.archive._write_batch = slow_write

        async def run():
            t0 = time.monotonic()
            ok = self.archive.enqueue_record(
                account_id="1", chat_type="group", chat_id="99",
                message_id="slow-1", direction="incoming", text="hello",
            )
            enqueue_ms = (time.monotonic() - t0) * 1000
            ticks = 0
            for _ in range(5):
                await asyncio.sleep(0.01)
                ticks += 1
            return ok, enqueue_ms, ticks

        ok, enqueue_ms, ticks = asyncio.run(run())
        gate.set()
        self.assertTrue(ok)
        self.assertLess(enqueue_ms, 100.0)
        self.assertEqual(ticks, 5)
        self.assertTrue(self.archive.flush(timeout=3.0))
        reopened = ChatArchive(self.db)
        self.addCleanup(reopened.close)
        msgs = reopened.list_messages("1", "group", "99")
        self.assertEqual(msgs["total"], 1)
        self.assertEqual(msgs["items"][0]["text"], "hello")

    def test_reopen_search_bounded_pagination_and_failed_status(self):
        self.record("1", text="needle one")
        self.archive.record(
            account_id="1", chat_type="private", chat_id="3", message_id="bad",
            direction="outgoing", status="failed", error="TimeoutError", text="needle failed",
        )
        reopened = ChatArchive(self.db)
        self.addCleanup(reopened.close)
        messages = reopened.list_messages("1", "group", "2", search="needle", limit=999)
        self.assertEqual(messages["limit"], 100)
        self.assertEqual(messages["items"][0]["text"], "needle one")
        failed = reopened.list_messages("1", "private", "3")["items"][0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "TimeoutError")
        sessions = reopened.list_sessions(account_id="1", search="needle")
        self.assertEqual(sessions["total"], 2)


if __name__ == "__main__":
    unittest.main()
