"""命令前缀、旧总结命令、群成员昵称真@（含跨分段快照与上限）与追踪来源回归。"""
import ast
import asyncio
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TREE = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))


class Text:
    def __init__(self, text):
        self.text = text


class At:
    def __init__(self, qq):
        self.qq = str(qq)


class Reply:
    def __init__(self, mid):
        self.mid = mid


class FakeMessage:
    def __init__(self, *segments):
        self.segments = list(segments)


def runtime_env():
    names = {
        "normalize_command_prefixes",
        "match_command_prefix_text",
        "canonicalize_command_prefix",
        "prefixed_command_text",
        "is_summary_command_order",
        "_fetch_group_member_mention_index",
        "build_group_reply_segments",
    }
    nodes = [
        node for node in TREE.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]
    env = {
        "reminder": "/",
        "command_prefixes": ["/", "//", "!"],
        "GROUP_REPLY_MAX_REAL_AT": 5,
        "re": re,
        "Segments": SimpleNamespace(Text=Text, At=At, Reply=Reply),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / "main.py"), "exec"), env)
    return env


class PrefixAndSummaryTests(unittest.TestCase):
    def test_normalizes_prefixes_explicit_empty_and_matches_longest(self):
        env = runtime_env()
        self.assertEqual(env["normalize_command_prefixes"](["/", "//", "/", "", 4]), ["/", "//"])
        self.assertEqual(env["normalize_command_prefixes"]("!"), ["!"])
        # Explicit empty list or empty string must NOT silently fall back to ["/"]
        self.assertEqual(env["normalize_command_prefixes"]([]), [])
        self.assertEqual(env["normalize_command_prefixes"](""), [])
        self.assertEqual(env["match_command_prefix_text"]("//help"), ("//", "help"))
        self.assertEqual(env["prefixed_command_text"]("!reset"), "reset")
        self.assertIsNone(env["prefixed_command_text"]("help"))
        self.assertEqual(env["canonicalize_command_prefix"]("!help"), "/help")

        # Empty command_prefixes disables prefix matching without falling back to "/"
        env["command_prefixes"] = []
        env["reminder"] = ""
        self.assertIsNone(env["match_command_prefix_text"]("/help"))
        self.assertIsNone(env["prefixed_command_text"]("/reset"))
        self.assertEqual(env["canonicalize_command_prefix"]("/help"), "/help")

    def test_legacy_and_multi_prefix_summary_command_entry(self):
        env = runtime_env()
        env["command_prefixes"] = ["/", "!", "#"]
        env["reminder"] = "/"
        for raw, expected_n in (
            ("/总结以上10条消息", 10),
            ("/总结 10", 10),
            ("!总结以上25条消息", 25),
            ("#总结 5", 5),
        ):
            order = env["prefixed_command_text"](raw)
            self.assertIsNotNone(order, raw)
            self.assertTrue(env["is_summary_command_order"](order), raw)
            nums = re.findall(r"\d+", order[len("总结"):])
            self.assertEqual(int(nums[0]), expected_n, raw)

        # Bare `/总结` enters summary branch (so it emits usage hint)
        bare = env["prefixed_command_text"]("/总结")
        self.assertTrue(env["is_summary_command_order"](bare))
        self.assertEqual(re.findall(r"\d+", bare[len("总结"):]), [])

        # Non-summary prefixed messages and unprefixed chat must NOT trigger
        self.assertFalse(env["is_summary_command_order"](env["prefixed_command_text"]("/看看20群的总结")))
        self.assertIsNone(env["prefixed_command_text"]("总结以上10条消息"))
        self.assertIsNone(env["prefixed_command_text"]("帮我总结一下"))

    def test_config_migration_preserves_legacy_reminder_and_explicit_empty_prefixes(self):
        from config_migrate import ensure_config_up_to_date

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                json.dumps({"config_version": 2, "Others": {"reminder": "!"}}),
                encoding="utf-8",
            )
            ensure_config_up_to_date(str(cfg_path), backup_dir=str(Path(tmp) / "bak"))
            migrated = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(migrated["Others"]["command_prefixes"], ["!"])
            self.assertEqual(migrated["Others"]["reminder"], "!")

            # Explicit empty command_prefixes stays empty across migration
            cfg_empty = Path(tmp) / "config_empty.json"
            cfg_empty.write_text(
                json.dumps({"config_version": 3, "Others": {"command_prefixes": [], "reminder": ""}}),
                encoding="utf-8",
            )
            ensure_config_up_to_date(str(cfg_empty), backup_dir=str(Path(tmp) / "bak"))
            migrated_empty = json.loads(cfg_empty.read_text(encoding="utf-8"))
            self.assertEqual(migrated_empty["Others"]["command_prefixes"], [])
            self.assertEqual(migrated_empty["Others"]["reminder"], "")


