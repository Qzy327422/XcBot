# -*- coding: utf-8 -*-
"""定时提醒与主动发言上下文隔离、去重、昵称保护及时间戳回归测试。"""
from __future__ import annotations

import ast
import asyncio
import copy
import datetime
import pathlib
import re
import tempfile
import threading
import time
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAIN_PATH = ROOT / "main.py"
MAIN_TREE = ast.parse(MAIN_PATH.read_text(encoding="utf-8"), filename=str(MAIN_PATH))

from bot import agent as bot_agent
from bot import agent_tasks
from bot.agent_context import AgentTurnContext
from bot.rounds import extract_agent_trail, fix_messages, split_into_rounds


def _exec_main(env: dict, *names: str) -> dict:
    wanted = set(names)
    nodes = [
        n for n in MAIN_TREE.body
        if (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name in wanted)
        or (isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in wanted for t in n.targets
        ))
    ]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(MAIN_PATH), "exec"), env)
    return env


class TestScheduledReminderAndHistory(unittest.IsolatedAsyncioTestCase):
    async def test_scheduled_reminder_uses_trigger_tag_and_stores_assistant_only_with_ts(self):
        import bot.agent_stream as _agent_stream_mod

        seen_payloads = []

        async def fake_req_completion(client, kwargs, timeout=None, stream_callback=None, reasoning_callback=None, abort=None):
            seen_payloads.append(copy.deepcopy(kwargs))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="晚安，早点睡呀", tool_calls=None))],
                usage=SimpleNamespace(total_tokens=15, prompt_tokens=10, completion_tokens=5),
            )

        class _BaseCtx:
            def __init__(self, system_prompt="", *args, **kwargs):
                self.system_prompt = system_prompt
                self.history = [
                    {"role": "user", "content": "【喵酱喵～】说：今晚帮我提醒晚安", "ts": 1735400000.0},
                    {"role": "assistant", "content": "好呀，到点叫你", "ts": 1735400005.0},
                ]
                self.max_rounds = 10
                self.max_context_tokens = 0
                self._history_lock = threading.Lock()
                self.total_tokens = 0
                self.total_calls = 0
                self.auto_compress_enabled = False
                self.compressor = None
                self.session_id = "private_10001"
                self.context_type = "private"
                self.chat_id = "10001"
                self.user_display_name = "喵酱喵～"

            def _clean_content(self, c):
                return str(c or "")

            def _get_client(self, *a, **kw):
                return object()

            def _enforce_message_limit(self):
                pass

            def get_message_count(self):
                return len(self.history)

        base_node = next(n for n in MAIN_TREE.body if isinstance(n, ast.ClassDef) and n.name == "LimitedDeepSeekContext")
        build_msg_node = copy.deepcopy(next(
            n for n in base_node.body if isinstance(n, ast.FunctionDef) and n.name == "_build_messages"
        ))
        extract_text_node = copy.deepcopy(next(
            n for n in base_node.body if isinstance(n, ast.FunctionDef) and n.name == "_extract_text_from_message"
        ))

        async def _acquire_lock(lock, timeout=None):
            lock.acquire()
            return True

        async def _fake_prepare_turn_images(ctx_s, msg, supports_mm, direct=False):
            return str(msg.get("text", "")), [], [], (0, 0, 0)

        class _FakeKM:
            def get_attempt_count(self):
                return 1

            def get_next_for_request(self, **kw):
                return ("https://mock/v1", "KEY-1", "mock-m", False, 10, "mock-m", "", {})

            def make_attempt_identity(self, *a):
                return a

            def mark_success(self, *a, **kw):
                pass

        env = {
            "asyncio": asyncio,
            "datetime": datetime,
            "threading": threading,
            "re": re,
            "time": time,
            "copy": copy,
            "ContextCompressor": object,
            "LimitedDeepSeekContext": _BaseCtx,
            "_normal_ai_state": lambda: None,
            "key_manager": _FakeKM(),
            "is_agent_enabled_for": lambda is_grp, cid: True,
            "get_agent_settings": lambda: bot_agent.AgentSettings(enabled=True, max_rounds=3, retry_attempts=1, show_time=True),
            "build_agent_context": lambda **kw: bot_agent.AgentContext(user_id="10001", is_group=False, user_level="user", extra={}),
            "_agent_fs_tools": SimpleNamespace(primary_root=lambda ctx: "."),
            "AGENT_REGISTRY": bot_agent.REGISTRY,
            "is_trace_recording": lambda: False,
            "AgentTurnContext": AgentTurnContext,
            "extract_agent_trail": extract_agent_trail,
            "fix_messages": fix_messages,
            "split_into_rounds": split_into_rounds,
            "get_runtime_setting": lambda *a, **kw: {},
            "get_runtime_others": lambda: {},
            "normalize_bool_config": lambda v, default=False: bool(v),
            "get_multimodal_image_mode": lambda: "relay",
            "get_configured_multimodal_model": lambda: "",
            "_prepare_history_turn_images": _fake_prepare_turn_images,
            "_merge_extra_user_suffix": lambda a, b: a + ("\n\n" + b if b else ""),
            "_role_life_apply_to_context": lambda ctx, msg: "",
            "_follow_ups_context_suffix": lambda ctx: "",
            "user_cfg": {"auto_compress_after_messages": 40},
            "clamp_compression_trigger_rounds": lambda a, b: a,
            "log_api_request": lambda *a, **kw: None,
            "log_api_success": lambda *a, **kw: None,
            "log_api_failure": lambda *a, **kw: None,
            "add_token_usage": lambda *a, **kw: None,
            "split_reasoning_output": lambda msg: (msg.content, ""),
            "_extract_tool_calls": lambda msg: msg.tool_calls,
            "tool_call_names": lambda calls: [],
            "check_final_reply_for_failover": lambda text: None,
            "filter_sensitive_content": lambda s: str(s or ""),
            "_history_user_message": lambda ctx, content, refs, msgs: {"role": "user", "content": content},
            "_format_exc_text": lambda e: str(e),
            "acquire_history_lock": _acquire_lock,
            "_HISTORY_LOCK_TIMEOUT": 5.0,
            "AGENT_ABORTS": SimpleNamespace(begin=lambda sid: None, end=lambda sid: None),
            "ReplySuppressed": type("ReplySuppressed", (Exception,), {}),
            "traceback": __import__("traceback"),
            "ReplyKeywordFailure": ValueError,
            "AgentContext": bot_agent.AgentContext,
            "run_tool_loop": bot_agent.run_tool_loop,
            "_run_tool_loop": bot_agent.run_tool_loop,
            "_memory_author_visible": lambda m: True,
            "build_llm_system_prompt": lambda s: s,
            "print": lambda *a, **kw: None,
        }
        _exec_main(env, "_xml_attr", "_compose_llm_user_prompt", "build_llm_user_message",
                   "build_openai_message_content", "EnhancedLimitedDeepSeekContext")
        helper_env = dict(env)
        exec(compile(ast.Module(body=[build_msg_node, extract_text_node], type_ignores=[]), str(MAIN_PATH), "exec"), helper_env)
        _BaseCtx._build_messages = helper_env["_build_messages"]
        _BaseCtx._extract_text_from_message = helper_env["_extract_text_from_message"]

        ctx_obj = env["EnhancedLimitedDeepSeekContext"](
            system_prompt="你是猫娘", session_id="private_10001", context_type="private", chat_id="10001"
        )
        ctx_obj._save_memory = lambda: True
        ctx_obj._prune_history_images = lambda: None

        orig_fn = _agent_stream_mod.request_chat_completion
        _agent_stream_mod.request_chat_completion = fake_req_completion
        try:
            reply, *_ = await ctx_obj.agen_content(
                "现在到了你之前答应用户的提醒时间，提醒内容：晚安",
                agent_meta={
                    "user_id": "10001",
                    "trace_source": "system_reminder",
                    "trace_stage": "scheduled_task",
                    "system_trigger_tag": "scheduled_reminder",
                    "history_mode": "assistant_only",
                    "disable_tools": True,
                },
            )
            self.assertEqual(reply, "晚安，早点睡呀")

            # 1) 不应开放 tools；触发指令在 <scheduled_reminder> 内且不在 <user_message> 内
            first_req = seen_payloads[-1]
            self.assertNotIn("tools", first_req)
            last_prompt = first_req["messages"][-1]["content"]
            self.assertIn("<scheduled_reminder ", last_prompt)
            self.assertIn("<current_time>", last_prompt)
            self.assertNotIn("<user_message", last_prompt)

            # 2) history 只增加了一条 assistant 记录（带 ts），绝不写入伪造 user 系统提示
            self.assertEqual(len(ctx_obj.history), 3)
            self.assertEqual(ctx_obj.history[-1]["role"], "assistant")
            self.assertEqual(ctx_obj.history[-1]["content"], "晚安，早点睡呀")
            self.assertGreater(ctx_obj.history[-1]["ts"], 0)
            self.assertEqual(ctx_obj.history[-1]["source"], "scheduled_task")
            self.assertEqual([m["role"] for m in ctx_obj.history], ["user", "assistant", "assistant"])

            # 3) 下一轮正常对话时，_build_messages 自动合并连续 assistant 并带上时间戳，不修改原始 history
            before_hist = copy.deepcopy(ctx_obj.history)
            rebuilt = ctx_obj._build_messages("【喵酱喵～】说：早安")
            self.assertEqual(ctx_obj.history, before_hist)
            self.assertEqual([m["role"] for m in rebuilt], ["system", "user", "assistant", "user"])
            self.assertRegex(rebuilt[1]["content"], r"^\[\d{2}-\d{2} \d{2}:\d{2}\] 【喵酱喵～】说：今晚帮我提醒晚安$")
            self.assertIn("好呀，到点叫你", rebuilt[2]["content"])
            self.assertIn("晚安，早点睡呀", rebuilt[2]["content"])
            self.assertRegex(rebuilt[2]["content"], r"\[\d{2}-\d{2} \d{2}:\d{2}\] 晚安，早点睡呀")
        finally:
            _agent_stream_mod.request_chat_completion = orig_fn

    async def test_notifier_skips_llm_when_offline_and_reconciles_on_send_failure(self):
        env = {
            "asyncio": asyncio,
            "random": __import__("random"),
            "_qq_actions_lock": threading.Lock(),
            "_current_qq_actions": None,
            "build_final_send_parts": lambda s: [p for p in str(s).split("<split>") if p],
            "Manager": SimpleNamespace(Message=lambda *parts: list(parts)),
            "Segments": SimpleNamespace(Text=lambda t: t, At=lambda qq: f"@{qq}"),
            "print": lambda *a, **kw: None,
        }
        _exec_main(env, "_agent_task_notifier", "_reconcile_partial_send_history")

        ctx = SimpleNamespace(
            history=[],
            _history_lock=threading.Lock(),
            _last_assistant_entry=None,
            _save_memory=lambda: True,
            agen_content=AsyncMock(return_value=("晚安", 0, 0, 0)),
        )
        env["cmc"] = SimpleNamespace(get_context=lambda *args: ctx)

        # QQ 未连接时直接返回 False，不调用 LLM
        ok = await env["_agent_task_notifier"]({"id": "t1", "is_group": False, "user_id": "2", "content": "睡觉"})
        self.assertFalse(ok)
        ctx.agen_content.assert_not_awaited()

        # QQ 已连接但发送失败：回滚未送达历史并返回 False 供重试
        async def fake_gen(prompt, agent_meta=None):
            entry = {"role": "assistant", "content": "第一段<split>第二段", "ts": time.time()}
            ctx.history.append(entry)
            ctx._last_assistant_entry = entry
            return "第一段<split>第二段", 0, 0, 0

        ctx.agen_content = AsyncMock(side_effect=fake_gen)
        env["_current_qq_actions"] = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("network down")))
        ok2 = await env["_agent_task_notifier"]({"id": "t2", "is_group": False, "user_id": "2", "content": "睡觉"})
        self.assertFalse(ok2)
        self.assertEqual(ctx.history, [])

        # 部分发送成功（第 1 段成功、第 2 段失败）：保留第 1 段历史且返回 True 不重复发首段
        send_calls = []

        async def partial_send(**kw):
            send_calls.append(kw)
            if len(send_calls) == 2:
                raise RuntimeError("second segment failed")
            return {"status": "ok", "retcode": 0}

        env["_current_qq_actions"] = SimpleNamespace(send=partial_send)
        ok3 = await env["_agent_task_notifier"]({"id": "t3", "is_group": False, "user_id": "2", "content": "睡觉"})
        self.assertTrue(ok3)
        self.assertEqual(len(ctx.history), 1)
        self.assertEqual(ctx.history[0]["content"], "第一段")

    def test_add_task_deduplicates_same_time_and_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = str(pathlib.Path(tmp) / "tasks.json")
            agent_tasks.bind(store, None)
            ctx = SimpleNamespace(is_group=False, group_id="", user_id="12345")
            first = agent_tasks.add_task(ctx, content="提醒晚安", when="00:30", repeat="daily")
            second = agent_tasks.add_task(ctx, content="提醒晚安", when="00:30", repeat="daily")
            self.assertIn("已创建定时任务", first)
            self.assertIn("未重复创建", second)
            self.assertEqual(len(agent_tasks._tasks), 1)

    def test_get_context_preserves_real_nickname_against_placeholders(self):
        cls_node = next(n for n in MAIN_TREE.body if isinstance(n, ast.ClassDef) and n.name == "EnhancedContextManager")
        get_ctx_node = copy.deepcopy(next(
            n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == "get_context"
        ))

        class _FakeCtx:
            def __init__(self, system_prompt, **kw):
                self.system_prompt = system_prompt
                self.user_display_name = kw.get("user_display_name", "")
                self._history_lock = threading.Lock()

            def _enforce_message_limit(self):
                pass

        from collections import OrderedDict
        env = {
            "EnhancedLimitedDeepSeekContext": _FakeCtx,
            "traceback": __import__("traceback"),
        }
        exec(compile(ast.Module(body=[get_ctx_node], type_ignores=[]), str(MAIN_PATH), "exec"), env)

        mgr = SimpleNamespace(
            _manager_lock=threading.Lock(),
            private_chats=OrderedDict(),
            groups=OrderedDict(),
            MAX_PRIVATE=100,
            MAX_GROUPS=100,
            compressor=None,
            _get_system_prompt=lambda name, kind: f"{kind}:{name}",
            _evict=lambda *a, **kw: None,
        )
        c1 = env["get_context"](mgr, 999, 999, "喵酱喵～")
        self.assertEqual(c1.user_display_name, "喵酱喵～")
        # 定时提醒传 None / "定时提醒" 或主动回复传 "用户999" 都不应覆盖真实昵称
        self.assertIs(env["get_context"](mgr, 999, 999, None), c1)
        self.assertEqual(c1.user_display_name, "喵酱喵～")
        self.assertIs(env["get_context"](mgr, 999, 999, "定时提醒"), c1)
        self.assertEqual(c1.user_display_name, "喵酱喵～")
        self.assertIs(env["get_context"](mgr, 999, 999, "用户999"), c1)
        self.assertEqual(c1.user_display_name, "喵酱喵～")
        # 真实改名仍可正常刷新
        self.assertIs(env["get_context"](mgr, 999, 999, "新昵称"), c1)
        self.assertEqual(c1.user_display_name, "新昵称")


if __name__ == "__main__":
    unittest.main()
