import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bot.chat_archive import ChatArchive
import webui


class FakeArchive:
    def list_accounts(self):
        return [{"account_id": "acct-1", "message_count": 2, "last_message_at": 10}]

    def list_sessions(self, account_id=None, *, chat_type=None, chat_id=None, search="", keyword="", object_search="", start_time=None, end_time=None, limit=50, offset=0):
        return {"items": [{"account_id": account_id or "acct-1", "chat_type": chat_type or "group",
                           "chat_id": chat_id or "room-1", "chat_name": "Room", "message_count": 2,
                           "last_message_at": 10}][offset:offset + limit], "total": 1, "limit": limit, "offset": offset}

    def list_messages(self, account_id, chat_type, chat_id, *, search="", keyword="", before_id=None, start_time=None, end_time=None, limit=50, offset=0):
        return {"items": [{"id": 2, "account_id": account_id, "chat_type": chat_type,
                           "chat_id": chat_id, "message_id": "m2", "direction": "incoming",
                           "sender_id": "u1", "sender_name": "User", "chat_name": "Room",
                           "text": "hello", "media": [{"type": "image", "summary": "photo"}],
                           "timestamp": 10, "status": "received", "error": None}][offset:offset + limit],
                "total": 1, "limit": limit, "offset": offset, "next_before_id": None}