class MentionTests(unittest.TestCase):
    def _make_actions(self, members):
        calls = {"count": 0}

        class Ret:
            @staticmethod
            def fetch(value):
                return SimpleNamespace(data=SimpleNamespace(raw=value))

        async def get_group_member_list(**kw):
            calls["count"] += 1
            return members

        actions = SimpleNamespace(custom=SimpleNamespace(get_group_member_list=get_group_member_list))
        return actions, Ret, calls

    def test_group_mentions_support_punctuation_group_cards_longest_prefix_and_code_safety(self):
        env = runtime_env()
        members = [
            {"user_id": 11, "card": "小明", "nickname": "小明"},
            {"user_id": 12, "card": "小明同学", "nickname": "小明同学"},
            {"user_id": 22, "card": "张三 (群主)", "nickname": "张三"},
            {"user_id": 33, "card": "小埋~", "nickname": "小埋"},
            {"user_id": 44, "card": "Dup", "nickname": "C"},
            {"user_id": 55, "card": "Other", "nickname": "Dup"},
            {"user_id": 66, "card": "小明大王", "nickname": "X"},
            {"user_id": 67, "card": "小明大王", "nickname": "Y"},
            {"user_id": 77, "card": "Bob", "nickname": "Bob"},
        ]
        actions, Ret, _ = self._make_actions(members)
        env["Manager"] = SimpleNamespace(Ret=Ret)

        # Punctuation, group card with spaces/parens, tilde, Chinese comma, longest match
        result = asyncio.run(
            env["build_group_reply_segments"](
                actions,
                999,
                "问问 @小明. 以及 @张三 (群主)，还有 @小埋~ 和 @小明同学！",
            )
        )
        self.assertEqual(
            [(type(s).__name__, getattr(s, "text", getattr(s, "qq", None))) for s in result],
            [
                ("Text", "问问 "),
                ("At", "11"),
                ("Text", ". 以及 "),
                ("At", "22"),
                ("Text", "，还有 "),
                ("At", "33"),
                ("Text", " 和 "),
                ("At", "12"),
                ("Text", "！"),
            ],
        )

        # Ambiguous longer prefix `@小明大王` must NOT fall back to shorter `@小明`!
        # Also test email `x@Bob`, unknown `@Unknown`, code span `` `@小明` ``, numeric `@11`, mid-word `@小明你好`
        result2 = asyncio.run(
            env["build_group_reply_segments"](
                actions,
                999,
                "@小明大王 @Dup @Unknown x@Bob `@小明` @11 @小明你好",
            )
        )
        self.assertEqual(
            [(type(s).__name__, getattr(s, "text", getattr(s, "qq", None))) for s in result2],
            [("Text", "@小明大王 @Dup @Unknown x@Bob `@小明` @11 @小明你好")],
        )

    def test_reply_level_snapshot_fetches_once_and_enforces_cross_segment_cap(self):
        env = runtime_env()
        members = [{"user_id": i, "card": f"M{i}", "nickname": f"M{i}"} for i in range(1, 9)]
        actions, Ret, calls = self._make_actions(members)
        env["Manager"] = SimpleNamespace(Ret=Ret)

        async def run():
            snapshot = await env["_fetch_group_member_mention_index"](actions, 999)
            state = {"count": 0}
            seg1 = await env["build_group_reply_segments"](
                actions, 999, "@M1 @M2 @M3", member_index=snapshot, max_mentions=5, mention_state=state
            )
            seg2 = await env["build_group_reply_segments"](
                actions, 999, "@M4 @M5 @M6 @M7", member_index=snapshot, max_mentions=5, mention_state=state
            )
            return seg1, seg2, state["count"]

        seg1, seg2, count = asyncio.run(run())
        self.assertEqual(calls["count"], 1)
        self.assertEqual(count, 5)
        at_ids_1 = [s.qq for s in seg1 if isinstance(s, At)]
        at_ids_2 = [s.qq for s in seg2 if isinstance(s, At)]
        self.assertEqual(at_ids_1, ["1", "2", "3"])
        self.assertEqual(at_ids_2, ["4", "5"])
        # Excess mentions stay plain text
        trailing = "".join(s.text for s in seg2 if isinstance(s, Text))
        self.assertIn("@M6 @M7", trailing)

    def test_member_lookup_failure_leaves_text_unchanged(self):
        env = runtime_env()

        async def fail(**kwargs):
            raise RuntimeError("offline")

        result = asyncio.run(
            env["build_group_reply_segments"](
                SimpleNamespace(custom=SimpleNamespace(get_group_member_list=fail)), 1, "@Alice"
            )
        )
        self.assertEqual([(type(s).__name__, s.text) for s in result], [("Text", "@Alice")])


class TraceSourceTests(unittest.TestCase):
    def test_trace_store_never_guesses_source_from_context_type(self):
        from bot.trace_store import TraceStore

        with tempfile.TemporaryDirectory() as tmp:
            store = TraceStore(Path(tmp) / "trace.json")
            self.assertEqual(store._sanitize_record({"context_type": "group"})["source"], "")
            self.assertEqual(store._sanitize_record({"context_type": "private"})["source"], "")
            self.assertEqual(store._sanitize_record({"context_type": "webui"})["source"], "")
            self.assertEqual(
                store._sanitize_record({"context_type": "group", "source": "user_conversation"})["source"],
                "user_conversation",
            )
            self.assertEqual(
                store._sanitize_record({"context_type": "webui", "source": "user_conversation"})["source"],
                "user_conversation",
            )
            self.assertEqual(
                store._sanitize_record({"context_type": "group", "source": "proactive"})["source"],
                "proactive",
            )

    def test_main_user_conversation_trace_writes_explicit_source(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        # Both success and failure trace writes in EnhancedLimitedDeepSeekContext explicitly pass source
        self.assertGreaterEqual(source.count('"source": str(agent_meta.get("trace_source") or "user_conversation")'), 2)


if __name__ == "__main__":
    unittest.main()
