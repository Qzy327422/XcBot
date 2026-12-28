# -*- coding: utf-8 -*-
"""v4.3.2 边角功能修复回归测试。"""
from __future__ import annotations

import ast
import asyncio
import base64
import importlib.util
import io
import json
import pathlib
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import zipfile
from unittest.mock import AsyncMock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]

import webui
from bot import agent_tasks, knowledge_base, safe_calc


def _load_module(name: str, rel_path: str, extra_globals: dict | None = None):
    spec = importlib.util.spec_from_file_location(name, str(ROOT / rel_path))
    mod = importlib.util.module_from_spec(spec)
    if extra_globals:
        mod.__dict__.update(extra_globals)
    spec.loader.exec_module(mod)
    return mod


def _exec_main_defs(env: dict, *names: str) -> None:
    src = (ROOT / "main.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="main.py")
    wanted = set(names)
    selected = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in wanted
    ]
    mod = ast.Module(body=selected, type_ignores=[])
    exec(compile(mod, "main.py", "exec"), env)


class TestSafeCalcFixes(unittest.TestCase):
    def test_unit_and_decaying_powers_succeed(self):
        self.assertEqual(safe_calc.safe_eval("1 ** 5000"), 1)
        self.assertEqual(safe_calc.safe_eval("0 ** 5000"), 0)
        self.assertEqual(safe_calc.safe_eval("(-1) ** 5001"), -1)
        val = safe_calc.safe_eval("2 ** -5000")
        self.assertEqual(val, 0.0)

    def test_negative_fractional_power_rejected_cleanly(self):
        with self.assertRaises(safe_calc.CalcError) as ctx:
            safe_calc.safe_eval("(-1) ** 0.5")
        self.assertIn("负数", str(ctx.exception))

        with self.assertRaises(safe_calc.CalcError) as ctx2:
            safe_calc.safe_eval("(-1) ** 0.5 + 1")
        self.assertIn("负数", str(ctx2.exception))

    def test_zero_negative_power_rejected(self):
        with self.assertRaises(safe_calc.CalcError):
            safe_calc.safe_eval("0 ** -1")


class TestKnowledgeBaseChunkFix(unittest.TestCase):
    def test_oversized_paragraph_does_not_emit_orphan_overlap_chunk(self):
        p1 = "A" * 180
        p2 = "B" * 450
        chunks = knowledge_base._chunks(f"{p1}\n\n{p2}", size=200, overlap=50)
        self.assertEqual(chunks[0], p1)
        # 第二个块必须是超长段落的开头，而不是 p1 尾部 50 字符的孤立重复块
        self.assertTrue(chunks[1].startswith("B" * 50), f"unexpected orphan chunk: {chunks[1]!r}")


class TestAgentTasksFixes(unittest.IsolatedAsyncioTestCase):
    def test_parse_when_rejects_inf_and_overflow_relative_times(self):
        for bad in ("+infh", "+nanh", "+999999999d", "+1e20s"):
            ts, err = agent_tasks.parse_when(bad)
            self.assertEqual(ts, 0.0, msg=f"{bad} should fail")
            self.assertTrue(err.startswith("error:"), msg=f"{bad} err={err!r}")

    def test_parse_when_leap_day_does_not_crash(self):
        ts, err = agent_tasks.parse_when("02-29 08:00")
        # 无论当前是否闰年，都不能抛异常；应返回有效未来时间戳或明确 error 字符串
        if err:
            self.assertTrue(err.startswith("error:"))
        else:
            self.assertGreater(ts, time.time())

    async def test_recurring_task_resets_delivery_failures_after_giving_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = str(pathlib.Path(tmp) / "tasks.json")
            calls = []

            async def failing_notifier(task):
                calls.append(task["id"])
                return False

            agent_tasks.bind(store, failing_notifier)
            now = time.time()
            task_id = "rec12345"
            with agent_tasks._lock:
                agent_tasks._tasks = {
                    task_id: {
                        "id": task_id,
                        "session": "private_1",
                        "user_id": "1",
                        "group_id": "",
                        "is_group": False,
                        "content": "drink water",
                        "repeat": "daily",
                        "run_at": now - 10,
                        "cycle_base": now - 10,
                        "delivery_failures": agent_tasks.MAX_DELIVERY_RETRIES - 1,
                        "fired": 0,
                    }
                }
            await agent_tasks._run_one(dict(agent_tasks._tasks[task_id]), now)
            live = agent_tasks._tasks[task_id]
            self.assertEqual(live["delivery_failures"], 0)
            self.assertGreater(live["run_at"], now)