class WebUIArchiveAPITests(unittest.TestCase):
    def setUp(self):
        self.config = patch.object(webui, "get_webui_config", return_value={"access_token": "secret", "ui_version": "modern"})
        self.config.start()
        self.addCleanup(self.config.stop)
        self.archive = patch.object(webui, "_chat_archive", return_value=FakeArchive())
        self.archive.start()
        self.addCleanup(self.archive.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), webui.WebUIHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def get(self, path, token="secret"):
        headers = {"X-WebUI-Token": token} if token else {}
        try:
            with urlopen(Request(self.base + path, headers=headers), timeout=2) as response:
                raw = response.read()
                try:
                    body = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    body = raw.decode("utf-8", errors="replace")
                return response.status, body
        except HTTPError as error:
            raw = error.read()
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                body = raw.decode("utf-8", errors="replace")
            return error.code, body

    def test_archive_response_is_isolated_from_client_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "isolated.sqlite3"
            archive = ChatArchive(path)
            archive.record(account_id="acct-1", chat_type="group", chat_id="room-1",
                           message_id="msg-1", direction="incoming", text="hello")
            with patch.object(webui, "_chat_archive", return_value=archive):
                status, body = self.get("/api/archive/messages?account_id=acct-1&chat_type=group&chat_id=room-1&db_path=C%3A%5Csecret.sqlite3")
            self.assertEqual(status, 200)
            self.assertNotIn("secret.sqlite3", json.dumps(body))
            self.assertTrue(path.exists())

    def test_auth_rejects_missing_and_accepts_token_for_archive_endpoints(self):
        status, body = self.get("/api/archive/accounts", token="")
        self.assertEqual(status, 401)
        self.assertFalse(body["ok"])
        status, body = self.get("/api/archive/accounts")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["items"][0]["account_id"], "acct-1")

    def test_sessions_filter_pagination_and_fixed_limit(self):
        status, body = self.get("/api/archive/sessions?account_id=acct-1&chat_type=group&search=room&limit=500&offset=0")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["limit"], 100)
        self.assertEqual(body["data"]["items"][0]["chat_id"], "room-1")
        status, body = self.get("/api/archive/sessions?chat_type=other")
        self.assertEqual(status, 400)
        self.assertEqual(body["code"], "INVALID_PARAMETER")
        status, body = self.get("/api/archive/sessions?offset=-1")
        self.assertEqual(status, 400)

    def test_archive_time_filters_and_exact_chat_id_are_forwarded(self):
        archive = FakeArchive()
        with patch.object(webui, "_chat_archive", return_value=archive):
            with patch.object(archive, "list_sessions", wraps=archive.list_sessions) as sessions:
                status, _ = self.get("/api/archive/sessions?chat_id=room-7&keyword=hello&start_time=10&end_time=20")
                self.assertEqual(status, 200)
                self.assertEqual(sessions.call_args.kwargs["chat_id"], "room-7")
                self.assertEqual(sessions.call_args.kwargs["keyword"], "hello")
                self.assertEqual(sessions.call_args.kwargs["start_time"], 10.0)
                self.assertEqual(sessions.call_args.kwargs["end_time"], 20.0)
            with patch.object(archive, "list_messages", wraps=archive.list_messages) as messages:
                status, _ = self.get("/api/archive/messages?account_id=acct-1&chat_type=group&chat_id=room-1&start_time=10.5")
                self.assertEqual(status, 200)
                self.assertEqual(messages.call_args.kwargs["keyword"], "")
                self.assertEqual(messages.call_args.kwargs["start_time"], 10.5)

    def test_invalid_time_range_is_rejected(self):
        for query in ("start_time=nope", "start_time=-1", "start_time=nan", "start_time=20&end_time=10"):
            status, body = self.get("/api/archive/sessions?" + query)
            self.assertEqual(status, 400)
            self.assertEqual(body["code"], "INVALID_PARAMETER")

    def test_message_detail_requires_session_identity_and_is_read_only_allowlist(self):
        status, _ = self.get("/api/archive/messages")
        self.assertEqual(status, 400)
        status, body = self.get("/api/archive/messages?account_id=acct-1&chat_type=group&chat_id=room-1&limit=2")
        self.assertEqual(status, 200)
        text = json.dumps(body)
        for forbidden in ("prompt", "token", "headers", "Authorization", "url", "file"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(body["data"]["items"][0]["media"], [{"type": "image", "summary": "photo"}])
        self.assertIsNone(body["data"]["next_before_id"])

    def test_ui_state_remains_token_guarded(self):
        status, body = self.get("/api/ui-state", token="")
        self.assertEqual(status, 401)
        self.assertFalse(body["ok"])

    def test_login_cold_start_serves_only_allowlisted_version(self):
        status, body = self.get("/auth/login", token="")
        self.assertEqual(status, 200)
        self.assertIn('data-webui-version="modern"', body)
        self.assertIn('data-webui-version-source="server"', body)

    def test_login_version_falls_back_to_classic_without_exposing_config(self):
        with patch.object(webui, "get_webui_config", return_value={"ui_version": 'modern\"><script>alert(1)</script>', "access_token": "never-return"}):
            page = webui._login_html()
        self.assertIn('data-webui-version="classic"', page)
        self.assertIn('data-webui-version-source="server"', page)
        self.assertNotIn("never-return", page)

    def test_webui_multi_command_prefixes_schema_save_and_chatroom_interception(self):
        schema = webui.build_ui_schema({})
        bot_section = next(s for s in schema if s["key"] == "bot")
        prefix_field = next(f for f in bot_section["fields"] if f["path"] == "Others.command_prefixes")
        self.assertEqual(prefix_field["type"], "list")
        history_section = next(s for s in schema if s["key"] == "history")
        self.assertIn("<svg", history_section["icon"])

        # set_ui_value syncs command_prefixes and legacy reminder, preserving explicit empty []
        payload = {"config_json": {"Others": {}}}
        webui.set_ui_value(payload, "Others.command_prefixes", ["/", "!", "#", "!"])
        self.assertEqual(payload["config_json"]["Others"]["command_prefixes"], ["/", "!", "#"])
        self.assertEqual(payload["config_json"]["Others"]["reminder"], "/")

        webui.set_ui_value(payload, "Others.command_prefixes", [])
        self.assertEqual(payload["config_json"]["Others"]["command_prefixes"], [])
        self.assertEqual(payload["config_json"]["Others"]["reminder"], "")

        # WebUI chatroom recognizes all configured prefixes and ignores all when empty
        with patch.object(webui, "_chatroom_others", return_value={"command_prefixes": ["/", "!", "#"], "reminder": "/"}):
            self.assertIsNotNone(webui._chatroom_handle_command("/help"))
            self.assertIsNotNone(webui._chatroom_handle_command("!help"))
            self.assertIsNotNone(webui._chatroom_handle_command("#reset"))
            self.assertIsNone(webui._chatroom_handle_command("普通聊天"))
        with patch.object(webui, "_chatroom_others", return_value={"command_prefixes": [], "reminder": ""}):
            self.assertIsNone(webui._chatroom_handle_command("/help"))
            self.assertIsNone(webui._chatroom_handle_command("!help"))


if __name__ == "__main__":
    unittest.main()