class TestWebUIPluginUploadAndSendLimit(unittest.TestCase):
    def _make_zip(self, entries: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for k, v in entries.items():
                zf.writestr(k, v)
        return buf.getvalue()

    def test_extract_plugin_zip_preserves_subdirs_when_root_has_files(self):
        raw = self._make_zip({
            "setup.py": b"TRIGGHT_KEYWORD = 'demo'\n",
            "utils/helper.py": b"VAL = 1\n",
        })
        with tempfile.TemporaryDirectory() as tmp:
            pdir = pathlib.Path(tmp) / "plugins"
            dest = pdir / "demo"
            with patch.object(webui, "PLUGIN_DIR", pdir):
                written = webui._extract_plugin_zip_safely(raw, dest)
            self.assertEqual(written, 2)
            self.assertTrue((dest / "setup.py").is_file())
            self.assertTrue((dest / "utils" / "helper.py").is_file())
            self.assertFalse((dest / "helper.py").exists())

    def test_extract_plugin_zip_strips_single_wrapper_dir(self):
        raw = self._make_zip({
            "demo-main/setup.py": b"TRIGGHT_KEYWORD = 'demo'\n",
            "demo-main/utils/helper.py": b"VAL = 1\n",
        })
        with tempfile.TemporaryDirectory() as tmp:
            pdir = pathlib.Path(tmp) / "plugins"
            dest = pdir / "demo"
            with patch.object(webui, "PLUGIN_DIR", pdir):
                written = webui._extract_plugin_zip_safely(raw, dest)
            self.assertEqual(written, 2)
            self.assertTrue((dest / "setup.py").is_file())
            self.assertTrue((dest / "utils" / "helper.py").is_file())

    def test_corrupt_zip_does_not_delete_existing_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir = pathlib.Path(tmp) / "plugins"
            dest = pdir / "existing"
            dest.mkdir(parents=True)
            (dest / "setup.py").write_text("KEEP = True\n", encoding="utf-8")
            with patch.object(webui, "PLUGIN_DIR", pdir):
                with self.assertRaises(Exception):
                    webui._extract_plugin_zip_safely(b"not-a-valid-zip", dest)
            self.assertEqual((dest / "setup.py").read_text(encoding="utf-8"), "KEEP = True\n")

    def test_plugin_replace_rolls_back_when_staging_rename_fails(self):
        raw = self._make_zip({"setup.py": b"NEW = True\n"})
        with tempfile.TemporaryDirectory() as tmp:
            pdir = pathlib.Path(tmp) / "plugins"
            dest = pdir / "existing"
            dest.mkdir(parents=True)
            (dest / "setup.py").write_text("OLD = True\n", encoding="utf-8")

            orig_rename = pathlib.Path.rename

            def flaky_rename(self_path, target):
                if ".staging-" in self_path.name:
                    raise PermissionError("antivirus lock")
                return orig_rename(self_path, target)

            with patch.object(webui, "PLUGIN_DIR", pdir), \
                 patch.object(pathlib.Path, "rename", flaky_rename):
                with self.assertRaises(PermissionError):
                    webui._extract_plugin_zip_safely(raw, dest)
            self.assertTrue(dest.is_dir())
            self.assertEqual((dest / "setup.py").read_text(encoding="utf-8"), "OLD = True\n")

    def test_api_send_accepts_full_3mb_base64_image_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps({"WebUI": {"access_token": "tok-3mb", "host": "127.0.0.1", "port": 0}}),
                encoding="utf-8",
            )
            received = {}

            def fake_send(payload):
                received["len"] = len(payload["message"][0]["data"]["file"])
                return {"ok": True, "message": "ok", "data": {}, "status": 200}

            with patch.object(webui, "BASE_DIR", pathlib.Path(tmp)), \
                 patch.object(webui, "CONFIG_PATH", cfg_path), \
                 patch.object(webui, "_qq_send_callback", fake_send):
                server = webui._WebUIServer(("127.0.0.1", 0), webui.WebUIHandler)
                port = server.server_address[1]
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    raw_3mb = b"\x89PNG" + b"\x00" * (3 * 1024 * 1024 - 4)
                    b64 = base64.b64encode(raw_3mb).decode("ascii")
                    body = json.dumps({
                        "group_id": 123456,
                        "message": [{"type": "image", "data": {"file": f"base64://{b64}"}}],
                    }).encode("utf-8")
                    self.assertGreater(len(body), 4 * 1024 * 1024)
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/send",
                        data=body,
                        headers={"Content-Type": "application/json", "X-WebUI-Token": "tok-3mb"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        self.assertEqual(resp.status, 200)
                    self.assertEqual(received["len"], len(b64) + len("base64://"))
                finally:
                    server.shutdown()
                    server.server_close()


class TestPluginsFixes(unittest.IsolatedAsyncioTestCase):
    def test_image_search_does_not_block_normal_words_with_h(self):
        mod = _load_module("img_search_v432", "plugins/image_search/setup.py", {"XCBOT_VERSION": "v4.3.2"})
        for ok_word in ("genshin", "honkai", "touhou", "white hair", "nahida", "beach"):
            blocked = any(k in ok_word.lower() for k in mod.SENSITIVE_KEYWORDS)
            self.assertFalse(blocked, msg=f"{ok_word!r} should not be blocked")
        self.assertTrue(any(k in "hentai" for k in mod.SENSITIVE_KEYWORDS))
        # yuanxiapi 条目应声明 search_param 以便 SEARCH_MAPPING 生效
        yuanxi = [a for a in mod.SEARCH_APIS if "yuanxiapi" in a["url"]]
        self.assertTrue(all(a.get("search_param") == "type" for a in yuanxi))
        self.assertEqual(mod.TYPE_LABEL_MAP.get("fengjing"), "风景")

    async def test_image_search_dynamic_type_label_matches_switched_category(self):
        mod = _load_module("img_search_v432_label", "plugins/image_search/setup.py", {"XCBOT_VERSION": "v4.3.2"})
        calls = []

        class FakeResp:
            def __init__(self, status, payload):
                self.status = status
                self._payload = payload

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def json(self, content_type=None):
                return self._payload

        class FakeSession:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def get(self, url, params=None, headers=None):
                calls.append((url, dict(params or {})))
                if "lolicon" in url:
                    return FakeResp(200, {"data": []})
                return FakeResp(200, {"imgurl": "https://img.example/scenery.jpg"})

        with patch.object(mod.aiohttp, "ClientSession", FakeSession):
            ok, url, info = await mod._search_image("风景", lambda x: x, None)
        self.assertTrue(ok)
        self.assertEqual(url, "https://img.example/scenery.jpg")
        self.assertEqual(info, "来自 风景 API")
        self.assertEqual(calls[1][1].get("type"), "fengjing")

    async def test_simple_like_checks_onebot_receipt_on_failure(self):
        mod = _load_module("simple_like_v432", "plugins/simple_like/setup.py")
        with tempfile.TemporaryDirectory() as tmp:
            mod._STATS_FILE = str(pathlib.Path(tmp) / "stats.json")
            replies = []

            class FakeActions:
                def __init__(self):
                    self.custom = self

                async def send_like(self, **kw):
                    return "echo-like-1"

                async def send(self, **kw):
                    replies.append(kw["message"][0].text)

            class FakeReports:
                def get(self, echo, timeout=5.0):
                    return {"status": "failed", "retcode": 1200, "wording": "今日点赞已达上限"}

            manager = types.SimpleNamespace(
                Message=lambda *segs: list(segs),
                reports=FakeReports(),
            )
            segments = types.SimpleNamespace(Text=lambda t: types.SimpleNamespace(text=t))
            event = types.SimpleNamespace(user_id=99999, message=[types.SimpleNamespace(text="赞我")])
            ok = await mod.on_message(event, FakeActions(), manager, segments, user_message="赞我", is_group=False)
            self.assertTrue(ok)
            self.assertEqual(replies, ["今天已经点过赞了，请明天再来吧~"])


class TestQuoteAndMainFixes(unittest.IsolatedAsyncioTestCase):
    def _load_quote_module(self):
        import sys
        fake_segments = types.ModuleType("Hyper.Segments")
        fake_segments.Reply = type("Reply", (), {"__init__": lambda self, id: setattr(self, "id", id)})
        fake_segments.Image = type("Image", (), {"__init__": lambda self, file: setattr(self, "file", file)})
        fake_events = types.ModuleType("Hyper.Events")
        fake_events.gen_message = lambda obj: str(obj.get("message", ""))
        fake_hyper = types.ModuleType("Hyper")
        fake_hyper.Segments = fake_segments
        fake_hyper.Events = fake_events
        with patch.dict(sys.modules, {
            "Hyper": fake_hyper,
            "Hyper.Segments": fake_segments,
            "Hyper.Events": fake_events,
        }):
            return _load_module("Quote_v432_test", "Quote.py")

    async def test_quote_blocks_redirect_to_loopback(self):
        Quote = self._load_quote_module()

        class FakeResp:
            status_code = 302
            headers = {"location": "http://127.0.0.1:7891/api/config"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        captured = []

        class FakeClient:
            def __init__(self, **kw):
                self.kw = kw

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, method, url, **kw):
                captured.append((url, kw))
                return FakeResp()

        def fake_getaddrinfo(host, port, *a, **kw):
            if host == "127.0.0.1":
                return [(2, 1, 6, "", ("127.0.0.1", 0))]
            return [(2, 1, 6, "", ("93.184.216.34", 0))]

        with patch("socket.getaddrinfo", side_effect=fake_getaddrinfo), \
             patch.object(Quote.httpx, "AsyncClient", FakeClient):
            with self.assertRaises(ValueError) as ctx:
                await Quote.fetch_image_bytes("https://example.com/a.png")
            self.assertIn("内网", str(ctx.exception))
        # 验证请求已固定到首次解析出的公网 IP，且带正确 Host 与 SNI（防 DNS 重绑定）
        self.assertEqual(captured[0][0], "https://93.184.216.34/a.png")
        self.assertEqual(captured[0][1]["headers"]["Host"], "example.com")
        self.assertEqual(captured[0][1]["extensions"]["sni_hostname"], "example.com")

    async def test_quote_handle_uses_valid_file_uri_and_reuses_msg_content(self):
        Quote = self._load_quote_module()
        get_msg_mock = AsyncMock()
        actions = types.SimpleNamespace(get_msg=get_msg_mock)
        reply_seg = Quote.Segments.Reply("1001")
        pre_fetched = types.SimpleNamespace(data={
            "sender": {"user_id": 12345, "nickname": "Alice"},
            "message": "hello\r\nworld",
        })
        with tempfile.TemporaryDirectory() as tmp:
            Quote.TEMP_DIR = tmp
            with patch.object(Quote, "get_image", new=AsyncMock()):
                img_seg = await Quote.handle([reply_seg], actions, msg_content=pre_fetched)
            get_msg_mock.assert_not_awaited()
            self.assertTrue(img_seg.file.startswith("file:///"), f"invalid URI: {img_seg.file!r}")
            self.assertNotIn("\\", img_seg.file)

    def test_http_base64_image_source_preserves_padding(self):
        env = {
            "re": __import__("re"),
            "base64": base64,
            "QQHttpSendError": type("QQHttpSendError", (Exception,), {
                "__init__": lambda self, code, message, status=400: setattr(self, "code", code)
            }),
            "_validate_http_url": lambda raw, field: raw,
        }
        _exec_main_defs(env, "_validate_image_source")
        # "abc!" -> "YWJjIQ=="，去掉末尾 == 后仍应补齐回传
        unpadded = base64.b64encode(b"abc!").decode("ascii").rstrip("=")
        out = env["_validate_image_source"](f"base64://{unpadded}")
        self.assertEqual(out, "base64://YWJjIQ==")

    def test_restart_commands_call_save_state_before_restart(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        # 私聊和群聊两处 /重启 都必须先调 save_state_before_restart 再调 Listener.restart()
        for marker in ('save_restart_state("private"', 'save_restart_state("group"'):
            idx = src.index(marker)
            snippet = src[idx:idx + 400]
            self.assertIn("save_state_before_restart(", snippet)
            self.assertLess(snippet.index("save_state_before_restart("), snippet.index("Listener.restart()"))

    def test_help_helpers_multi_prefix_and_no_emoji(self):
        env = {
            "reminder": "/",
            "command_prefixes": ["/"],
            "plugins_help": "\n       /天气 [城市] —— 查询天气（插件）",
            "render_plugin_help": lambda text: text,
            "is_feature_enabled": lambda name, default=True: True,
        }
        _exec_main_defs(env, "_format_help_prefix_line", "_build_admin_help_section", "build_plugins_help_section")
        self.assertEqual(env["_format_help_prefix_line"](), "")
        env["command_prefixes"] = ["/", "!", "#"]
        self.assertEqual(env["_format_help_prefix_line"](), "可用前缀：/  !  #")
        admin_sec = env["_build_admin_help_section"]()
        self.assertIn("【管理命令】", admin_sec)
        self.assertIn("/感知 · /重启", admin_sec)
        plugin_sec = env["build_plugins_help_section"]()
        self.assertIn("【插件命令】", plugin_sec)
        self.assertNotIn("🔌", plugin_sec)


if __name__ == "__main__":
    unittest.main()
