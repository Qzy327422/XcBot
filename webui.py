# -*- coding: utf-8 -*-
"""XcBot lightweight WebUI.

只使用 Python 标准库，避免给机器人增加额外依赖。提供：
- config.json / 插件配置的读取与保存
- 运行状态、启动参数、环境信息
- stdout/stderr 实时日志缓冲与最近日志文件读取
"""

from __future__ import annotations

import copy
import math
import hashlib
import hmac
import ipaddress
import html
import io
import json
import os
import platform
import base64
import shutil
import subprocess
import sys
import atexit
import tempfile
import threading
import time
import traceback
import weakref
import urllib.parse
import urllib.request
import urllib.error
import uuid
import zipfile
import re
import gc
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from bot import knowledge_base as _knowledge_base


BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / "data" / "webui"

def _log_file(date: Optional[str] = None) -> Path:
    """返回业务日（凌晨 4 点切换，或指定日期）的日志文件路径。"""
    d = date or (datetime.now() - timedelta(hours=4)).strftime("%Y-%m-%d")
    return LOG_DIR / f"runtime-{d}.log"

# ponytail: 保留 LOG_FILE 供旧引用（路径仅用于展示，实际写入用 _log_file()）
LOG_FILE = LOG_DIR / "runtime.log"
BOT_ICON_PATH = BASE_DIR / "assets" / "icon.jpg"
# 用于在线检查/拉取更新的 GitHub 仓库（owner/repo），可在 config.json 的 Others.github_repo 中覆盖。
GITHUB_REPO = os.environ.get("XCBOT_GITHUB_REPO", "Qzy327422/XcBot")
# 插件商店仓库（owner/repo），存放 registry.json 与 plugins/ 目录
PLUGIN_STORE_REPO = os.environ.get("XCBOT_PLUGIN_STORE_REPO", "Qzy327422/XcBot-Plugins")
PLUGIN_DIR = BASE_DIR / "plugins"
LEGACY_CONFIG_PATHS = [
    BASE_DIR / "Manage_User.ini",
    BASE_DIR / "Super_User.ini",
    BASE_DIR / "blacklist.sr",
    BASE_DIR / "plugins" / "split_reply_quote.json",
]

_server: Optional[ThreadingHTTPServer] = None
_server_thread: Optional[threading.Thread] = None
_STATIC_ASSET_CONTENT: Dict[str, str] = {}
_started_at = time.time()
# 实时日志页需要覆盖足够长的排障窗口。这里只保存轻量行对象；完整日志仍按天落盘。
_log_buffer = deque(maxlen=3000)
_log_lock = threading.RLock()
# TeeStream 拼半行用的锁。stdout / stderr 共用一把，两个流之间也不会互相插队。
_tee_lock = threading.RLock()
_capture_installed = False
_capture_stdout = None
_capture_stderr = None
_config_saved_callback = None
_pre_restart_callback = None  # 由外部注册：自动更新重启前保存状态、释放资源等
_qq_send_callback = None  # 由 main.py 注册：通过当前 OneBot / Hyper 连接发送 QQ 消息
_debug_self_message_callback = None  # 由 main.py 注册：给机器人自己发调试私聊消息
_chatroom_agent_callback = None  # 由 main.py 注册：复用统一 Agent / 上下文 / 追踪链路
_chatroom_stop_callback = None  # 由 main.py 注册：中断聊天室 Agent 循环
_chatroom_split_callback = None  # 由 main.py 注册：按 QQ 分段设置把回复拆成多段
_chatroom_filter_callback = None  # 由 main.py 注册：回复过滤关键词命中检测（返回命中的关键词或 ""）
_webui_reconfigure_lock = threading.RLock()
_update_cache_lock = threading.RLock()
_update_cache = {"timestamp": 0.0, "data": None}
_statistics_cache: Dict[str, Any] = {"timestamp": 0.0, "data": None}
_statistics_cache_lock = threading.Lock()
_stat_inc_lock = threading.Lock()
_stat_inc_state: Dict[str, Any] = {
    "log_path": "",
    "file_size": 0,
    "last_check": 0,
    "last_rebuild": 0,
    "total_messages": 0,
    "message_trend": None,
    "message_scene": None,
    "api_request_history": None,
    "model_rank": None,
    "session_tokens_1d": None,
    "token_trend_1d": None,
    "pending_api_by_scene": None,
}
_UPDATE_UNKNOWN = {"status": "unknown", "message": "未检查", "has_update": False}
_update_install_lock = threading.Lock()
_update_install_status = {
    "state": "idle",
    "text": "未检查",
    "detail": "",
    "updated_at": int(time.time()),
}
_connection_status = {
    "state": "starting",
    "text": "正在启动",
    "detail": "等待 OneBot / Hyper 连接",
    "updated_at": int(time.time()),
}
from webui_core.resources import format_uptime as _format_uptime
from webui_core.resources import get_resource_usage as _get_resource_usage

from webui_core.features import (
    DEFAULT_FEATURE_SWITCHES,
    FEATURE_META as _FEATURE_META,
    clamp_compression_trigger_rounds,
    compression_trigger_rounds,
)
from webui_core.agent_meta import (
    AGENT_TOOL_META, AGENT_TOOL_GROUPS,
    visible_tools, card_members, configurable_keys,
)

FEATURE_META = list(_FEATURE_META)

# Hyper 库自己往 stdout 打的噪音行，直接吞掉不进控制台/日志。
# 典型是每轮重连都出现的 "🔴 *CRIT  重试次数达到最大值(5)，退出"——它描述的是
# Hyper 内部那 5 次重试用完了，不是致命错误（外层 run_with_retry 会继续重连），
# 但带着 CRIT 字样会被日志页标红，把真正的报错埋掉。我们自己在重连处打一行
# 黄色警告代替它。
_SUPPRESSED_LOG_PATTERNS = (
    "重试次数达到最大值",
)


def _is_suppressed_log_line(line: str) -> bool:
    text = str(line or "")
    if not text.strip():
        return False
    return any(p in text for p in _SUPPRESSED_LOG_PATTERNS)


class TeeStream(io.TextIOBase):
    """将 stdout/stderr 同步写到原始流、内存缓冲和日志文件。

    **按整行输出，且缓冲按线程隔离。** print(x) 会拆成 write(x) + write("\\n")
    两次调用，多线程下这两次之间可能插进别的线程的输出，控制台就会出现
    "=== 启动中 ===[AgentTask] 调度器已启动" 这种两条日志挤在一行、后一条没换行的
    情况（主线程打启动横幅、调度器线程同时打自己的启动日志时必然发生），
    内存缓冲里还会为单独那次 write("\\n") 多存一条空消息。
    所以这里攒到换行才整行发出，一行只调一次原始流的 write；而且**每个线程各攒
    自己的半行**——共用一个缓冲的话，A 的正文和 B 的正文照样会拼进同一行，
    换行只是从"漏在下一行开头"变成"落在拼好的那行末尾"，症状不变。
    """

    def __init__(self, original, stream_name: str):
        self.original = original
        self.stream_name = stream_name
        self._encoding = getattr(original, "encoding", "utf-8") or "utf-8"
        self._errors = getattr(original, "errors", "replace") or "replace"
        # {线程 id: 该线程攒着的半行}。拿到换行才发出，发完就把空条目删掉，
        # 所以这个字典平时只有正在打半行的那几个线程。
        self._pending: "dict[int, str]" = {}

    @property
    def encoding(self):
        return self._encoding

    @property
    def errors(self):
        return self._errors

    def writable(self):
        return True

    def isatty(self):
        return getattr(self.original, "isatty", lambda: False)()

    def fileno(self):
        return self.original.fileno()

    def flush(self):
        try:
            self.original.flush()
        except Exception:
            pass

    def write(self, s):
        if not isinstance(s, str):
            s = str(s)
        if not s:
            return 0
        tid = threading.get_ident()
        # 拼行与发行都在锁内：发行本身要保证一行不被别的线程劈开。
        # stdout / stderr 共用同一把锁，两个流之间也不会互相插队。
        with _tee_lock:
            pending = self._pending.get(tid, "") + s
            if "\n" not in pending and "\r" not in pending:
                self._pending[tid] = pending
                return len(s)
            # \r 也当行结束：部分库用 \r 回到行首覆盖上一行做进度显示
            normalized = pending.replace("\r\n", "\n").replace("\r", "\n")
            parts = normalized.split("\n")
            tail = parts.pop()
            if tail:
                self._pending[tid] = tail
            else:
                self._pending.pop(tid, None)
            for line in parts:
                self._emit_line(line)
        return len(s)

    def drain(self):
        """把各线程攒着的半行发出去。进程退出前调用，避免最后一行没换行就丢了。"""
        with _tee_lock:
            pending, self._pending = self._pending, {}
        for line in pending.values():
            if line:
                with _tee_lock:
                    self._emit_line(line)

    def _emit_line(self, line: str) -> None:
        if _is_suppressed_log_line(_strip_ansi(line)):
            return
        try:
            self.original.write(line + "\n")
            self.original.flush()
        except Exception:
            pass
        _append_log(line, self.stream_name)


_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[mGKHF]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]')

def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub('', s)

def _append_log(text: str, stream_name: str = "stdout"):
    """把一行（TeeStream 已按换行切好）写进内存缓冲与当天日志文件。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 正常只有一行；split 而不是 splitlines，空行要保留成一条空消息
    lines = str(text).split("\n")
    log_path = _log_file()
    with _log_lock:
        with log_path.open("a", encoding="utf-8", errors="replace") as f:
            for line in lines:
                item = {"time": now, "stream": stream_name, "message": line}  # buffer保留ANSI供前端着色
                _log_buffer.append(item)
                f.write(f"[{now}] [{stream_name}] {_strip_ansi(line)}\n")  # 文件剥离ANSI


def install_log_capture():
    global _capture_installed, _capture_stdout, _capture_stderr
    if _capture_installed:
        return
    _capture_stdout = TeeStream(sys.stdout, "stdout")
    _capture_stderr = TeeStream(sys.stderr, "stderr")
    sys.stdout = _capture_stdout
    sys.stderr = _capture_stderr
    _capture_installed = True
    # TeeStream 攒到换行才发出。退出时把最后那半行冲出去，
    # 否则 print(..., end="") 的收尾输出会连带丢掉。
    atexit.register(_drain_log_capture)


def _drain_log_capture():
    for stream in (_capture_stdout, _capture_stderr):
        try:
            if stream is not None:
                stream.drain()
        except Exception:
            pass


from webui_core.json_io import atomic_write_text as _atomic_write_text
from webui_core.json_io import read_json, write_json
from webui_core.json_io import config_transaction

def cleanup_legacy_config_files():
    """删除历史遗留的外部配置文件，强制统一只保留 config.json。

    修复 #7：原实现无条件 unlink 历史文件，且 start_webui 启动时就会调用。
    若用户从老版本升级、还没把数据迁进 config.json，旧名单/黑名单可能直接丢失。
    这里改为：① 仅当 config.json 已存在时才清理（说明已切换到新配置体系）；
    ② 删除前先把内容拷贝到 data/legacy_backup/ 留存，便于事后追回。
    """
    if not CONFIG_PATH.exists():
        return
    backup_root = BASE_DIR / "data" / "legacy_backup"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for legacy_path in LEGACY_CONFIG_PATHS:
        try:
            if not legacy_path.exists():
                continue
            try:
                backup_root.mkdir(parents=True, exist_ok=True)
                shutil.copy2(
                    legacy_path,
                    backup_root / f"{legacy_path.name}.{timestamp}.bak",
                )
            except Exception as backup_error:
                # 备份失败时放弃删除，避免无声丢数据。
                print(f"清理旧配置 {legacy_path} 前备份失败，保留原文件：{backup_error}")
                continue
            legacy_path.unlink()
        except Exception:
            pass


def normalize_bool_config(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return bool(default)
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "启用", "开启", "是"}:
        return True
    if text in {"0", "false", "no", "n", "off", "禁用", "关闭", "否"}:
        return False
    return bool(default)


from bot.llm_config import build_all_provider_endpoints
from bot.llm_config import build_llm_endpoints_from_providers
from bot.llm_config import force_apply_llm_endpoints_from_config as _force_apply_llm_endpoints_core
from bot.llm_config import get_provider_proxy as _get_provider_proxy
from bot.llm_config import normalize_legacy_endpoints as _normalize_webui_llm_endpoints
from bot.llm_config import normalize_llm_providers_config
from bot.llm_config import normalize_provider_keys as _normalize_provider_keys
from bot.llm_config import normalize_proxy_url as _normalize_proxy_url
from bot.llm_config import normalize_reasoning_effort as _normalize_reasoning_effort
from bot.llm_config import normalize_context_window as _normalize_context_window
from bot.llm_config import REASONING_EFFORT_CHOICES
from bot.llm_config import provider_display_model as _provider_display_model
from bot.llm_config import sync_provider_config
from bot.reasoning import split_model_output as split_reasoning_output
from bot.reasoning import ThinkStreamSplitter

_PERSONA_PRESET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _stable_preset_id(seed: str, ordinal: int = 0) -> str:
    """从原始 id/名称派生稳定 id。

    绝不用列表长度或“当前序号”做身份：删掉前面的预设后，后面的生活不能
    被另一个预设继承。同一个 seed 永远得到同一个 id；完全同名的重复项才按
    出现顺序追加序号。
    """
    clean = re.sub(r"[^A-Za-z0-9_-]", "", str(seed or ""))[:40]
    base = clean or ("preset_" + hashlib.sha256(str(seed or "").encode("utf-8")).hexdigest()[:10])
    return base if not ordinal else f"{base}_{ordinal + 1}"


def sync_personality_presets(others: Dict[str, Any]) -> None:
    """归一化人格预设，但**不改已有合法 id**。

    - 合法且不重复的 id 原样保留，无关保存不会重编号、不会串生活。
    - 非法 id 按原始字符串派生稳定 id；重复 id 只给后出现的那条派生新 id，
      第一条保持不动。派生只依赖原始 id/名称，不依赖当前列表长度。
    - active/private/group 的“空串=跟随默认”语义保持不变。
    """
    prompt = str(others.get("personality_prompt", "") or "")
    presets = others.get("personality_presets", [])
    if not isinstance(presets, list) or not presets:
        presets = [{"id": "default", "name": "默认", "prompt": prompt}]
    normalized = []
    seen = set()
    duplicate_ordinals: Dict[str, int] = {}
    for item in presets:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id", "") or "").strip()
        name = str(item.get("name", "") or "").strip()
        body = str(item.get("prompt", "") or "")
        pid = raw_id if _PERSONA_PRESET_ID_RE.match(raw_id) and raw_id not in seen else ""
        if not pid:
            seed = raw_id or name or "preset"
            ordinal = duplicate_ordinals.get(seed, 0)
            duplicate_ordinals[seed] = ordinal + 1
            pid = _stable_preset_id(seed, ordinal)
            while pid in seen:
                ordinal += 1
                duplicate_ordinals[seed] = ordinal + 1
                pid = _stable_preset_id(seed, ordinal)
        seen.add(pid)
        normalized.append({
            "id": pid,
            "name": name or raw_id or pid,
            "prompt": body,
        })
    ids = {x["id"] for x in normalized}
    active = str(others.get("active_personality_preset", "") or "").strip()
    if active not in ids:
        active = normalized[0]["id"] if normalized else "default"
    # 私聊/群聊为空串表示「跟随默认」，必须原样保留：一旦在这里替换成当时的
    # active 具体 id，之后用户改「默认人格」，私聊/群聊就被钉在旧预设上不动了。
    # 只有填了无效 id 才清成空串回到跟随状态。
    private_active = str(others.get("private_personality_preset", "") or "").strip()
    if private_active and private_active not in ids:
        private_active = ""
    group_active = str(others.get("group_personality_preset", "") or "").strip()
    if group_active and group_active not in ids:
        group_active = ""
    current = next((x for x in normalized if x["id"] == active), None)
    if current:
        others["personality_prompt"] = current.get("prompt", "")
    others["personality_presets"] = normalized
    others["active_personality_preset"] = active
    others["private_personality_preset"] = private_active
    others["group_personality_preset"] = group_active


def force_apply_llm_endpoints_from_config(cfg: Dict[str, Any]):
    """WebUI 保存后直接刷新 key_manager，兜底保证 LLM 接口列表无需重启。"""
    try:
        from key_manager import key_manager
        endpoints = _force_apply_llm_endpoints_core(cfg, set_endpoints=key_manager.set_endpoints)
        return endpoints
    except Exception as e:
        print(f"WebUI 直接热刷新 LLM 接口列表失败: {e}")


# ==================== 聊天室（WebUI 内置 AI 对话，独立沙盒） ====================
CHATROOM_DIR = BASE_DIR / "data" / "webui" / "chatroom"
_chatroom_lock = threading.RLock()
# 会话 ID 可以无限创建；强引用锁字典会在删除会话后持续泄漏。活动请求持有返回值的
# 强引用即可，空闲锁用弱引用自动回收。
_chatroom_session_locks = weakref.WeakValueDictionary()


def _chatroom_session_lock(session_id: str) -> threading.RLock:
    """同一会话整轮请求串行，不同会话仍可并发。"""
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(session_id or ""))
    if not safe:
        raise ValueError("无效的会话 ID")
    with _chatroom_lock:
        lock = _chatroom_session_locks.get(safe)
        if lock is None:
            lock = threading.RLock()
            _chatroom_session_locks[safe] = lock
        return lock


CHATROOM_COMMAND_HINT = "⚠️ 该命令依赖 QQ 群聊/私聊环境，聊天室场景下不可用。"

# 正在生成的聊天室会话 ID。前端已有拦截，但直接调 API 能绕过：
# 删掉正在生成的会话，后台 Agent 收尾时会把它整个写回来（见 _chatroom_save 注释）。
# 所以删除 / 重命名 / 换模型都要在后端再挡一次。
_chatroom_generating: set[str] = set()


def _chatroom_mark_generating(session_id: str, running: bool) -> None:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(session_id or ""))
    if not safe:
        return
    with _chatroom_lock:
        if running:
            _chatroom_generating.add(safe)
        else:
            _chatroom_generating.discard(safe)


def _chatroom_is_generating(session_id: str) -> bool:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(session_id or ""))
    if not safe:
        return False
    with _chatroom_lock:
        return safe in _chatroom_generating


def _chatroom_others() -> Dict[str, Any]:
    cfg = read_json(CONFIG_PATH, {})
    others = cfg.get("Others", {}) if isinstance(cfg, dict) else {}
    return others if isinstance(others, dict) else {}


def _chatroom_command_prefixes() -> list[str]:
    from bot.command_prefix import resolve_command_prefixes
    return resolve_command_prefixes(_chatroom_others(), default="/")


def _chatroom_reminder() -> str:
    from bot.command_prefix import primary_command_prefix
    return primary_command_prefix(_chatroom_command_prefixes())


def _chatroom_personas() -> list[Dict[str, Any]]:
    """聊天室可选的人格预设：只给 id 与显示名，不外泄 prompt 正文。

    首项固定为「跟随默认人格」（id 为空串），其余为 personality_presets 里的预设。
    """
    others = _chatroom_others()
    presets = others.get("personality_presets", [])
    result: list[Dict[str, Any]] = [{"id": "", "name": "跟随默认人格"}]
    if isinstance(presets, list):
        for item in presets:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id", "") or "").strip()
            if not pid:
                continue
            result.append({"id": pid, "name": str(item.get("name", "") or pid)})
    return result


def _chatroom_system_prompt(preset_id_override: str = "") -> str:
    others = _chatroom_others()
    presets = others.get("personality_presets", [])
    preset_map = {
        str(item.get("id", "")).strip(): str(item.get("prompt", "") or "")
        for item in presets if isinstance(item, dict) and str(item.get("id", "")).strip()
    } if isinstance(presets, list) else {}
    # 私聊人格为空串表示跟随默认人格。
    selected = str(others.get("private_personality_preset", "") or "").strip() \
        or str(others.get("active_personality_preset", "") or "").strip()
    # 会话在聊天室里显式选了人格就以它为准；选的预设已被删除时静默回退到上面的默认，
    # 避免老会话指向已删预设直接报错。
    override = str(preset_id_override or "").strip()
    if override and override in preset_map:
        selected = override
    # 选中的预设存在就用它，即使内容为空也不要回退到 personality_prompt——
    # 那样用户会以为换了人格，实际用的是别的内容。
    if selected in preset_map:
        prompt = preset_map[selected].strip()
    else:
        prompt = str(others.get("personality_prompt", "") or "").strip()
    if not prompt:
        name = next(
            (str(p.get("name", "") or selected) for p in presets
             if isinstance(p, dict) and str(p.get("id", "")).strip() == selected),
            selected,
        ) if isinstance(presets, list) else selected
        # 和 QQ 侧 main.py:_get_system_prompt 保持一致：如实报错，
        # 不要把提示文案当 system prompt 塞给模型（那会让它照着这句话回答）。
        raise ValueError(f"人格预设「{name}」内容为空：请在人格设定页面填写人设，或改用其他预设")
    return prompt


def _chatroom_all_endpoints() -> list[Dict[str, Any]]:
    """聊天室可用的全部 endpoint：包含未勾选的模型。

    勾选只决定是否参与 QQ 侧自动轮换；聊天室是手动选模型，不该被它限制。
    """
    endpoints = build_all_provider_endpoints(_chatroom_others())
    if not endpoints:
        endpoints = _normalize_webui_llm_endpoints(_chatroom_others().get("llm_endpoints", []))
    return endpoints


def _chatroom_models() -> list[Dict[str, Any]]:
    """从提供商配置读取可选模型，不含 key。未勾选的模型也可在聊天室里选。"""
    endpoints = _chatroom_all_endpoints()
    seen = set()
    models = []
    for ep in endpoints:
        display_model = ep.get("display_model") or _provider_display_model(ep.get("provider_id", ""), ep.get("model", ""))
        if not display_model or display_model in seen:
            continue
        seen.add(display_model)
        models.append({
            "model": display_model,
            "raw_model": ep.get("model", ""),
            "base_url": ep.get("base_url", ""),
            "supports_multimodal": bool(ep.get("supports_multimodal", False)),
            # 未参与轮换的模型在下拉里标一下，避免用户以为勾选没生效
            "in_rotation": bool(ep.get("enabled", True)),
        })
    return models


def _chatroom_endpoint_for_model(model: str) -> Optional[Dict[str, Any]]:
    """返回首个匹配显示模型或真实模型的 endpoint（含 keys），用于实际调用。"""
    for ep in _chatroom_all_endpoints():
        display_model = ep.get("display_model") or _provider_display_model(ep.get("provider_id", ""), ep.get("model", ""))
        if model in {display_model, ep.get("model")} and ep.get("keys"):
            return ep
    return None


def _chatroom_rotation_endpoints(model: str) -> list[Dict[str, Any]]:
    """按轮换顺序返回聊天室可尝试的 endpoint；优先从当前选择模型开始。"""
    endpoints = [ep for ep in _chatroom_all_endpoints() if ep.get("keys")]
    if not endpoints:
        return []
    selected = str(model or "").strip()
    if not selected:
        return [ep for ep in endpoints if bool(ep.get("enabled", True))]
    start = None
    for idx, ep in enumerate(endpoints):
        display_model = ep.get("display_model") or _provider_display_model(ep.get("provider_id", ""), ep.get("model", ""))
        if selected in {display_model, ep.get("model")}:
            start = idx
            break
    if start is None:
        return endpoints
    # 选中的模型排第一个；后续失败切换只用参与轮换的模型，
    # 不把用户特意没勾选的模型也拉进来当备选。
    rest = [
        ep for i, ep in enumerate(endpoints)
        if i != start and bool(ep.get("enabled", True))
    ]
    return [endpoints[start]] + rest


def _chatroom_http_error_message(e: urllib.error.HTTPError) -> str:
    detail = ""
    try:
        detail = e.read().decode("utf-8", errors="replace")[:300]
    except Exception:
        pass
    return f"模型接口返回错误 {e.code}：{detail or e.reason}"


def _chatroom_dir() -> Path:
    CHATROOM_DIR.mkdir(parents=True, exist_ok=True)
    return CHATROOM_DIR


def _chatroom_path(session_id: str) -> Path:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(session_id or ""))
    if not safe:
        raise ValueError("无效的会话 ID")
    return _chatroom_dir() / f"{safe}.json"


def _chatroom_load(session_id: str) -> Optional[Dict[str, Any]]:
    path = _chatroom_path(session_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _chatroom_save(obj: Dict[str, Any]):
    obj["updated_at"] = int(time.time())
    path = _chatroom_path(obj["id"])
    _atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")



def _chatroom_public(obj: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """剥离仅供后端 Agent 使用的工具链历史。"""
    if not isinstance(obj, dict):
        return obj
    public = dict(obj)
    public.pop("_agent_history", None)
    public.pop("_agent_total_tokens", None)
    public.pop("_agent_total_calls", None)
    return public


def _chatroom_delete(session_id: str) -> bool:
    # 删除必须和发送共用同一把会话锁。否则 Agent 正在执行时删除文件，
    # _chatroom_append_assistant() 会用旧 obj 把已删除会话重新写回来。
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(session_id or ""))
    if not safe:
        return False
    with _chatroom_session_lock(safe):
        path = _chatroom_path(safe)
        if not path.exists():
            return False
        path.unlink()
    return True


def _chatroom_pair_count(messages: list[Dict[str, Any]]) -> int:
    """会话列表中的“条数”按一问一答计 1 次；未完成的用户消息不计入。

    一轮回复可能拆成多段气泡（含工具前说明），按 request_id 去重才不会把
    多段算成多次；报错气泡不计入。
    """
    seen = set()
    loose = 0
    for m in (messages or []):
        if not isinstance(m, dict) or m.get("role") != "assistant" or m.get("error"):
            continue
        rid = m.get("request_id")
        if rid:
            seen.add(rid)
        else:
            loose += 1
    return len(seen) + loose


def _chatroom_decode_data_url(data_url: str, max_bytes: int, name: str) -> bytes:
    """解码浏览器传来的 base64 data URL，并限制最大原始字节数。"""
    import base64

    raw = str(data_url or "")
    if not raw.startswith("data:") or ";base64," not in raw:
        raise ValueError(f"文件「{name}」传输格式无效")
    b64 = raw.split(";base64,", 1)[1].strip()
    if len(b64) > (max_bytes * 4 // 3) + 64:
        raise ValueError(f"文件「{name}」体积超过上限（最多 {max_bytes // (1024 * 1024)} MB）")
    try:
        decoded = base64.b64decode(b64, validate=True)
    except Exception as e:
        raise ValueError(f"文件「{name}」解码失败：{e}") from e
    if len(decoded) > max_bytes:
        raise ValueError(f"文件「{name}」体积超过上限（最多 {max_bytes // (1024 * 1024)} MB）")
    return decoded


def _chatroom_extract_attachment_text(att: Dict[str, Any]) -> tuple[str, bool]:
    """提取文本/代码或常见办公文档（PDF/DOCX/XLSX）的可读正文。

    返回 (extracted_text, is_document_or_text)。
    """
    import io
    import zipfile
    import xml.etree.ElementTree as ET

    name = str(att.get("name", "附件") or "附件")[:120]
    typ = str(att.get("type", "") or "").lower()[:80]
    data_str = str(att.get("data", "") or "")
    if (("text" in att and isinstance(att.get("text"), str) and not data_str.startswith("data:"))
            or typ.startswith("text/")):
        return str(att.get("text") or ""), True

    ext = Path(name).suffix.lower()
    if not data_str.startswith("data:"):
        return "", False

    is_pdf = ext == ".pdf" or typ == "application/pdf"
    is_docx = ext == ".docx" or typ == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    is_xlsx = ext == ".xlsx" or typ == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if not (is_pdf or is_docx or is_xlsx):
        return "", False

    raw = _chatroom_decode_data_url(data_str, CHATROOM_MAX_DOC_BYTES, name)
    if is_pdf:
        try:
            from pypdf import PdfReader
        except ImportError as e:
            raise ValueError("解析 PDF 需要安装 pypdf") from e
        try:
            reader = PdfReader(io.BytesIO(raw))
            pages: list[str] = []
            acc = 0
            for page in reader.pages:
                t = (page.extract_text() or "").strip()
                if t:
                    pages.append(t)
                    acc += len(t)
                    if acc >= CHATROOM_MAX_ATTACHMENT_TEXT + 1000:
                        break
        except Exception as e:
            raise ValueError(f"无法解析 PDF「{name}」：{e}") from e
        joined = "\n\n".join(pages).strip()
        if not joined:
            raise ValueError(f"PDF「{name}」未提取到文字（暂不支持纯扫描图片 PDF）")
        return joined, True

    max_xml_bytes = CHATROOM_MAX_DOC_BYTES * 4
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception as e:
        raise ValueError(f"无法读取文档「{name}」：{e}") from e

    with zf:
        if is_docx:
            if "word/document.xml" not in zf.namelist():
                raise ValueError(f"Word 文档「{name}」缺少正文内容")
            info = zf.getinfo("word/document.xml")
            if info.file_size > max_xml_bytes:
                raise ValueError(f"Word 文档「{name}」解压后体积过大")
            try:
                root = ET.fromstring(zf.read("word/document.xml"))
            except Exception as e:
                raise ValueError(f"Word 文档「{name}」XML 解析失败：{e}") from e
            lines: list[str] = []
            for p in root.iter():
                if not p.tag.endswith("}p"):
                    continue
                buf: list[str] = []
                for node in p.iter():
                    if node.tag.endswith("}t") and node.text:
                        buf.append(node.text)
                    elif node.tag.endswith("}tab"):
                        buf.append("\t")
                    elif node.tag.endswith("}br"):
                        buf.append("\n")
                line = "".join(buf).strip()
                if line:
                    lines.append(line)
            joined = "\n".join(lines).strip()
            if not joined:
                raise ValueError(f"Word 文档「{name}」未提取到正文文字")
            return joined, True

        # .xlsx：解析共享字符串与前 5 个工作表
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            s_info = zf.getinfo("xl/sharedStrings.xml")
            if s_info.file_size > max_xml_bytes:
                raise ValueError(f"表格「{name}」共享字符串表体积过大")
            try:
                s_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in s_root:
                    if si.tag.endswith("}si"):
                        shared.append("".join(n.text for n in si.iter() if n.tag.endswith("}t") and n.text))
            except Exception:
                shared = []

        sheet_names = sorted(
            (n for n in zf.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)", n).group(1)),
        )[:5]
        if not sheet_names:
            raise ValueError(f"表格「{name}」缺少工作表")
        sheet_blocks: list[str] = []
        multi = len(sheet_names) > 1
        for s_idx, s_name in enumerate(sheet_names, start=1):
            s_info = zf.getinfo(s_name)
            if s_info.file_size > max_xml_bytes:
                raise ValueError(f"表格「{name}」工作表解压后体积过大")
            try:
                s_root = ET.fromstring(zf.read(s_name))
            except Exception as e:
                raise ValueError(f"表格「{name}」解析失败：{e}") from e
            rows_out: list[str] = []
            for row in s_root.iter():
                if not row.tag.endswith("}row"):
                    continue
                cells_out: list[str] = []
                for cell in row:
                    if not cell.tag.endswith("}c"):
                        continue
                    ctype = cell.attrib.get("t", "")
                    val = ""
                    if ctype == "inlineStr":
                        val = "".join(n.text for n in cell.iter() if n.tag.endswith("}t") and n.text)
                    else:
                        v_node = next((c for c in cell if c.tag.endswith("}v")), None)
                        raw_v = (v_node.text or "") if v_node is not None else ""
                        if ctype == "s" and raw_v.isdigit():
                            idx = int(raw_v)
                            val = shared[idx] if 0 <= idx < len(shared) else raw_v
                        else:
                            val = raw_v
                    if val != "":
                        cells_out.append(val)
                if cells_out:
                    rows_out.append("\t".join(cells_out))
            if rows_out:
                prefix = f"[工作表 {s_idx}]\n" if multi else ""
                sheet_blocks.append(prefix + "\n".join(rows_out))
        joined = "\n\n".join(sheet_blocks).strip()
        if not joined:
            raise ValueError(f"表格「{name}」未提取到单元格内容")
        return joined, True


def _chatroom_prepare_attachments(attachments: Optional[list[Dict[str, Any]]]) -> tuple[list[str], list[Dict[str, Any]]]:
    """统一抽取附件文本并返回 (拼接正文片段列表, 精简持久化附件元数据列表)。"""
    blocks: list[str] = []
    stored: list[Dict[str, Any]] = []
    for att in (attachments or [])[:CHATROOM_MAX_ATTACHMENTS]:
        if not isinstance(att, dict):
            continue
        name = str(att.get("name", "附件") or "附件")[:120]
        typ = str(att.get("type", "") or "")[:80]
        try:
            size = max(0, int(att.get("size") or 0))
        except Exception:
            size = 0
        extracted, is_doc_or_text = _chatroom_extract_attachment_text(att)
        if is_doc_or_text:
            if len(extracted) > CHATROOM_MAX_ATTACHMENT_TEXT:
                clipped = extracted[:CHATROOM_MAX_ATTACHMENT_TEXT] + "\n…（文件内容过长，已截断）"
            else:
                clipped = extracted
            if clipped:
                blocks.append(f"\n[文件：{name}]\n{clipped}")
            else:
                blocks.append(f"\n[文件：{name}]")
            stored.append({"name": name, "type": typ, "size": size, "chars": len(clipped)})
            continue
        data_str = str(att.get("data", "") or "")
        if typ.startswith("image/") and data_str.startswith("data:image/"):
            blocks.append(f"\n[附件：{name}，{typ}]")
            stored.append({"name": name, "type": typ, "size": size, "data": data_str})
        else:
            blocks.append(f"\n[附件：{name}{('，'+typ) if typ else ''}]")
            stored.append({"name": name, "type": typ, "size": size})
    return blocks, stored


def _chatroom_text_with_attachments(text: str, attachments: Optional[list[Dict[str, Any]]] = None) -> str:
    text = str(text or "").strip()
    parts = [text] if text else []
    blocks, _ = _chatroom_prepare_attachments(attachments)
    parts.extend(blocks)
    return "\n".join(p for p in parts if p).strip()


def _chatroom_message_for_llm(role: str, content: str, attachments: Optional[list[Dict[str, Any]]] = None, multimodal: bool = False) -> Dict[str, Any]:
    if role != "user" or not attachments or not multimodal:
        return {"role": role, "content": content or ""}
    blocks: list[Dict[str, Any]] = []
    if content:
        blocks.append({"type": "text", "text": content})
    for att in attachments[:8]:
        typ = str(att.get("type", "") or "")
        data = str(att.get("data", "") or "")
        if typ.startswith("image/") and data.startswith("data:image/"):
            blocks.append({"type": "image_url", "image_url": {"url": data}})
    return {"role": "user", "content": blocks or content or ""}


def _chatroom_build_llm_messages(obj: Dict[str, Any], model: str) -> list[Dict[str, Any]]:
    ep = _chatroom_endpoint_for_model(model)
    multimodal = bool(ep and ep.get("supports_multimodal"))
    llm_messages: list[Dict[str, Any]] = [{"role": "system", "content": _chatroom_system_prompt(str(obj.get("persona", "") or ""))}]
    msgs = obj.get("messages", [])
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        # 报错气泡只用于展示，不进上下文；它前面那条失败的用户消息也一起跳过，
        # 免得给模型留下一条没有回复的孤立用户轮次。
        if m.get("error"):
            continue
        nxt = msgs[i + 1] if i + 1 < len(msgs) else None
        if role == "user" and isinstance(nxt, dict) and nxt.get("error"):
            continue
        if role not in ("user", "assistant"):
            continue
        llm_messages.append(_chatroom_message_for_llm(role, m.get("content", ""), m.get("attachments") or [], multimodal))
    return llm_messages


def _chatroom_list_sessions() -> list[Dict[str, Any]]:
    """列出聊天室会话；空目录时原子创建一个默认会话，避免前端并发新建出两个。"""
    with _chatroom_lock:
        result = []
        for path in _chatroom_dir().glob("*.json"):
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            result.append({
                "id": obj.get("id", path.stem),
                "title": obj.get("title", "新会话"),
                "model": obj.get("model", ""),
                "updated_at": obj.get("updated_at", 0),
                "message_count": _chatroom_pair_count(obj.get("messages", [])),
            })
        if not result:
            # 默认模型：优先当前轮换列表第一个
            default_model = ""
            try:
                models = _chatroom_models()
                if models:
                    default_model = str(models[0].get("model", "") or "")
            except Exception:
                default_model = ""
            obj = _chatroom_new_session(default_model, "默认会话")
            result.append({
                "id": obj.get("id"),
                "title": obj.get("title", "默认会话"),
                "model": obj.get("model", ""),
                "updated_at": obj.get("updated_at", 0),
                "message_count": 0,
            })
        result.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
        return result


def _chatroom_rotation_signature():
    others = _chatroom_others()
    return [[str(item.get("provider_id", "") or "").strip(),
             str(item.get("model", "") or "").strip()]
            for item in (build_llm_endpoints_from_providers(others) or
                         _normalize_webui_llm_endpoints(others.get("llm_endpoints", [])))]


def _chatroom_new_session(model: str, title: str = "", persona: str = "") -> Dict[str, Any]:
    now = int(time.time())
    obj = {
        "id": uuid.uuid4().hex,
        "title": (title or "新会话").strip()[:60] or "新会话",
        "model": model or "",
        "_rotation_signature": _chatroom_rotation_signature(),
        "persona": str(persona or "").strip(),
        "created_at": now,
        "updated_at": now,
        "messages": [],
    }
    # RLock 可重入：list ensure-default 已持锁时也能安全写入
    with _chatroom_lock:
        _chatroom_save(obj)
    return obj


def _chatroom_handle_command(text: str) -> Optional[str]:
    """命令拦截：以任一已配置命令前缀开头的内容一律视为 QQ 专属命令，返回提示文案；否则 None 走 LLM。"""
    from bot.command_prefix import strip_command_prefix
    order = strip_command_prefix(text or "", _chatroom_command_prefixes())
    if order:
        return CHATROOM_COMMAND_HINT
    return None


def _webui_short_text(value: Any, limit: int = 50) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    return text if len(text) <= limit else text[:limit] + "..."


def _chatroom_log_api_request(scene: str, model: str, base_url: str, current_key: str, message_count: int, preview: str):
    host = urllib.parse.urlparse(base_url).netloc or base_url
    key_mask = (current_key[:6] + "...") if current_key else "none"
    _append_log(f"[API] {scene} -> {model} @{host} key={key_mask} msg={message_count} q={preview}", "webui")


def _chatroom_log_api_success(scene: str, model: str, total_tokens: int, reply: str):
    _append_log(f"[API] {scene} <- {model} ok tokens={int(total_tokens or 0)} a={reply}", "webui")


def _chatroom_log_api_failure(scene: str, model: str, current_key: str, error: Any):
    key_mask = (current_key[:6] + "...") if current_key else "none"
    _append_log(f"[API] {scene} xx {model} key={key_mask} err={error}", "webui")


def _chatroom_response_tokens(data: Dict[str, Any]) -> int:
    usage = data.get("usage") if isinstance(data, dict) else None
    if isinstance(usage, dict):
        try:
            return int(usage.get("total_tokens") or 0)
        except Exception:
            return 0
    return 0


def _chatroom_scene(model: str) -> str:
    return "chatroom"


def _chatroom_complete(model: str, messages: list[Dict[str, Any]]) -> str:
    """直接向 OpenAI 兼容接口发请求获取回复。仅在后端使用 key。"""
    endpoints = _chatroom_rotation_endpoints(model)
    if not endpoints:
        raise ValueError("所选模型不可用，请在「提供商」配置里检查模型轮换列表。")
    last_error = None
    for ep in endpoints:
        base_url = (ep.get("base_url") or "").rstrip("/")
        url = base_url + "/chat/completions"
        try:
            timeout = int(ep.get("timeout_seconds", _chatroom_others().get("api_request_timeout_seconds", 60)) or 60)
        except Exception:
            timeout = 60
        display_model = ep.get("display_model") or _provider_display_model(ep.get("provider_id", ""), ep.get("model", ""))
        opener = _make_provider_opener(ep)
        for key in ep.get("keys") or []:
            _chatroom_log_api_request(_chatroom_scene(model), display_model, base_url, key, len(messages), messages[-1].get("content", "") if messages else "")
            payload = json.dumps({"model": ep.get("model") or model, "messages": messages, "stream": False}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                    "User-Agent": "XcBot-WebUI-Chatroom/1.0",
                },
                method="POST",
            )
            try:
                with opener.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as e:
                last_error = RuntimeError(_chatroom_http_error_message(e))
                _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                continue
            except Exception as e:
                last_error = RuntimeError(f"调用模型失败：{e}")
                _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                continue
            try:
                message_obj = data["choices"][0]["message"]
                content = message_obj.get("content")
            except Exception:
                last_error = RuntimeError(f"模型返回格式异常：{str(data)[:300]}")
                _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                continue
            # 思考模型：思维链单独取出，不混进正文
            content, reasoning = split_reasoning_output(message_obj, str(content or ""))
            content = content.rstrip("\n")
            if not re.sub(r'<\s*split\s*>', '', content, flags=re.IGNORECASE).strip():
                last_error = RuntimeError("模型返回空内容")
                _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                continue
            hit = next((_chatroom_reply_filter_hit(part) for part in _chatroom_split_reply(content)
                        if _chatroom_reply_filter_hit(part)), "")
            if hit:
                last_error = RuntimeError(f"LLM 回复命中切换关键词: {hit}")
                _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                break  # 当前模型槽的其它 Key 不再尝试
            _chatroom_log_api_success(_chatroom_scene(model), display_model, _chatroom_response_tokens(data), content)
            return content, reasoning
    raise last_error or RuntimeError("所有模型均失败")


def _chatroom_stream_complete(model: str, messages: list[Dict[str, Any]]):
    """OpenAI 兼容流式输出，yield (正文增量, 思维链增量)。"""
    endpoints = _chatroom_rotation_endpoints(model)
    if not endpoints:
        raise ValueError("所选模型不可用，请在「提供商」配置里检查模型轮换列表。")
    last_error = None
    for ep in endpoints:
        base_url = (ep.get("base_url") or "").rstrip("/")
        url = base_url + "/chat/completions"
        try:
            timeout = int(ep.get("timeout_seconds", _chatroom_others().get("api_request_timeout_seconds", 60)) or 60)
        except Exception:
            timeout = 60
        display_model = ep.get("display_model") or _provider_display_model(ep.get("provider_id", ""), ep.get("model", ""))
        opener = _make_provider_opener(ep)
        for key in ep.get("keys") or []:
            _chatroom_log_api_request(_chatroom_scene(model), display_model, base_url, key, len(messages), messages[-1].get("content", "") if messages else "")
            payload = json.dumps({"model": ep.get("model") or model, "messages": messages, "stream": True}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                    "User-Agent": "XcBot-WebUI-Chatroom/1.0",
                    "Accept": "text/event-stream",
                },
                method="POST",
            )
            emitted = False
            reply_parts = []
            buffered_chunks = []
            total_tokens = 0
            # 流式下 <think> 标签会被切碎，交给 splitter 跨 chunk 缝合
            splitter = ThinkStreamSplitter()
            try:
                with opener.open(req, timeout=timeout) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8", errors="replace").strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            tail_visible, tail_reasoning = splitter.flush()
                            if tail_visible or tail_reasoning:
                                if tail_visible:
                                    emitted = True
                                    reply_parts.append(tail_visible)
                                buffered_chunks.append((tail_visible, tail_reasoning))
                            if reply_parts and re.sub(r'<\s*split\s*>', '', "".join(reply_parts), flags=re.IGNORECASE).strip():
                                break
                            emitted = False
                            last_error = RuntimeError("模型返回空内容")
                            break
                        try:
                            obj = json.loads(data)
                            total_tokens = _chatroom_response_tokens(obj) or total_tokens
                            delta_obj = obj.get("choices", [{}])[0].get("delta", {}) or {}
                            # 独立字段形式的思维链：直接转发，不进正文
                            field_reasoning = ""
                            for name in ("reasoning_content", "reasoning"):
                                value = delta_obj.get(name)
                                if isinstance(value, str) and value:
                                    field_reasoning = value
                                    break
                            if field_reasoning:
                                buffered_chunks.append(("", field_reasoning))
                            delta = delta_obj.get("content")
                            if delta:
                                visible, reasoning = splitter.feed(str(delta))
                                if visible:
                                    emitted = True
                                    reply_parts.append(visible)
                                if visible or reasoning:
                                    buffered_chunks.append((visible, reasoning))
                        except Exception:
                            continue
                    content = "".join(reply_parts)
                    has_visible_content = bool(re.sub(r'<\s*split\s*>', '', content, flags=re.IGNORECASE).strip())
                    if emitted and has_visible_content:
                        hit = next((_chatroom_reply_filter_hit(part) for part in _chatroom_split_reply(content)
                                    if _chatroom_reply_filter_hit(part)), "")
                        if hit:
                            last_error = RuntimeError(f"LLM 回复命中切换关键词: {hit}")
                            _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                            break
                        _chatroom_log_api_success(_chatroom_scene(model), display_model, total_tokens, content)
                        yield from buffered_chunks
                        return
                    if not has_visible_content:
                        last_error = RuntimeError("模型返回空内容")
                    else:
                        last_error = RuntimeError("模型流式响应未返回文本")
                    _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
            except urllib.error.HTTPError as e:
                last_error = RuntimeError(_chatroom_http_error_message(e))
                _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                continue
            except Exception as e:
                last_error = RuntimeError(f"调用模型失败：{e}")
                _chatroom_log_api_failure(_chatroom_scene(model), display_model, key, last_error)
                continue
    raise last_error or RuntimeError("所有模型均失败")


# 单个会话保留的最大消息数与总字符数。图片以 base64 存在附件里，不设上限的话
# 会话 JSON 会无限膨胀，而且每次请求都要把整段历史重新发给模型。
CHATROOM_MAX_MESSAGES = 200
CHATROOM_MAX_CHARS = 2 * 1024 * 1024
# 隐藏的 Agent 工具链不计入可见消息上限；单独限制，避免工具结果让会话文件无限增长。
CHATROOM_AGENT_MAX_MESSAGES = 96
CHATROOM_AGENT_MAX_CHARS = 512 * 1024


# 单条消息保留的思维链上限。思考模型动辄几千字，会话里存十几条就把
# CHATROOM_MAX_CHARS 撑爆；这里先截断，_chatroom_msg_size 也会把它计入体积。
CHATROOM_REASONING_MAX_CHARS = 8000
CHATROOM_STEP_TEXT_MAX = 4000
CHATROOM_MAX_STEPS_PER_TURN = 60


def _chatroom_now_monotonic() -> float:
    fn = getattr(time, "monotonic", None)
    return float(fn()) if callable(fn) else float(time.time())


def _chatroom_clip_reasoning(text: str) -> str:
    reasoning = str(text or "").strip()
    if len(reasoning) <= CHATROOM_REASONING_MAX_CHARS:
        return reasoning
    return reasoning[:CHATROOM_REASONING_MAX_CHARS] + "\n\n…（思考过程过长，已截断）"


def _chatroom_clip_step_text(text: Any) -> str:
    s = str(text or "")
    if len(s) <= CHATROOM_STEP_TEXT_MAX:
        return s
    return s[:CHATROOM_STEP_TEXT_MAX] + "\n…（已截断）"


def _chatroom_sanitize_steps(steps: Any) -> list[Dict[str, Any]]:
    """规范化单轮穿插步骤（thinking / text / tool），用于持久化与 SSE。"""
    if not isinstance(steps, list):
        return []
    out: list[Dict[str, Any]] = []
    for raw in steps:
        if not isinstance(raw, dict):
            continue
        typ = str(raw.get("type") or "").strip().lower()
        if typ == "thinking":
            text = _chatroom_clip_reasoning(str(raw.get("text") or ""))
            if not text:
                continue
            item: Dict[str, Any] = {"type": "thinking", "text": text}
            dur = int(raw.get("duration_ms") or 0)
            if dur > 0:
                item["duration_ms"] = dur
            out.append(item)
        elif typ == "text":
            text = str(raw.get("text") or "").strip()
            if not text:
                continue
            out.append({"type": "text", "text": _chatroom_clip_step_text(text)})
        elif typ == "tool":
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            status = str(raw.get("status") or ("ok" if raw.get("ok") else "error")).strip().lower()
            if status not in ("running", "ok", "error", "cancelled"):
                status = "error"
            result_str = _chatroom_clip_step_text(raw.get("result") or "")
            out.append({
                "type": "tool",
                "call_id": str(raw.get("call_id") or ""),
                "round": int(raw.get("round") or 1),
                "name": name,
                "arguments": _chatroom_clip_step_text(raw.get("arguments") or ""),
                "status": status,
                "ok": bool(raw.get("ok", status == "ok")),
                "duration_ms": max(0, int(raw.get("duration_ms") or 0)),
                "result": result_str,
                "result_chars": max(len(result_str), int(raw.get("result_chars") or 0)),
            })
        if len(out) >= CHATROOM_MAX_STEPS_PER_TURN:
            break
    return out


def _chatroom_msg_size(msg: Dict[str, Any]) -> int:
    size = len(str(msg.get("content", "") or ""))
    # 思维链是 assistant 消息的独立字段，不算进来的话裁剪预算会严重低估，
    # data/webui/chatroom/*.json 会远超 CHATROOM_MAX_CHARS。
    size += len(str(msg.get("reasoning", "") or ""))
    for step in msg.get("steps") or []:
        if not isinstance(step, dict):
            continue
        size += len(str(step.get("text", "") or ""))
        size += len(str(step.get("arguments", "") or ""))
        size += len(str(step.get("result", "") or ""))
    for att in msg.get("attachments") or []:
        size += len(str(att.get("data", "") or "")) + len(str(att.get("text", "") or ""))
    return size


def _chatroom_trim_history(obj: Dict[str, Any]) -> None:
    """按条数和总体积裁掉最旧的消息，就地修改 obj。

    历史里的图片 base64 很占地方：不裁的话磁盘、内存和每次请求体都会持续增长。
    先按条数裁，再按总字符数从头丢，直到进入预算。
    """
    msgs = obj.get("messages")
    if not isinstance(msgs, list):
        return
    if len(msgs) > CHATROOM_MAX_MESSAGES:
        del msgs[: len(msgs) - CHATROOM_MAX_MESSAGES]
    total = sum(_chatroom_msg_size(m) for m in msgs if isinstance(m, dict))
    while total > CHATROOM_MAX_CHARS and len(msgs) > 2:
        dropped = msgs.pop(0)
        if isinstance(dropped, dict):
            total -= _chatroom_msg_size(dropped)


def _chatroom_trim_agent_history(obj: Dict[str, Any]) -> None:
    """限制隐藏 Agent 历史，并从完整 user turn 开始保留。"""
    history = obj.get("_agent_history")
    if not isinstance(history, list):
        return
    cleaned = [
        dict(item) for item in history
        if isinstance(item, dict) and item.get("role") in ("user", "assistant", "tool")
    ]
    while cleaned and (
        len(cleaned) > CHATROOM_AGENT_MAX_MESSAGES
        or sum(len(json.dumps(x, ensure_ascii=False, separators=(",", ":"), default=str)) for x in cleaned)
        > CHATROOM_AGENT_MAX_CHARS
    ):
        cleaned.pop(0)
    while cleaned and cleaned[0].get("role") != "user":
        cleaned.pop(0)
    obj["_agent_history"] = cleaned


# 单条消息的硬上限。历史裁剪循环有「至少保留两条」的下限，所以单条本身超预算时
# 它无论如何都裁不掉——必须在入库前独立拒绝，不能指望事后裁剪。
CHATROOM_MAX_ONE_MESSAGE = 1024 * 1024
CHATROOM_MAX_ATTACHMENTS = 8
CHATROOM_MAX_ATTACHMENT_TEXT = 20000
CHATROOM_MAX_DOC_BYTES = 8 * 1024 * 1024


def _chatroom_validate_incoming(text: str, attachments: Optional[list] = None) -> tuple[str, list[Dict[str, Any]]]:
    """入库前抽取附件文本并校验单条消息大小，超限直接拒绝。"""
    atts = attachments or []
    if len(atts) > CHATROOM_MAX_ATTACHMENTS:
        raise ValueError(f"附件数量超过上限（{len(atts)} 个，最多 {CHATROOM_MAX_ATTACHMENTS} 个）")
    raw_text = str(text or "").strip()
    blocks, stored = _chatroom_prepare_attachments(atts)
    full_text = "\n".join(p for p in ([raw_text] if raw_text else []) + blocks if p).strip()
    size = len(full_text)
    for att in stored:
        size += len(str(att.get("data", "") or ""))
    if size > CHATROOM_MAX_ONE_MESSAGE:
        raise ValueError(
            f"这条消息连附件共 {size} 字符，超过单条上限 {CHATROOM_MAX_ONE_MESSAGE}。"
            "请压缩图片或分几次发送。"
        )
    return full_text, stored


def _chatroom_prepare_user_message(session_id: str, model: str, text: str, attachments: Optional[list[Dict[str, Any]]] = None) -> tuple[Dict[str, Any], str]:
    raw_text = str(text or "").strip()
    text, stored_attachments = _chatroom_validate_incoming(raw_text, attachments)
    if not text:
        raise ValueError("消息内容不能为空")
    with _chatroom_lock:
        obj = _chatroom_load(session_id)
        if obj is None:
            raise ValueError("会话不存在")
        signature = _chatroom_rotation_signature()
        previous = obj.get("_rotation_signature")
        if previous != signature:
            obj["model"] = ""
            model = ""  # 页面携带的旧选择同样失效，实际请求前复核。
        elif model:
            obj["model"] = model
        obj["_rotation_signature"] = signature
        now = int(time.time())
        request_id = uuid.uuid4().hex
        msg: Dict[str, Any] = {"id": uuid.uuid4().hex, "role": "user", "content": text, "ts": now, "request_id": request_id}
        if stored_attachments:
            msg["attachments"] = stored_attachments
            msg["user_text"] = raw_text
        obj["messages"].append(msg)
        _chatroom_trim_history(obj)
        _chatroom_trim_agent_history(obj)
        if obj.get("title", "新会话") == "新会话":
            obj["title"] = text.strip()[:30] or "新会话"
        _chatroom_save(obj)
    return obj, text


def _chatroom_progress_messages(agent_state: Optional[Dict[str, Any]]) -> list[str]:
    """收集本轮 Agent 调工具前的助手说明，兼容 SSE 事件未及时到达。"""
    if not isinstance(agent_state, dict):
        return []
    messages = []
    for text in agent_state.get("progress_messages") or []:
        text = str(text or "").strip()
        if text and text not in messages:
            messages.append(text)

    # progress 回调仅用于即时显示；真正可靠的来源是本轮保留下来的工具链。
    # 只查看最后一条用户消息之后，避免重新显示旧对话中的工具前说明。
    history = agent_state.get("history")
    if isinstance(history, list):
        last_user = max((
            index for index, item in enumerate(history)
            if isinstance(item, dict) and item.get("role") == "user"
        ), default=-1)
        for item in history[last_user + 1:]:
            if not isinstance(item, dict) or item.get("role") != "assistant" or not item.get("tool_calls"):
                continue
            text = str(item.get("content") or "").strip()
            if text and text not in messages:
                messages.append(text)
    return messages


ABORT_FALLBACK_TEXT = "好，那我先停下。"
ABORT_NOTICE_TEXT = "（已停止）"


def _chatroom_merge_aborted_reply(reply: str, streamed_parts: list[str]) -> str:
    """中断时把页面上已流出的内容补回最终回复。

    Agent 的 content_so_far 只在一次完整响应结束后才赋值，流到一半被中断时它
    还是空的，于是 _abort_text() 只能返回兜底文案「好，那我先停下。」——用户
    看着满屏内容却被这句话替换掉。这里用实际推给页面的片段兜住这种情况。
    """
    reply = str(reply or "")
    streamed = "".join(streamed_parts or "").strip()
    if not streamed:
        return reply
    stripped = reply.strip()
    # 兜底文案说明这轮被中断且 Agent 没拿到内容，直接换成真实流出的内容。
    if stripped == ABORT_FALLBACK_TEXT:
        return f"{streamed}\n\n{ABORT_NOTICE_TEXT}"
    # 只剩「（已停止）」或整体为空，同理补上。
    if not stripped or stripped == ABORT_NOTICE_TEXT:
        return f"{streamed}\n\n{ABORT_NOTICE_TEXT}"
    # Agent 自己带回了内容（正常结束，或中断时 content_so_far 有值）就用它的，
    # 避免流式片段与最终文本重复拼接。
    return reply


def _chatroom_split_reply(text: str) -> list[str]:
    """按 QQ 侧同一套分段设置把回复拆成多段。

    优先用 main.py 注册的 build_final_send_parts（尊重「分段回复」开关与正则/自动模式）；
    没注册时兜底按 <split> 标记拆，并清掉标记。返回空列表表示无有效内容。
    """
    text = str(text or "")
    if callable(_chatroom_split_callback):
        try:
            parts = _chatroom_split_callback(text)
            if isinstance(parts, list):
                return [str(p) for p in parts if str(p or "").strip()]
        except Exception:
            pass
    cleaned = re.sub(r'<\s*split\s*>', '', text, flags=re.IGNORECASE).strip()
    split_cfg = _chatroom_others().get("llm_split", {})
    enabled = normalize_bool_config(split_cfg.get("enabled", True), default=True) if isinstance(split_cfg, dict) else True
    if not enabled:
        return [cleaned] if cleaned else []
    parts = [p.strip() for p in re.split(r'<\s*split\s*>', text, flags=re.IGNORECASE)]
    return [p for p in parts if p]


def _chatroom_reply_filter_hit(text: str) -> str:
    """回复过滤关键词命中检测：返回命中的关键词，未命中返回 ""。

    只作用于最终要展示给用户的回复文本，与 QQ 侧共用同一份关键词
    （main.py.find_llm_reply_failover_keyword）。未注册回调时不过滤。
    """
    if not callable(_chatroom_filter_callback):
        return ""
    try:
        return str(_chatroom_filter_callback(str(text or "")) or "")
    except Exception:
        return ""


def _chatroom_append_assistant(obj: Dict[str, Any], reply: str,
                               agent_state: Optional[Dict[str, Any]] = None,
                               progress_messages: Optional[list[str]] = None,
                               reasoning: str = "",
                               steps: Optional[list[Dict[str, Any]]] = None,
                               duration_ms: int = 0) -> Dict[str, Any]:
    with _chatroom_lock:
        fresh = _chatroom_load(obj.get("id", "")) or obj
        request_id = next((
            m.get("request_id") for m in reversed(fresh.get("messages", []))
            if m.get("role") == "user" and m.get("request_id")
        ), "")
        raw_steps = steps if steps is not None else (agent_state.get("steps") if isinstance(agent_state, dict) else None)
        clean_steps = _chatroom_sanitize_steps(raw_steps)
        has_interleaved = any(s.get("type") in ("tool", "text") for s in clean_steps)
        thinking_steps = [s for s in clean_steps if s.get("type") == "thinking"]
        turn_duration = max(0, int(duration_ms or (agent_state.get("duration_ms") if isinstance(agent_state, dict) else 0) or 0))
        # 若已有按真实时序交错的 steps（含 tool 或 text），不再前置重复的 progress 气泡
        if not has_interleaved:
            for content in progress_messages or []:
                content = str(content or "").strip()
                if content:
                    fresh.setdefault("messages", []).append({
                        "id": uuid.uuid4().hex,
                        "role": "assistant", "content": content, "ts": int(time.time()),
                        "request_id": request_id,
                    })
        # 思维链跟着回复存，但只作为独立字段——不进 content，
        # 所以既不会被当正文渲染，也不会进 _agent_history 污染上下文。
        # 存前截断：思考模型的思维链动辄几千字，不限长会撑爆会话文件。
        reasoning = _chatroom_clip_reasoning(reasoning)
        # 按分段设置把这条回复拆成多段气泡；仅首段携带整轮思考与工具步骤，
        # 避免 <split> 后每段上方都出现重复的「思考过程」标签。
        segments = _chatroom_split_reply(reply)
        if not segments and str(reply or "").strip():
            cleaned_reply = re.sub(r'<\s*split\s*>', '', str(reply), flags=re.IGNORECASE).strip()
            segments = [cleaned_reply] if cleaned_reply else []
        # 回复过滤关键词：只在最终要展示给用户的文本上检查，命中即整条丢弃、不展示，
        # 换成一条 error 提示气泡（同样不进 LLM 上下文）。与 QQ 侧共用同一份关键词。
        _filter_kw = ""
        for seg in segments:
            _filter_kw = _chatroom_reply_filter_hit(seg)
            if _filter_kw:
                break
        if _filter_kw:
            fresh.setdefault("messages", []).append({
                "id": uuid.uuid4().hex,
                "role": "assistant",
                "content": f"回复命中过滤关键词「{_filter_kw}」，已丢弃",
                "error": True,
                "ts": int(time.time()),
                "request_id": request_id,
            })
        else:
            attach_steps = clean_steps if (has_interleaved or len(thinking_steps) > 1) else []
            for seg_idx, seg in enumerate(segments):
                assistant_msg: Dict[str, Any] = {
                    # 同轮分段会共用时间戳和请求号，独立 ID 才能稳定区分各气泡。
                    "id": uuid.uuid4().hex,
                    "role": "assistant", "content": seg, "ts": int(time.time()),
                    "request_id": request_id,
                }
                if seg_idx == 0:
                    if reasoning:
                        assistant_msg["reasoning"] = reasoning
                    if attach_steps:
                        assistant_msg["steps"] = attach_steps
                    if turn_duration > 0:
                        assistant_msg["duration_ms"] = turn_duration
                fresh.setdefault("messages", []).append(assistant_msg)
        if isinstance(agent_state, dict):
            history = agent_state.get("history")
            if isinstance(history, list):
                fresh["_agent_history"] = history
            fresh["_agent_total_tokens"] = int(agent_state.get("total_tokens") or 0)
            fresh["_agent_total_calls"] = int(agent_state.get("total_calls") or 0)
            _chatroom_trim_agent_history(fresh)
        _chatroom_trim_history(fresh)
        _chatroom_save(fresh)
        return fresh


def _chatroom_append_error(obj: Dict[str, Any], error_text: str,
                           steps: Optional[list[Dict[str, Any]]] = None,
                           duration_ms: int = 0) -> Dict[str, Any]:
    """生成失败时把报错原因作为一条带 error 标记的消息存进会话。

    保留用户那条消息（不再删掉），报错以红色气泡形式持久化，刷新后仍在。
    带 error 标记的消息不会进 LLM 上下文（见 _chatroom_build_llm_messages）。
    """
    error_text = str(error_text or "").strip() or "生成失败"
    clean_steps = _chatroom_sanitize_steps(steps)
    with _chatroom_lock:
        fresh = _chatroom_load(obj.get("id", "")) or obj
        request_id = next((
            m.get("request_id") for m in reversed(fresh.get("messages", []))
            if m.get("role") == "user" and m.get("request_id")
        ), "")
        err_msg: Dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "role": "assistant", "content": error_text, "error": True,
            "ts": int(time.time()), "request_id": request_id,
        }
        if clean_steps and any(s.get("type") in ("tool", "text") for s in clean_steps):
            err_msg["steps"] = clean_steps
        if duration_ms and int(duration_ms) > 0:
            err_msg["duration_ms"] = int(duration_ms)
        fresh.setdefault("messages", []).append(err_msg)
        _chatroom_trim_history(fresh)
        _chatroom_save(fresh)
        return fresh

def _chatroom_remove_pending_user(session_id: str, request_id: str) -> None:
    """请求未完成时移除对应孤立 user turn。"""
    if not request_id:
        return
    with _chatroom_lock:
        obj = _chatroom_load(session_id)
        if obj is None:
            return
        messages = obj.get("messages", [])
        has_assistant = any(m.get("role") == "assistant" and m.get("request_id") == request_id for m in messages)
        if has_assistant:
            return
        obj["messages"] = [m for m in messages if not (m.get("role") == "user" and m.get("request_id") == request_id)]
        _chatroom_save(obj)


def _chatroom_send(session_id: str, model: str, text: str,
                   attachments: Optional[list[Dict[str, Any]]] = None) -> Dict[str, Any]:
    with _chatroom_session_lock(session_id):
        turn_started = _chatroom_now_monotonic()
        obj, text = _chatroom_prepare_user_message(session_id, model, text, attachments)
        request_id = next((
            m.get("request_id") for m in reversed(obj.get("messages", []))
            if isinstance(m, dict) and m.get("role") == "user"
        ), "")
        hint = _chatroom_handle_command(text)
        agent_state = None
        reasoning = ""
        try:
            if hint is not None:
                reply = hint
            elif callable(_chatroom_agent_callback):
                result = _chatroom_agent_callback({
                    "id": session_id,
                    "model": obj.get("model", ""),
                    "text": text,
                    "attachments": (obj.get("messages") or [{}])[-1].get("attachments") or [],
                    "persona": obj.get("persona") or "",
                    "agent_history": obj.get("_agent_history") or [],
                    "total_tokens": obj.get("_agent_total_tokens") or 0,
                    "total_calls": obj.get("_agent_total_calls") or 0,
                    "admin": bool(str(get_webui_config().get("access_token", "") or "").strip()),
                })
                if not isinstance(result, dict):
                    raise RuntimeError("聊天室 Agent 回调返回格式无效")
                reply = str(result.get("reply") or "")
                reasoning = str(result.get("reasoning") or "")
                agent_state = result
            else:
                llm_messages = _chatroom_build_llm_messages(obj, obj.get("model", ""))
                reply, reasoning = _chatroom_complete(obj.get("model", ""), llm_messages)
        except Exception as e:
            # 生成失败时保留用户消息，并把报错原因作为一条 error 气泡存进会话，
            # 刷新后仍能看到失败原因；该 error 气泡不会进 LLM 上下文。
            _chatroom_append_error(obj, str(e))
            raise
        turn_duration = max(0, int((_chatroom_now_monotonic() - turn_started) * 1000))
        obj = _chatroom_append_assistant(
            obj, reply, agent_state=agent_state,
            progress_messages=_chatroom_progress_messages(agent_state),
            reasoning=reasoning,
            duration_ms=(agent_state.get("duration_ms") if isinstance(agent_state, dict) else None) or turn_duration,
        )
        return {"reply": reply, "session": _chatroom_public(obj)}

def normalize_string_list(values: Any) -> list[str]:
    if isinstance(values, str):
        values = values.splitlines()
    if not isinstance(values, list):
        return []
    return [str(x).strip() for x in values if str(x).strip()]


def merge_string_lists(*items: Any) -> list[str]:
    """合并多个字符串列表并去重，保持原有顺序。"""
    result: list[str] = []
    seen = set()
    for values in items:
        for item in normalize_string_list(values):
            if item not in seen:
                seen.add(item)
                result.append(item)
    return result


def _normalize_webui_version(value: Any, default: str = "classic") -> str:
    text = str(value or "").strip().lower()
    if text in ("modern", "new", "v2", "新版", "现代"):
        return "modern"
    if text in ("classic", "legacy", "old", "v1", "旧版", "老版"):
        return "classic"
    return default


def get_webui_config() -> Dict[str, Any]:
    cfg = read_json(CONFIG_PATH, {})
    webui = cfg.get("WebUI") or cfg.get("webui") or {}
    return {
        "enabled": normalize_bool_config(webui.get("enabled", True), default=True),
        "host": str(webui.get("host", "127.0.0.1")),
        "port": int(webui.get("port", 8765)),
        "access_token": str(webui.get("access_token", "")),
        "ui_version": _normalize_webui_version(webui.get("ui_version", "classic")),
        "theme_preset": str(webui.get("theme_preset", "xcbot") or "xcbot"),
        "background_image": str(webui.get("background_image", "") or ""),
        "background_blur": int(float(webui.get("background_blur", 10) or 0)),
        "liquid_glass": normalize_bool_config(webui.get("liquid_glass", False), default=False),
        "disable_background_blur": normalize_bool_config(webui.get("disable_background_blur", True), default=True),
        "liquid_glass_refraction": int(float(webui.get("liquid_glass_refraction", 1) or 0)),
        "card_background_blur": int(float(webui.get("card_background_blur", 3) or 0)),
    }


def _apply_webui_runtime_update(old_cfg: Dict[str, Any], new_cfg: Dict[str, Any]):
    """在保存 WebUI 自身配置后，尽量原地热更新 WebUI 服务。"""
    old_cfg = dict(old_cfg or {})
    new_cfg = dict(new_cfg or {})

    if old_cfg == new_cfg:
        return

    def _worker():
        global _server
        try:
            # 避免在当前 HTTP 请求尚未返回时立即关闭正在处理请求的 server。
            time.sleep(0.25)
            with _webui_reconfigure_lock:
                if not new_cfg.get("enabled", True):
                    print("[WebUI] 配置已变更：已禁用，正在关闭 WebUI 服务。")
                    stop_webui()
                    return

                current_server = _server
                current_changed = (
                    current_server is None
                    or str(old_cfg.get("host", "127.0.0.1")) != str(new_cfg.get("host", "127.0.0.1"))
                    or int(old_cfg.get("port", 8765)) != int(new_cfg.get("port", 8765))
                )

                if current_changed:
                    print(
                        "🌐 WebUI 配置已变更，正在热更新监听："
                        f"{old_cfg.get('host', '127.0.0.1')}:{old_cfg.get('port', 8765)} -> "
                        f"{new_cfg.get('host', '127.0.0.1')}:{new_cfg.get('port', 8765)}"
                    )
                    stop_webui()
                    start_webui(
                        host=str(new_cfg.get("host", "127.0.0.1")),
                        port=int(new_cfg.get("port", 8765)),
                        on_config_saved=_config_saved_callback,
                    )
                else:
                    print("[WebUI] 配置已热更新：访问参数已立即生效。")
        except Exception as e:
            print(f"WebUI 自身热更新失败: {e}")

    threading.Thread(target=_worker, name="XcBot-WebUI-HotUpdate", daemon=True).start()


def set_connection_status(state: str, text: str = "", detail: str = "") -> None:
    """供 main.py 更新 OneBot / Hyper 连接状态，WebUI 通过 /api/ui-state 异步展示。"""
    global _connection_status
    state = str(state or "unknown").strip() or "unknown"
    default_text = {
        "starting": "正在启动",
        "connecting": "连接中",
        "connected": "已连接",
        "disconnected": "已断开",
        "failed": "连接失败",
        "stopped": "已停止",
        "unknown": "未知状态",
    }.get(state, state)
    _connection_status = {
        "state": state,
        "text": str(text or default_text),
        "detail": str(detail or ""),
        "updated_at": int(time.time()),
    }


def config_fingerprint(cfg: Dict[str, Any]) -> str:
    try:
        raw = json.dumps(cfg, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except Exception:
        raw = str(cfg)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def collect_agent_tools(cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """把 config.json 的 Agent.tools 与 AGENT_TOOL_META 默认值合并。

    只认 meta 里声明过的工具名：config 里的陌生键（旧版残留或手改错）直接忽略，
    避免 WebUI 渲染出一个后端根本没注册的工具开关。
    """
    raw = deep_get(cfg, "Agent.tools", {})
    if not isinstance(raw, dict):
        raw = {}
    merged = {}
    for meta in AGENT_TOOL_META:
        name = meta["key"]
        item = raw.get(name, {})
        if not isinstance(item, dict):
            item = {}
        level = str(item.get("level", "") or "").strip()
        merged[name] = {
            "enabled": normalize_bool_config(
                item.get("enabled", meta["default_enabled"]), default=meta["default_enabled"]
            ),
            "level": level if level in ("user", "admin") else meta["level"],
        }
    return merged


MCP_CONFIG_PATH = BASE_DIR / "data" / "mcp_server.json"

# main.py 启动后注入，用于在 WebUI 里触发 MCP 重连（重连要在机器人的事件循环里跑）
_mcp_reload_hook = None


def set_mcp_reload_hook(hook) -> None:
    global _mcp_reload_hook
    _mcp_reload_hook = hook


def read_mcp_servers() -> Dict[str, Any]:
    data = read_json(MCP_CONFIG_PATH, {})
    servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
    return servers if isinstance(servers, dict) else {}


def save_mcp_servers(servers: Dict[str, Any]) -> None:
    cleaned = {}
    for name, cfg in servers.items():
        name = str(name or "").strip()
        if not name or name.startswith("_") or not isinstance(cfg, dict):
            continue
        url = str(cfg.get("url", "") or "").strip()
        command = str(cfg.get("command", "") or "").strip()
        if not url and not command:
            # 两者都空是 WebUI 的占位行，保存时丢弃
            continue
        item = {"enabled": normalize_bool_config(cfg.get("enabled", True), default=True)}
        if url:
            item["url"] = url
            if isinstance(cfg.get("headers"), dict):
                item["headers"] = {str(k): str(v) for k, v in cfg["headers"].items()}
        else:
            item["command"] = command
            args = cfg.get("args", [])
            item["args"] = [str(x) for x in args if str(x).strip()] if isinstance(args, list) else []
            if isinstance(cfg.get("env"), dict):
                item["env"] = {str(k): str(v) for k, v in cfg["env"].items()}
        cleaned[name] = item
    write_json(MCP_CONFIG_PATH, {"mcpServers": cleaned})


def get_mcp_state() -> Dict[str, Any]:
    try:
        import bot.agent_mcp as agent_mcp
        available, reason = agent_mcp.is_available()
        registered = agent_mcp.registered_tool_names()
    except Exception as e:
        available, reason, registered = False, f"MCP 模块加载失败：{e}", []
    return {
        "available": available,
        "error": reason,
        "servers": read_mcp_servers(),
        "registered_tools": registered,
        "config_path": str(MCP_CONFIG_PATH),
    }


def reload_mcp_servers() -> str:
    if not callable(_mcp_reload_hook):
        return "机器人主程序尚未就绪，无法重连 MCP。请稍后再试或重启机器人。"
    try:
        return str(_mcp_reload_hook() or "已触发 MCP 重连，请稍后刷新查看结果。")
    except Exception as e:
        return f"触发 MCP 重连失败：{e}"


def collect_config_bundle() -> Dict[str, Any]:
    cfg = read_json(CONFIG_PATH, {})
    features = dict(DEFAULT_FEATURE_SWITCHES)
    legacy_quote = cfg.get("split_reply_quote", {})
    if isinstance(legacy_quote, dict) and "default_enabled" in legacy_quote:
        features["split_reply_quote"] = normalize_bool_config(legacy_quote["default_enabled"], default=True)
    raw_features = cfg.get("FeatureSwitches", {})
    if isinstance(raw_features, dict):
        for key in list(features.keys()):
            if key in raw_features:
                features[key] = normalize_bool_config(raw_features.get(key), default=features[key])
    owner_users = normalize_string_list(cfg.get("owner", []))
    root_users = normalize_string_list(deep_get(cfg, "Others.ROOT_User", []))
    # WebUI 中“管理用户”是唯一入口；如果历史配置里 owner / ROOT_User 不一致，优先保留 owner，
    # 同时合并 ROOT_User，避免旧字段把刚保存的页面值覆盖成空或旧值。
    manage_users = merge_string_lists(owner_users, root_users)
    super_users = manage_users[:]
    blacklist_file = normalize_string_list(cfg.get("black_list", []))
    return {
        "config_json": cfg,
        "feature_switches": features,
        "feature_meta": FEATURE_META,
        "agent_tools": collect_agent_tools(cfg),
        # 只下发要展示的工具：隐藏工具（只读查询、只作用于当前会话的操作）
        # 既不出现在页面上，也不写进 config.json
        "agent_tool_meta": [{**m, "members": card_members(m["key"])} for m in visible_tools()],
        "agent_tool_groups": AGENT_TOOL_GROUPS,
        "ui_schema": build_ui_schema(cfg),
        "super_users": super_users,
        "manage_users": manage_users,
        "blacklist_file": blacklist_file,
        "paths": {
            "config_json": str(CONFIG_PATH),
            "runtime_log": str(LOG_FILE),
        },
        "config_fingerprint": config_fingerprint(cfg),
    }


def _merge_config_patch(existing: dict, incoming: dict) -> dict:
    result = copy.deepcopy(existing)
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_config_patch(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _safe_plugin_config_name(name) -> bool:
    # 这些名称也用于以点分隔的表单路径和 JS 处理函数。
    return isinstance(name, str) and bool(re.fullmatch(r"[\w-]+", name))


def _validate_schema_value(value, spec: dict, path: str) -> None:
    typ = str(spec.get("type", "string")).lower()
    valid = True
    if typ in {"bool", "boolean"}:
        valid = isinstance(value, bool)
    elif typ in {"number", "int", "integer", "float", "range"}:
        try:
            valid = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            valid = False
        if valid and typ in {"int", "integer"}:
            valid = float(value).is_integer()
        if valid:
            valid = (spec.get("min") is None or value >= spec["min"]) and (spec.get("max") is None or value <= spec["max"])
    elif typ in {"list", "array"}:
        valid = isinstance(value, list) and all(isinstance(x, str) for x in value)
        if valid and isinstance(spec.get("items"), dict):
            for item in value:
                _validate_schema_value(item, spec["items"], path)
    elif typ in {"string", "text", "textarea", "password", "select"}:
        valid = isinstance(value, str)
    if not valid:
        raise ValueError(f"{path} 的类型或取值范围无效")
    options = spec.get("options")
    if isinstance(options, list) and options:
        selected = value if typ in {"list", "array"} else [value]
        if any(item not in options for item in selected):
            raise ValueError(f"{path} 不在可选值中")


def _validate_plugin_configs(cfg: dict, existing: dict) -> None:
    if "PluginConfigs" not in cfg:
        return
    configs = cfg["PluginConfigs"]
    if not isinstance(configs, dict):
        raise ValueError("PluginConfigs 必须是对象")
    schemas = _collect_plugin_schemas()
    old_configs = existing.get("PluginConfigs", {})
    old_configs = old_configs if isinstance(old_configs, dict) else {}
    for name, values in configs.items():
        if not _safe_plugin_config_name(name) or not isinstance(values, dict):
            if name in old_configs and values == old_configs[name]:
                continue
            raise ValueError("插件配置名称或内容无效")
        schema = schemas.get(name, {}).get("schema", {})
        old_values = old_configs.get(name, {})
        old_values = old_values if isinstance(old_values, dict) else {}
        for key, value in values.items():
            if key in schema and isinstance(schema[key], dict):
                _validate_schema_value(value, schema[key], f"PluginConfigs.{name}.{key}")
            elif key in old_values and value == old_values[key] and type(value) is type(old_values[key]):
                continue
            if not _safe_plugin_config_name(key):
                raise ValueError("插件配置字段名称无效")


def _validate_proactive_config(raw) -> None:
    if not isinstance(raw, dict):
        raise ValueError("ProactiveReply 必须是对象")
    for kind in ("group", "private"):
        if kind in raw and not isinstance(raw[kind], dict):
            raise ValueError(f"ProactiveReply.{kind} 必须是对象")
        section = raw.get(kind, {})
        if "observation" in section and not isinstance(section["observation"], dict):
            raise ValueError(f"ProactiveReply.{kind}.observation 必须是对象")
    missing = object()
    for section in build_ui_schema({}):
        for spec in section.get("fields", []):
            path = spec["path"]
            if not path.startswith("ProactiveReply."):
                continue
            value = deep_get({"ProactiveReply": raw}, path, missing)
            if value is not missing and spec["type"] != "list":
                _validate_schema_value(value, spec, path)
            # QQ 号列表及 observation 跨字段约束由真实 normalize_config 校验并归一化。


# ==================== 角色生活（运行时由 main 注册） ====================
# webui 不 import main，也不自己启动生活引擎。main 绑定账号后调用
# set_role_life_runtime(...) 注入一组可调用对象；独立 WebUI 没有注入时
# 页面必须显示“只读/待连接”，不能假装生成成功。
_role_life_runtime: Any = None
_role_life_runtime_lock = threading.Lock()

ROLE_LIFE_ACTIONS = frozenset({
    "enqueue", "retry", "regenerate_plan", "clear",
    "upsert_plan_item", "delete_plan_item", "trigger_activity",
    "update_experience", "delete_experience", "add_life_note", "delete_life_note",
})
ROLE_LIFE_JOB_KINDS = frozenset({"plan", "activity", "diary", "dream", "maintenance"})
_ROLE_LIFE_ACCOUNT_RE = re.compile(r"^(?:global|[1-9][0-9]{0,19})$")
_ROLE_LIFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_local_role_life_engine = None
_local_role_life_lock = threading.Lock()


class RoleLifeUnavailableError(Exception):
    """临时读取失败（运行时/磁盘）：可重试，不代表数据损坏。"""


def set_role_life_runtime(runtime) -> None:
    """main 启动时注入；退出时传 None。"""
    global _role_life_runtime
    with _role_life_runtime_lock:
        _role_life_runtime = runtime if runtime else None


def get_role_life_runtime():
    with _role_life_runtime_lock:
        return _role_life_runtime


def _get_local_role_life_runtime() -> Dict[str, Any]:
    """独立 WebUI 模式下使用的本地 RoleLife 运行时：支持直接读写本地生活档案与手动管理。"""
    global _local_role_life_engine
    rl_mod = _role_life_module()
    from bot.role_life_store import (
        GLOBAL_ACCOUNT,
        GLOBAL_ROLE,
        RoleLifeConflict,
        RoleLifeCorruptError,
        RoleLifeStore,
        migrate_legacy_global_state,
    )

    from bot import role_life_store as _rls
    data_dir_key = str(getattr(_rls, "DATA_DIR", ""))
    with _local_role_life_lock:
        if (_local_role_life_engine is None
                or getattr(_local_role_life_engine, "_webui_data_dir", None) != data_dir_key):
            store = RoleLifeStore()
            try:
                migrate_legacy_global_state(store)
            except Exception:
                pass

            def _cfg_getter():
                raw = read_json(CONFIG_PATH, {})
                return _role_life_section_from_config(raw if isinstance(raw, dict) else {})

            def _others_getter():
                raw = read_json(CONFIG_PATH, {})
                others = raw.get("Others") if isinstance(raw, dict) else {}
                return others if isinstance(others, dict) else {}

            def _bot_name_getter():
                others = _others_getter()
                return str(others.get("bot_name") or "")

            async def _noop_generate(_job, _reserve):
                return None

            eng = rl_mod.RoleLifeEngine(
                store,
                config_getter=_cfg_getter,
                persona_getter=_others_getter,
                bot_name=_bot_name_getter,
                generate=_noop_generate,
            )
            eng.bind_account(GLOBAL_ACCOUNT, 1)
            eng._webui_data_dir = data_dir_key
            _local_role_life_engine = eng
        engine = _local_role_life_engine

    def _crud_error(exc: Exception, *, job: bool = False) -> Dict[str, Any]:
        msg = str(exc)[:200]
        if isinstance(exc, ValueError):
            err_type = "validation"
        elif isinstance(exc, RoleLifeConflict):
            err_type = "conflict"
            if not msg or msg.isascii():
                msg = "页面状态已更新，请刷新后重试"
        elif isinstance(exc, (OSError, RoleLifeCorruptError)):
            err_type = "storage"
        else:
            err_type = "storage"
        base: Dict[str, Any] = {"job_id": None} if job else {"ok": False}
        base.update({"error": msg, "error_type": err_type})
        return base

    def _need_main(*_a, **_kw) -> Dict[str, Any]:
        return {
            "job_id": None,
            "error": "当前仅启动了 WebUI，请先启动主程序后再触发模型生成",
            "error_type": "unavailable",
        }

    def status(account: str = GLOBAL_ACCOUNT, role_id: str = GLOBAL_ROLE) -> Dict[str, Any]:
        return engine.status(GLOBAL_ACCOUNT, GLOBAL_ROLE)

    def records(account: str = GLOBAL_ACCOUNT, role_id: str = GLOBAL_ROLE,
                kind: str = "experiences", page: int = 1, page_size: int = 20) -> Dict[str, Any]:
        return engine.list_records(GLOBAL_ACCOUNT, GLOBAL_ROLE, str(kind),
                                   page=int(page or 1), page_size=int(page_size or 20))

    def accounts() -> Dict[str, Any]:
        return {"current": GLOBAL_ACCOUNT, "known": [GLOBAL_ACCOUNT],
                "roles": {GLOBAL_ACCOUNT: [GLOBAL_ROLE]}}

    def clear(account, role_id, request_id, expected_revision, expected_epoch,
              expected_state_version, allow_corrupt: bool = False) -> Dict[str, Any]:
        try:
            ok = engine.clear_role(
                GLOBAL_ACCOUNT, GLOBAL_ROLE, request_id=str(request_id or ""),
                expected_revision=str(expected_revision or ""),
                expected_epoch=None if expected_epoch is None else int(expected_epoch),
                expected_state_version=None if expected_state_version is None else int(expected_state_version),
                allow_corrupt=bool(allow_corrupt),
            )
            return {"ok": bool(ok), "error": "" if ok else "未能清空：页面状态已更新，请刷新后重试"}
        except Exception as exc:
            return _crud_error(exc)

    def upsert_plan_item(account, role_id, params, request_id, expected_revision,
                         expected_epoch, expected_state_version) -> Dict[str, Any]:
        p = params if isinstance(params, dict) else {}
        try:
            item = engine.upsert_plan_item(
                GLOBAL_ACCOUNT, GLOBAL_ROLE,
                item_id=str(p.get("item_id") or ""),
                title=str(p.get("title") or ""),
                purpose=str(p.get("purpose") or ""),
                start_hhmm=str(p.get("start") or ""),
                end_hhmm=str(p.get("end") or ""),
                date=str(p.get("date") or ""),
                request_id=str(request_id or ""),
                expected_revision=str(expected_revision or ""),
                expected_epoch=None if expected_epoch is None else int(expected_epoch),
                expected_state_version=None if expected_state_version is None else int(expected_state_version),
            )
            return {"ok": True, "item": item}
        except Exception as exc:
            return _crud_error(exc)

    def delete_plan_item(account, role_id, item_id, request_id, expected_revision,
                         expected_epoch, expected_state_version) -> Dict[str, Any]:
        try:
            ok = engine.delete_plan_item(
                GLOBAL_ACCOUNT, GLOBAL_ROLE, item_id=str(item_id or ""),
                request_id=str(request_id or ""),
                expected_revision=str(expected_revision or ""),
                expected_epoch=None if expected_epoch is None else int(expected_epoch),
                expected_state_version=None if expected_state_version is None else int(expected_state_version),
            )
            return {"ok": bool(ok), "error": "" if ok else "删除失败"}
        except Exception as exc:
            return _crud_error(exc)

    def update_experience(account, role_id, params, request_id, expected_revision,
                          expected_epoch, expected_state_version) -> Dict[str, Any]:
        p = params if isinstance(params, dict) else {}
        try:
            exp = engine.update_experience(
                GLOBAL_ACCOUNT, GLOBAL_ROLE,
                experience_id=str(p.get("experience_id") or ""),
                plan_item_id=str(p.get("plan_item_id") or ""),
                text=str(p.get("text") or ""),
                request_id=str(request_id or ""),
                expected_revision=str(expected_revision or ""),
                expected_epoch=None if expected_epoch is None else int(expected_epoch),
                expected_state_version=None if expected_state_version is None else int(expected_state_version),
            )
            return {"ok": True, "experience": exp}
        except Exception as exc:
            return _crud_error(exc)

    def delete_experience(account, role_id, experience_id, request_id, expected_revision,
                          expected_epoch, expected_state_version) -> Dict[str, Any]:
        try:
            ok = engine.delete_experience(
                GLOBAL_ACCOUNT, GLOBAL_ROLE, experience_id=str(experience_id or ""),
                request_id=str(request_id or ""),
                expected_revision=str(expected_revision or ""),
                expected_epoch=None if expected_epoch is None else int(expected_epoch),
                expected_state_version=None if expected_state_version is None else int(expected_state_version),
            )
            return {"ok": bool(ok), "error": "" if ok else "删除失败"}
        except Exception as exc:
            return _crud_error(exc)

    def add_life_note(account, role_id, text, request_id, expected_revision,
                      expected_epoch, expected_state_version) -> Dict[str, Any]:
        try:
            note = engine.add_life_note(
                GLOBAL_ACCOUNT, GLOBAL_ROLE, str(text or ""), source="manual",
                request_id=str(request_id or ""),
                expected_revision=str(expected_revision or ""),
                expected_epoch=None if expected_epoch is None else int(expected_epoch),
                expected_state_version=None if expected_state_version is None else int(expected_state_version),
            )
            return {"ok": True, "note": note}
        except Exception as exc:
            return _crud_error(exc)

    def delete_life_note(account, role_id, note_id, request_id, expected_revision,
                         expected_epoch, expected_state_version) -> Dict[str, Any]:
        try:
            ok = engine.delete_life_note(
                GLOBAL_ACCOUNT, GLOBAL_ROLE, note_id=str(note_id or ""),
                request_id=str(request_id or ""),
                expected_revision=str(expected_revision or ""),
                expected_epoch=None if expected_epoch is None else int(expected_epoch),
                expected_state_version=None if expected_state_version is None else int(expected_state_version),
            )
            return {"ok": bool(ok), "error": "" if ok else "删除失败"}
        except Exception as exc:
            return _crud_error(exc)

    return {
        "status": status, "records": records, "accounts": accounts,
        "connected": lambda: True,
        "clear": clear,
        "upsert_plan_item": upsert_plan_item,
        "delete_plan_item": delete_plan_item,
        "update_experience": update_experience,
        "delete_experience": delete_experience,
        "add_life_note": add_life_note,
        "delete_life_note": delete_life_note,
        "enqueue": _need_main,
        "retry": _need_main,
        "regenerate_plan": _need_main,
        "trigger_activity": _need_main,
    }


def _effective_role_life_runtime() -> Tuple[Any, bool]:
    """优先主程序运行时；未启动主程序时降级到本地只/写存储引擎。"""
    rt = get_role_life_runtime()
    if rt is not None:
        return rt, True
    return _get_local_role_life_runtime(), False


def _role_life_call(runtime, name: str, *args, **kwargs):
    if runtime is None:
        raise RuntimeError("角色生活运行时未连接")
    if isinstance(runtime, dict):
        fn = runtime.get(name)
    else:
        fn = getattr(runtime, name, None)
    if not callable(fn):
        raise RuntimeError(f"角色生活运行时不支持 {name}")
    return fn(*args, **kwargs)


def _role_life_enqueue_call(runtime, account, role_id, kind, request_id,
                            revision, epoch, state_version, args):
    """单一最终契约：`enqueue(..., args=None)`（main 的闭包已固定该签名）。"""
    if runtime is None:
        raise RuntimeError("角色生活运行时未连接")
    target = runtime.get("enqueue") if isinstance(runtime, dict) else getattr(runtime, "enqueue", None)
    if not callable(target):
        raise RuntimeError("角色生活运行时不支持 enqueue")
    return target(account, role_id, kind, request_id, revision, epoch,
                  state_version, args=args)


def _role_life_module():
    from bot import role_life as module
    return module


def _role_life_section_from_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    raw = cfg.get("RoleLife") if isinstance(cfg, dict) else None
    rl_mod = _role_life_module()
    try:
        return rl_mod.resolve_global_config(raw)
    except Exception:
        return copy.deepcopy(getattr(rl_mod, "DEFAULT_ROLE_CONFIG", {}))


def _role_life_active_persona_name(cfg: Dict[str, Any]) -> str:
    """返回当前生效的人格显示名，供角色生活顶栏展示。"""
    others = cfg.get("Others") if isinstance(cfg, dict) else {}
    if not isinstance(others, dict):
        return "默认人设"
    active_id = str(others.get("active_personality_preset") or "").strip()
    presets = others.get("personality_presets", [])
    if active_id and isinstance(presets, list):
        for item in presets:
            if isinstance(item, dict) and str(item.get("id") or "").strip() == active_id:
                name = str(item.get("name") or "").strip()
                if name:
                    return name
    bot_disp = str(others.get("bot_name") or "").strip()
    return bot_disp or "默认人设"


def collect_role_life_presets(cfg: Dict[str, Any]) -> list[Dict[str, str]]:
    """可选人格：只下发 id 与显示名，不下发人设正文。"""
    others = cfg.get("Others") if isinstance(cfg, dict) else {}
    presets = others.get("personality_presets", []) if isinstance(others, dict) else []
    out: list[Dict[str, str]] = []
    seen = set()
    for item in presets if isinstance(presets, list) else []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id", "") or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        out.append({"id": pid, "name": str(item.get("name", "") or pid)})
    return out


def collect_enabled_chat_models(cfg: Dict[str, Any]) -> list[Dict[str, str]]:
    """沿用已配置的对话模型（提供商/模型），供“生活模型”下拉选择。"""
    others = cfg.get("Others") if isinstance(cfg, dict) else {}
    providers = others.get("llm_providers", []) if isinstance(others, dict) else []
    out: list[Dict[str, str]] = []
    for provider in providers if isinstance(providers, list) else []:
        if not isinstance(provider, dict):
            continue
        pid = str(provider.get("id", "") or "").strip()
        for model in provider.get("models", []) if isinstance(provider.get("models"), list) else []:
            if not isinstance(model, dict):
                continue
            name = str(model.get("name", "") or "").strip()
            if not pid or not name or model.get("enabled") is False:
                continue
            out.append({"provider_id": pid, "model": name, "label": f"{pid}/{name}"})
    return out


def _role_life_account_snapshot(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """当前账号与已配置角色。运行时不猜账号，独立 WebUI 只读已有配置。"""
    runtime = get_role_life_runtime()
    current = ""
    known: list[str] = []
    roles: Dict[str, list[str]] = {}
    connected = False
    if runtime is not None:
        try:
            connected = bool(_role_life_call(runtime, "connected"))
        except Exception:
            connected = False
        if connected:
            try:
                data = _role_life_call(runtime, "accounts") or {}
            except Exception:
                data = {}
            if isinstance(data, dict):
                current = str(data.get("current") or "").strip()
                known = [str(x) for x in (data.get("known") or []) if str(x or "").strip()]
                raw_roles = data.get("roles")
                if isinstance(raw_roles, dict):
                    for account, items in raw_roles.items():
                        roles[str(account)] = [str(x) for x in (items or []) if str(x or "").strip()]
    section = _role_life_section_from_config(cfg)
    for account, by_role in (section.get("roles") or {}).items():
        if account not in known:
            known.append(account)
        bucket = roles.setdefault(account, [])
        for role_id in by_role:
            if role_id not in bucket:
                bucket.append(role_id)
    if current and current not in known:
        known.append(current)
    if current:
        # 在线账号允许为任意现有人格预设开启生活；已有配置角色始终保留。
        bucket = roles.setdefault(current, [])
        for preset in collect_role_life_presets(cfg):
            if preset["id"] not in bucket:
                bucket.append(preset["id"])
    return {"connected": connected, "current": current,
            "known": known, "roles": roles}


def _role_life_valid_role(cfg: Dict[str, Any], account: str, role_id: str) -> bool:
    """角色必须是现有人格预设，或已有独立生活配置的旧角色。"""
    if not role_id or len(role_id) > 64:
        return False
    if any(p["id"] == role_id for p in collect_role_life_presets(cfg)):
        return True
    section = _role_life_section_from_config(cfg)
    return role_id in ((section.get("roles") or {}).get(account) or {})


def _role_life_selected_status(account: str = "global", role_id: str = "default") -> Dict[str, Any] | None:
    """读取统一角色生活状态。

    只有引擎明确返回 `corrupt=True` 才算数据损坏；临时运行时异常/磁盘错误
    一律标记 `read_error`，页面不能把它显示成“损坏”并诱导用户清空。
    """
    runtime, _running = _effective_role_life_runtime()
    acct = str(account or "").strip() or "global"
    rid = str(role_id or "").strip() or "default"
    try:
        data = _role_life_call(runtime, "status", acct, rid)
    except Exception as exc:
        return {"read_error": f"读取失败：{exc}", "available": False,
                "corrupt": False, "account": acct, "role_id": rid}
    if not isinstance(data, dict):
        return {"read_error": "读取失败：状态返回格式无效", "available": False,
                "corrupt": False, "account": acct, "role_id": rid}
    return data


def _role_life_experiences_page(account: str, role_id: str, kinds: set[str],
                                page: int, page_size: int,
                                state_version: int = 0) -> Dict[str, Any]:
    """按 kind 过滤 experiences 后分页。"""
    runtime, _running = _effective_role_life_runtime()
    acct = str(account or "").strip() or "global"
    rid = str(role_id or "").strip() or "default"
    cache_key = (id(runtime), acct, rid, state_version,
                 tuple(sorted(kinds)), page, page_size)
    now = time.time()
    with _role_life_runtime_lock:
        cached = _ROLE_LIFE_RECORD_CACHE.get(cache_key)
        if cached and now - cached[0] < 20:
            return copy.deepcopy(cached[1])
    collected: list[Dict[str, Any]] = []
    page_no = 1
    while page_no <= 8:
        data = _role_life_call(runtime, "records", acct, rid, "experiences",
                               page_no, 50) or {}
        if data.get("corrupt") or data.get("read_error"):
            return data
        items = data.get("items") or []
        for item in items:
            if isinstance(item, dict) and str(item.get("kind") or "") in kinds:
                collected.append(item)
        pages = int(data.get("pages") or 1)
        if page_no >= pages or not items:
            break
        page_no += 1
    pages_total = max(1, (len(collected) + page_size - 1) // page_size)
    clamped_page = max(1, min(page, pages_total))
    result = {"items": collected[(clamped_page - 1) * page_size: clamped_page * page_size],
              "page": clamped_page, "page_size": page_size, "total": len(collected),
              "pages": pages_total}
    with _role_life_runtime_lock:
        if len(_ROLE_LIFE_RECORD_CACHE) > 64:
            _ROLE_LIFE_RECORD_CACHE.clear()
        _ROLE_LIFE_RECORD_CACHE[cache_key] = (now, copy.deepcopy(result))
    return result


_ROLE_LIFE_RECORD_CACHE: Dict[Any, Tuple[float, Dict[str, Any]]] = {}


def _role_life_records_for_route(runtime, account: str, role_id: str, kind: str,
                                 page: int, page_size: int) -> Dict[str, Any]:
    """GET /api/role-life/records 的真实分发逻辑（可独立测试）。

    - 临时读取异常 → RoleLifeUnavailableError（路由 503，可重试）。
    - 真损坏 → 直接返回 corrupt 响应，不读 records、不命中旧缓存
      （损坏状态没有 state_version，旧缓存会泄露损坏前内容）。
    - 正常 → 按真实 state_version 走分页缓存。
    """
    if kind in ("activity", "diary", "dream", "experiences"):
        status = _role_life_selected_status(account, role_id) or {}
        if status.get("read_error"):
            raise RoleLifeUnavailableError(str(status["read_error"]))
        if status.get("corrupt"):
            return {"items": [], "page": page, "page_size": page_size, "total": 0,
                    "pages": 1, "corrupt": True,
                    "error": str(status.get("error") or "状态文件损坏或身份不符")}
        kinds = ({kind} if kind != "experiences"
                 else {"activity", "diary", "dream"})
        return _role_life_experiences_page(account, role_id, kinds, page,
                                           page_size,
                                           int(status.get("state_version") or 0))
    return _role_life_call(runtime, "records", account, role_id, kind, page, page_size)


def collect_role_life_state(account: str = "", role_id: str = "") -> Dict[str, Any]:
    """页面一次性拉取统一全局角色生活配置与当前状态（不依赖 QQ 连接）。"""
    from bot.role_life_store import GLOBAL_ACCOUNT, GLOBAL_ROLE
    cfg = read_json(CONFIG_PATH, {})
    if not isinstance(cfg, dict):
        cfg = {}
    role_cfg = _role_life_section_from_config(cfg)
    _rt, runtime_running = _effective_role_life_runtime()
    status = _role_life_selected_status(GLOBAL_ACCOUNT, GLOBAL_ROLE)
    active_persona_name = _role_life_active_persona_name(cfg)
    return {
        "connected": True,
        "runtime_running": bool(runtime_running),
        "current_account": GLOBAL_ACCOUNT,
        "known_accounts": [GLOBAL_ACCOUNT],
        "roles": {GLOBAL_ACCOUNT: [GLOBAL_ROLE]},
        "account": GLOBAL_ACCOUNT,
        "role_id": GLOBAL_ROLE,
        "active_persona_name": active_persona_name,
        "editable": True,
        "read_only_reason": "",
        "presets": collect_role_life_presets(cfg),
        "models": collect_enabled_chat_models(cfg),
        "default_config": copy.deepcopy(
            getattr(_role_life_module(), "DEFAULT_ROLE_CONFIG", {})),
        "config": copy.deepcopy(role_cfg),
        "config_revision": _role_life_module().config_revision(role_cfg),
        "status": status,
    }


def _role_life_require_online(account: str = "", role_id: str = ""):
    """统一全局角色生活不再依赖 QQ 连接，始终允许在本地管理。"""
    from bot.role_life_store import GLOBAL_ACCOUNT
    text = str(account or "").strip() or GLOBAL_ACCOUNT
    if not _ROLE_LIFE_ACCOUNT_RE.match(text):
        raise ValueError("账号标识无效")
    return GLOBAL_ACCOUNT


def _role_life_require_versions(payload: Dict[str, Any]) -> Tuple[str, int, int, str]:
    request_id = str(payload.get("request_id", "") or "").strip()
    if not _ROLE_LIFE_REQUEST_ID_RE.match(request_id):
        raise ValueError("请求参数无效，请刷新页面后重试")
    revision = str(payload.get("expected_revision", "") or "").strip()
    if not revision:
        raise ValueError("页面状态信息不完整，请刷新页面后重试")
    try:
        epoch = payload.get("expected_epoch")
        state_version = payload.get("expected_state_version")
        if epoch is None or state_version is None:
            raise ValueError
        epoch = int(epoch)
        state_version = int(state_version)
        if epoch < 0 or state_version < 0:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("页面状态信息不完整，请刷新页面后重试") from None
    return request_id, epoch, state_version, revision


def _raise_role_life_action_error(result: Any, fallback: str) -> None:
    """将核心运行时的失败结果按 error_type 映射为对应 HTTP 语义异常。"""
    if isinstance(result, dict):
        msg = str(result.get("error") or "").strip() or fallback
        err_type = str(result.get("error_type") or "").strip().lower()
        if err_type == "validation":
            raise ValueError(msg)
        if err_type == "permission":
            raise PermissionError(msg)
        if err_type in ("storage", "unavailable"):
            raise RoleLifeUnavailableError(msg)
    else:
        msg = fallback
    raise RuntimeError(msg)


def role_life_action(payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST 入口：统一全局角色生活写操作（不依赖 QQ 连接）。"""
    from bot.role_life_store import GLOBAL_ACCOUNT, GLOBAL_ROLE
    payload = payload if isinstance(payload, dict) else {}
    action = str(payload.get("action", "") or "").strip()
    if action not in ROLE_LIFE_ACTIONS:
        raise ValueError("不支持该操作")
    account = GLOBAL_ACCOUNT
    role_id = GLOBAL_ROLE
    runtime, _running = _effective_role_life_runtime()
    status = _role_life_selected_status(account, role_id) or {}
    if status.get("read_error"):
        # 临时读取异常：没有可信版本可回传，拒绝写操作（可重试），
        # 也不能走“损坏→清空”路径，避免用户误清数据。
        raise RoleLifeUnavailableError(str(status["read_error"]))
    corrupt = bool(status.get("corrupt"))
    request_id = str(payload.get("request_id", "") or "").strip()
    if not _ROLE_LIFE_REQUEST_ID_RE.match(request_id):
        raise ValueError("请求参数无效，请刷新页面后重试")
    if corrupt:
        # 损坏状态没有可校验的 revision/epoch/state_version：只有“清空重建”
        # 且页面已二次确认（allow_corrupt）才允许；仍必须带幂等 ID。
        if action != "clear" or not bool(payload.get("allow_corrupt")):
            raise PermissionError("当前状态文件已损坏，请先清空重建后再操作")
        result = _role_life_call(runtime, "clear", account, role_id, request_id,
                                 "", None, None, True)
        ok = bool(result.get("ok")) if isinstance(result, dict) else bool(result)
        if not ok:
            _raise_role_life_action_error(result, "清空失败：无法写入状态文件，请检查目录权限后重试")
        return {"ok": True, "job_id": None}
    request_id, epoch, state_version, revision = _role_life_require_versions(payload)
    if action == "clear":
        result = _role_life_call(runtime, "clear", account, role_id, request_id,
                                 revision, epoch, state_version, False)
        ok = bool(result.get("ok")) if isinstance(result, dict) else bool(result)
        if not ok:
            _raise_role_life_action_error(result, "清空失败：页面状态已更新，请刷新后重试")
        return {"ok": True, "job_id": None}
    if action == "upsert_plan_item":
        params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
        result = _role_life_call(runtime, "upsert_plan_item", account, role_id, params,
                                 request_id, revision, epoch, state_version)
        if not (isinstance(result, dict) and result.get("ok")):
            _raise_role_life_action_error(result, "保存日程失败")
        return {"ok": True, "item": result.get("item")}
    if action == "delete_plan_item":
        item_id = str(payload.get("item_id", "") or "").strip()
        if not item_id or len(item_id) > 80:
            raise ValueError("未指定有效的日程项")
        result = _role_life_call(runtime, "delete_plan_item", account, role_id, item_id,
                                 request_id, revision, epoch, state_version)
        if not (isinstance(result, dict) and result.get("ok")):
            _raise_role_life_action_error(result, "删除日程失败")
        return {"ok": True}
    if action == "update_experience":
        params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
        result = _role_life_call(runtime, "update_experience", account, role_id, params,
                                 request_id, revision, epoch, state_version)
        if not (isinstance(result, dict) and result.get("ok")):
            _raise_role_life_action_error(result, "保存记录失败")
        return {"ok": True, "experience": result.get("experience")}
    if action == "delete_experience":
        exp_id = str(payload.get("experience_id", "") or "").strip()
        if not exp_id or len(exp_id) > 80:
            raise ValueError("未指定有效的记录项")
        result = _role_life_call(runtime, "delete_experience", account, role_id, exp_id,
                                 request_id, revision, epoch, state_version)
        if not (isinstance(result, dict) and result.get("ok")):
            _raise_role_life_action_error(result, "删除记录失败")
        return {"ok": True}
    if action == "add_life_note":
        text = str(payload.get("text", "") or "").strip()
        if not text:
            raise ValueError("备注内容不能为空")
        result = _role_life_call(runtime, "add_life_note", account, role_id, text,
                                 request_id, revision, epoch, state_version)
        if not (isinstance(result, dict) and result.get("ok")):
            _raise_role_life_action_error(result, "添加备注失败")
        return {"ok": True, "note": result.get("note")}
    if action == "delete_life_note":
        note_id = str(payload.get("note_id", "") or "").strip()
        if not note_id or len(note_id) > 80:
            raise ValueError("未指定有效的备注项")
        result = _role_life_call(runtime, "delete_life_note", account, role_id, note_id,
                                 request_id, revision, epoch, state_version)
        if not (isinstance(result, dict) and result.get("ok")):
            _raise_role_life_action_error(result, "删除备注失败")
        return {"ok": True}
    if not status.get("enabled"):
        raise PermissionError("请先打开页面顶部的「角色生活总开关」并保存设置")
    if action == "enqueue":
        kind = str(payload.get("kind", "") or "").strip()
        if kind not in ROLE_LIFE_JOB_KINDS:
            raise ValueError("不支持的任务类型")
        args = payload.get("args") if isinstance(payload.get("args"), dict) else None
        result = _role_life_enqueue_call(runtime, account, role_id, kind,
                                         request_id, revision, epoch,
                                         state_version, args)
    elif action == "trigger_activity":
        item_id = str(payload.get("item_id", "") or "").strip()
        if not item_id or len(item_id) > 80:
            raise ValueError("未指定有效的日程项")
        result = _role_life_call(runtime, "trigger_activity", account, role_id,
                                 item_id, request_id, revision, epoch, state_version)
    elif action == "retry":
        job_id = str(payload.get("job_id", "") or "").strip()
        if not job_id or len(job_id) > 80:
            raise ValueError("未指定有效的任务")
        result = _role_life_call(runtime, "retry", account, role_id, job_id,
                                 request_id, revision, epoch, state_version)
    else:
        result = _role_life_call(runtime, "regenerate_plan", account, role_id,
                                 request_id, revision, epoch, state_version)
    if isinstance(result, dict):
        job_id = result.get("job_id")
    else:
        job_id = result
    if not job_id:
        _raise_role_life_action_error(result, "未能执行操作：页面状态已更新或当前暂不可执行，请刷新后重试")
    return {"ok": True, "job_id": str(job_id)}


def _role_life_config_changed(old_section: Dict[str, Any],
                              new_section: Dict[str, Any]) -> Tuple[bool, str]:
    """统一全局角色生活配置不再依赖 QQ 连接，始终允许在 WebUI 保存。"""
    return old_section != new_section, ""


def save_role_life_config(
    account: str = "", role_id: str = "", cfg: Dict[str, Any] | None = None, *,
    expected_config_revision: str = "",
) -> Dict[str, Any]:
    """局部合并保存统一角色生活配置，核对 config_revision 防多页面旧快照覆盖。"""
    # 兼容直接传 (cfg_dict,) 或 (account, role_id, cfg_dict) 两种调用方式
    if isinstance(account, dict) and cfg is None:
        cfg = account
    if not isinstance(cfg, dict):
        raise ValueError("配置必须是对象")
    rl_mod = _role_life_module()
    expected_rev = str(expected_config_revision or "").strip()
    with config_transaction(CONFIG_PATH):
        existing = read_json(CONFIG_PATH, {})
        if not isinstance(existing, dict):
            existing = {}
        existing_role_cfg = _role_life_section_from_config(existing)
        actual_rev = rl_mod.config_revision(existing_role_cfg)
        if expected_rev and expected_rev != actual_rev:
            raise RuntimeError("角色生活配置已被其他页面修改，请刷新后再保存")
        merged_cfg = dict(existing_role_cfg)
        merged_cfg.update(cfg)
        normalized = rl_mod.normalize_role_config(merged_cfg)
        return _save_config_bundle_locked({"config_json": {"RoleLife": normalized}})


def save_config_bundle(data: Dict[str, Any]):
    """保存整份配置。整段读-改-写必须在同一把锁内：ThreadingHTTPServer 会并发
    处理保存请求，两个请求各读一份旧配置、各改不同字段再写回，
    后写的会把前一个人的改动整段抹掉（原子替换只防半截文件，防不了这个）。"""
    with config_transaction(CONFIG_PATH):
        return _save_config_bundle_locked(data)


def _save_config_bundle_locked(data: Dict[str, Any]):
    old_webui_cfg = get_webui_config()
    existing = read_json(CONFIG_PATH, {})
    if not isinstance(existing, dict):
        existing = {}
    incoming = data.get("config_json", {})
    if not isinstance(incoming, dict):
        raise ValueError("config_json 必须是对象")
    # 局部保存不能清除无关的顶层字段或未加载插件的配置。
    cfg = _merge_config_patch(existing, incoming)
    # 显式提交统一键即为新值；否则迁移旧双阈值，避免旧门槛反复覆盖新设置。
    others = cfg.get("Others")
    if isinstance(others, dict) and (
        "compression_threshold" in others
        or "auto_compress_after_messages" in others
        or "context_max_messages" in others
    ):
        incoming_others = incoming.get("Others", {})
        if isinstance(incoming_others, dict) and "auto_compress_after_messages" in incoming_others and "compression_threshold" not in incoming_others:
            raw_trigger = max(1, int(incoming_others["auto_compress_after_messages"]))
        else:
            raw_trigger = compression_trigger_rounds(others)
        max_rounds = others.get("context_max_messages", 60)
        others["auto_compress_after_messages"] = clamp_compression_trigger_rounds(raw_trigger, max_rounds)
        others.pop("compression_threshold", None)
        others.pop("_comment_compression_threshold", None)
    _validate_plugin_configs(cfg, existing)
    # RoleLife 独立配置段：统一全局扁平配置，随时可在 WebUI 修改保存；非法字段严格拒绝写盘。
    if "RoleLife" in incoming:
        try:
            rl_mod = _role_life_module()
            incoming_rl = incoming.get("RoleLife")
            if incoming_rl is None:
                new_section = copy.deepcopy(rl_mod.DEFAULT_ROLE_CONFIG)
            elif not isinstance(incoming_rl, dict):
                raise ValueError("RoleLife 必须是对象")
            else:
                cleaned_rl = {k: v for k, v in incoming_rl.items() if not str(k).startswith("_comment")}
                has_flat_keys = any(k in rl_mod.DEFAULT_ROLE_CONFIG for k in cleaned_rl)
                if "roles" in cleaned_rl and not has_flat_keys:
                    # 旧格式提交：严格校验每一项后再提取为统一扁平配置
                    validated = rl_mod.normalize_role_life_section(cleaned_rl)
                    new_section = rl_mod.resolve_global_config(validated)
                else:
                    # 兼容清理旧模板深合并残留下来的空 roles 壳及废弃扁平键，避免阻塞正常保存
                    if has_flat_keys:
                        if cleaned_rl.get("roles") == {}:
                            cleaned_rl.pop("roles", None)
                        for _dead_rl in ("role_daily_limit", "weather_city"):
                            cleaned_rl.pop(_dead_rl, None)
                    unknown_keys = [k for k in cleaned_rl if k not in rl_mod.DEFAULT_ROLE_CONFIG and k != "chat_feedback_enabled"]
                    if unknown_keys:
                        raise ValueError(f"包含不支持的字段：{', '.join(unknown_keys[:5])}")
                    base_rl = rl_mod.resolve_global_config(existing.get("RoleLife"))
                    base_rl.update(cleaned_rl)
                    new_section = rl_mod.normalize_role_config(base_rl)
        except ValueError as exc:
            raise ValueError(f"RoleLife 配置无效：{exc}") from None
        cfg["RoleLife"] = new_section
    if "ProactiveReply" in cfg:
        _validate_proactive_config(cfg["ProactiveReply"])
        from bot.proactive_reply import normalize_config
        cfg["ProactiveReply"] = normalize_config(cfg["ProactiveReply"])

    feature_switches = dict(DEFAULT_FEATURE_SWITCHES)
    legacy_quote = cfg.get("split_reply_quote", {})
    if isinstance(legacy_quote, dict) and "default_enabled" in legacy_quote:
        feature_switches["split_reply_quote"] = normalize_bool_config(legacy_quote["default_enabled"], default=True)
    raw = cfg.get("FeatureSwitches", {})
    if isinstance(raw, dict):
        for key in list(feature_switches.keys()):
            if key in raw:
                feature_switches[key] = normalize_bool_config(raw.get(key), default=feature_switches[key])
    if "feature_switches" in data and isinstance(data["feature_switches"], dict):
        for key in list(feature_switches.keys()):
            if key in data["feature_switches"]:
                feature_switches[key] = normalize_bool_config(data["feature_switches"][key], default=feature_switches[key])
    cfg["FeatureSwitches"] = {
        **({"_comment": raw.get("_comment", "功能热开关")} if isinstance(raw, dict) else {"_comment": "功能热开关"}),
        **feature_switches,
    }

    if "manage_users" in data:
        manage_users = normalize_string_list(data.get("manage_users", []))
        cfg["owner"] = manage_users
        others = cfg.setdefault("Others", {})
        if not isinstance(others, dict):
            others = {}
            cfg["Others"] = others
        others["ROOT_User"] = manage_users

    if "blacklist_file" in data:
        cfg["black_list"] = normalize_string_list(data.get("blacklist_file", []))

    if "agent_tools" in data and isinstance(data["agent_tools"], dict):
        agent_section = cfg.setdefault("Agent", {})
        if not isinstance(agent_section, dict):
            agent_section = {}
            cfg["Agent"] = agent_section
        raw_tools = agent_section.get("tools", {})
        if not isinstance(raw_tools, dict):
            raw_tools = {}
        merged_tools = {}
        # 保留 _comment，其余按 meta 白名单重建，顺序与 WebUI 展示一致
        if raw_tools.get("_comment"):
            merged_tools["_comment"] = raw_tools["_comment"]
        allowed = configurable_keys()
        # 一张卡片背后可能联动多个工具（如「文件与代码」= 5 个文件工具 + 2 个执行工具）。
        # 前端只发代表工具的状态，这里展开到同卡片的全部成员，否则其余成员会被
        # 当成"没提交"而退回默认值，用户关了开关却发现工具还能用。
        incoming_all = {}
        raw_agent_tools = data.get("agent_tools") or {}
        rep_keys = {m["key"] for m in visible_tools()}
        for name, value in raw_agent_tools.items():
            if name not in allowed or not isinstance(value, dict) or name in rep_keys:
                continue
            incoming_all[name] = value
        for name, value in raw_agent_tools.items():
            if name not in allowed or not isinstance(value, dict) or name not in rep_keys:
                continue
            for member in card_members(name):
                incoming_all[member] = value
        for meta in AGENT_TOOL_META:
            name = meta["key"]
            # 隐藏工具不落配置：它们恒为默认值，写进去只会让 config 变长
            if meta.get("hidden"):
                continue
            incoming = incoming_all.get(name, {})
            existing = raw_tools.get(name, {})
            if not isinstance(existing, dict):
                existing = {}
            level = str(incoming.get("level", existing.get("level", meta["level"])) or "").strip()
            merged_tools[name] = {
                "enabled": normalize_bool_config(
                    incoming.get("enabled", existing.get("enabled", meta["default_enabled"])),
                    default=meta["default_enabled"],
                ),
                "level": level if level in ("user", "admin") else meta["level"],
            }
        agent_section["tools"] = merged_tools

    others = cfg.setdefault("Others", {})
    if not isinstance(others, dict):
        others = {}
        cfg["Others"] = others

    raw_providers = others.get("llm_providers")
    if isinstance(raw_providers, list):
        seen_provider_ids = set()
        cleaned_providers = []
        for index, provider in enumerate(raw_providers, start=1):
            if not isinstance(provider, dict):
                continue
            provider_id = str(provider.get("id", "") or "").strip()
            # 完全空白的渠道是初始化占位，保存时自动移除。
            raw_models = provider.get("models", []) if isinstance(provider.get("models", []), list) else []
            raw_embedding_models = provider.get("embedding_models", []) if isinstance(provider.get("embedding_models", []), list) else []
            raw_planner_models = provider.get("planner_models", []) if isinstance(provider.get("planner_models", []), list) else []
            has_model_name = any(
                isinstance(item, str) and item.strip()
                or isinstance(item, dict) and str(item.get("name", "") or item.get("model", "") or "").strip()
                for item in raw_planner_models
            ) or any(
                isinstance(item, str) and item.strip()
                or isinstance(item, dict) and str(item.get("name", "") or item.get("model", "") or "").strip()
                for item in raw_embedding_models
            ) or any(
                isinstance(item, str) and item.strip()
                or isinstance(item, dict) and str(item.get("name", "") or item.get("model", "") or "").strip()
                for item in raw_models
            )
            has_provider_content = bool(
                provider_id
                or str(provider.get("base_url", "") or "").strip()
                or _normalize_provider_keys(provider.get("keys", []))
                or str(provider.get("http_proxy", "") or "").strip()
                or has_model_name
            )
            if not has_provider_content:
                continue
            if not provider_id:
                raise ValueError(f"第 {index} 个渠道填写了配置，但 ID 不能为空")
            if provider_id in seen_provider_ids:
                raise ValueError(f"渠道 ID 重复：{provider_id}。每个渠道必须使用唯一名称")
            seen_provider_ids.add(provider_id)

            raw_provider_proxy = str(provider.get("http_proxy", "") or "").strip()
            normalized_proxy = _normalize_proxy_url(raw_provider_proxy)
            if raw_provider_proxy and not normalized_proxy:
                raise ValueError(
                    f"渠道 {provider_id} 的 HTTP 代理格式无效：{raw_provider_proxy}。"
                    "请使用 http://127.0.0.1:7890 这样的格式（仅支持 http/https 代理）"
                )
            provider["http_proxy"] = normalized_proxy

            seen_model_names = set()
            raw_models = provider.get("models", [])
            cleaned_models = []
            if isinstance(raw_models, list):
                for model_cfg in raw_models:
                    if isinstance(model_cfg, str):
                        model_cfg = {"name": model_cfg, "enabled": True}
                    if not isinstance(model_cfg, dict):
                        continue
                    model_name = str(model_cfg.get("name", "") or model_cfg.get("model", "") or "").strip()
                    # 空白模型是 WebUI 的占位行，保存时直接忽略；只有具名模型参与校验。
                    if not model_name:
                        continue
                    if model_name in seen_model_names:
                        raise ValueError(f"渠道 {provider_id} 中模型名称重复：{model_name}")
                    seen_model_names.add(model_name)
                    cleaned = dict(model_cfg)
                    cleaned["name"] = model_name
                    cleaned.pop("model", None)
                    raw_effort = str(model_cfg.get("reasoning_effort", "") or "").strip()
                    cleaned["reasoning_effort"] = _normalize_reasoning_effort(raw_effort)
                    if raw_effort and not cleaned["reasoning_effort"]:
                        raise ValueError(
                            f"渠道 {provider_id} 的模型 {model_name} 思考等级无效：{raw_effort}。"
                            "可选：默认（留空）/ none / minimal / low / medium / high"
                        )
                    cleaned["context_window"] = _normalize_context_window(model_cfg.get("context_window", 0))
                    cleaned_models.append(cleaned)
                provider["models"] = cleaned_models
            raw_embedding_models = provider.get("embedding_models", [])
            cleaned_embedding_models = []
            if isinstance(raw_embedding_models, list):
                seen_embedding_names = set()
                for item in raw_embedding_models:
                    if isinstance(item, str):
                        item = {"name": item, "enabled": True}
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name", "") or item.get("model", "") or "").strip()
                    if not name or name in seen_embedding_names:
                        continue
                    seen_embedding_names.add(name)
                    cleaned = dict(item)
                    cleaned["name"] = name
                    cleaned.pop("model", None)
                    cleaned["enabled"] = normalize_bool_config(item.get("enabled", True), default=True)
                    try:
                        cleaned["dimensions"] = max(0, int(item.get("dimensions", 0) or 0))
                    except (TypeError, ValueError):
                        cleaned["dimensions"] = 0
                    cleaned_embedding_models.append(cleaned)
            provider["embedding_models"] = cleaned_embedding_models
            cleaned_providers.append(provider)
        others["llm_providers"] = cleaned_providers

    knowledge = cfg.setdefault("KnowledgeBase", {})
    if not isinstance(knowledge, dict):
        knowledge = {}
        cfg["KnowledgeBase"] = knowledge
    try:
        chunk_size = max(200, min(int(knowledge.get("chunk_size", 1000) or 1000), 5000))
    except (TypeError, ValueError):
        chunk_size = 1000
    try:
        chunk_overlap = max(0, min(int(knowledge.get("chunk_overlap", 150) or 0), 1000))
    except (TypeError, ValueError):
        chunk_overlap = 150
    knowledge["chunk_size"] = chunk_size
    knowledge["chunk_overlap"] = min(chunk_overlap, chunk_size // 2)

    sync_provider_config(others)
    sync_personality_presets(others)
    cfg.pop("split_reply_quote", None)
    webui_section = cfg.get("WebUI")
    if isinstance(webui_section, dict) and "ui_version" in webui_section:
        webui_section["ui_version"] = _normalize_webui_version(webui_section.get("ui_version"), default="classic")

    data["config_json"] = cfg
    write_json(CONFIG_PATH, cfg)
    cleanup_legacy_config_files()
    force_apply_llm_endpoints_from_config(cfg)
    _apply_webui_runtime_update(old_webui_cfg, get_webui_config())
    if callable(_config_saved_callback):
        _config_saved_callback()


def deep_get(data: Dict[str, Any], path: str, default=None):
    cur = data
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


def deep_set(data: Dict[str, Any], path: str, value):
    cur = data
    parts = path.split(".")
    for key in parts[:-1]:
        if not isinstance(cur.get(key), dict):
            cur[key] = {}
        cur = cur[key]
    cur[parts[-1]] = value


def field(path: str, label: str, typ="text", desc="", default=None, options=None, category="基础", min=None, max=None, step=None) -> Dict[str, Any]:
    return {"path": path, "label": label, "type": typ, "desc": desc, "default": default, "options": options or [], "category": category, "min": min, "max": max, "step": step}


def build_ui_schema(cfg: Dict[str, Any]) -> list[Dict[str, Any]]:
    return [
        {"key": "welcome", "title": "欢迎", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/></svg>', "desc": "", "fields": []},
        {"key": "history", "title": "聊天记录", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><path d="M8 9h8"/><path d="M8 13h5"/></svg>', "desc": "只读查看已归档的群聊与私聊记录", "fields": [], "read_only": True, "api": {"accounts": "/api/archive/accounts", "sessions": "/api/archive/sessions", "messages": "/api/archive/messages"}},
        {"key": "stats", "title": "数据统计", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" x2="18" y1="20" y2="10"/><line x1="12" x2="12" y1="20" y2="4"/><line x1="6" x2="6" y1="20" y2="14"/></svg>', "desc": "模型调用、缓存命中率、模型排名与最近 24 小时用量", "fields": []},
        {"key": "bot", "title": "机器人", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="10" x="3" y="11" rx="2"/><circle cx="12" cy="5" r="2"/><path d="M12 7v4"/><line x1="8" x2="8" y1="16" y2="16"/><line x1="16" x2="16" y1="16" y2="16"/></svg>', "desc": "机器人名称、触发词和命令前缀", "fields": [
            field("Others.bot_name", "中文名", "text"),
            field("Others.bot_name_en", "英文名", "text"),
            field("Others.command_prefixes", "命令前缀", "list", "一行一个独立前缀（如 /、!、#）；支持多前缀、最长匹配，留空表示禁用前缀命令；首项同时兼容旧插件 reminder"),
            field("Others.robot_name_triggers", "触发词", "list", "一行一个，群里提到会触发回复"),
        ]},
        {"key": "ai", "title": "AI 配置", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3-1.912 5.813a2 2 0 0 1-1.275 1.275L3 12l5.813 1.912a2 2 0 0 1 1.275 1.275L12 21l1.912-5.813a2 2 0 0 1 1.275-1.275L21 12l-5.813-1.912a2 2 0 0 1-1.275-1.275L12 3Z"/><path d="M5 3v4"/><path d="M19 17v4"/><path d="M3 5h4"/><path d="M17 19h4"/></svg>', "desc": "配置上下文、回复过滤与分段回复", "fields": [
            field("Others.auto_compress_after_messages", "自动压缩触发轮数", "number", "对话达到此轮数时自动尝试压缩，同时作为手动压缩的最低轮数", 40, category="上下文与记忆", min=1),
            field("Others.compression_keep_recent", "保留近期对话轮数", "number", "保留最近完整对话轮数，较早对话将压缩为摘要", 20, category="上下文与记忆", min=1),
            field("Others.context_max_messages", "上下文保留上限（轮）", "number", "最大保留完整对话轮数，建议大于自动压缩触发轮数", 60, category="上下文与记忆", min=1),
            field("Others.llm_reply_failover_keywords", "回复过滤关键词", "list", "一行一个，命中任一关键词则跳过当前模型并按轮换切换下一个", category="上下文与过滤"),
            field("Others.llm_split.enabled", "启用 LLM 分段回复", "bool", "开启后按下方模式将长回复拆分为多条消息发送", category="分段回复"),
            field("Others.llm_split.mode", "LLM 分段模式", "select", "auto_prompt=大模型自主分段；regex=按正则切分模型输出", "auto_prompt", ["auto_prompt", "regex"], category="分段回复"),
            field("Others.llm_split.prompt_suffix", "自主分段提示词", "textarea", "自主分段模式使用，会自动追加到每次用户消息后，建议保留 <split> 说明", category="分段回复"),
            field("Others.llm_split.split_regex", "分段正则表达式", "textarea", "正则分段模式使用，例如：.*?[。？！~]+|.+$", category="分段回复"),
            field("Others.llm_split.filter_regex", "内容过滤正则表达式", "textarea", "仅正则分段模式生效，用于清理每段文本，例如移除换行：\\n|\\r", category="分段回复"),
            field("Others.llm_split.max_chars_no_split", "超过多少字不分段", "number", "整条回复超过该字数时改为单条发送，填 0 表示不限制", 0, category="分段回复"),
        ]},
        {"key": "providers", "title": "提供商", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="16" height="16" x="4" y="4" rx="2"/><rect width="6" height="6" x="9" y="9" rx="1"/><path d="M15 2v2"/><path d="M15 20v2"/><path d="M2 15h2"/><path d="M2 9h2"/><path d="M20 15h2"/><path d="M20 9h2"/><path d="M9 2v2"/><path d="M9 20v2"/></svg>', "desc": "配置提供商、对话模型、嵌入模型和判断模型", "fields": [
            field("Others.llm_providers", "提供商（对话 / 嵌入 / 判断）", "providers", "对话、嵌入和判断模型共用同一提供商的 Base URL、Key 和代理"),
            field("Others.llm_rotation", "模型轮换", "rotation"),
            field("Others.api_multimodal_model", "识图模型", "multimodal_model", "主模型不支持识图且收到图片时使用的识图模型"),
            field("Others.api_multimodal_image_mode", "图片处理模式", "select", "relay=识图模型先转述图片再交给主模型回复；direct=直接由识图模型回复图片消息", "relay", ["relay", "direct"]),
        ]},
        {"key": "knowledge", "title": "知识库", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2Z"/></svg>', "desc": "上传文档，配置向量检索或 SQLite 全文检索", "fields": [
            field("KnowledgeBase.enabled", "启用知识库", "bool", "开启后 Agent 会自动检索 WebUI 上传的知识库文档。"),
            field("KnowledgeBase.vector_mode_enabled", "使用向量模型", "bool", "默认开启；关闭后回退到 SQLite FTS 全文检索，不使用向量模型。"),
            field("KnowledgeBase.embedding_model_ref", "向量模型", "embedding_model_ref", "按“提供商/模型名”选择已启用的嵌入模型。"),
            field("KnowledgeBase.top_k", "知识库召回数量", "number", "每次最多注入多少个相关片段。", 5, min=1, max=20),
            field("KnowledgeBase.chunk_size", "知识库分块大小", "number", "文档切分的近似字符数。", 1000, min=200, max=5000),
            field("KnowledgeBase.chunk_overlap", "知识库分块重叠", "number", "相邻片段重叠的近似字符数。", 150, min=0, max=1000),
            field("KnowledgeBase.max_context_chars", "知识库最大注入字数", "number", "限制每次注入模型上下文的知识库字数。", 8000, min=500, max=30000),
        ]},
        {"key": "persona", "title": "人格设定", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>', "desc": "编辑人设", "fields": [
            field("Others.personality_presets", "人格预设", "persona_presets"),
            field("Others.active_personality_preset", "默认人格", "text"),
            field("Others.private_personality_preset", "私聊人格", "text"),
            field("Others.group_personality_preset", "群聊人格", "text"),
            field("Others.personality_prompt", "编辑人设", "textarea", "可使用 {bot_name} 与 {user_name} 占位符"),
        ]},
        {"key": "role-life", "title": "角色生活", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22c4-3.5 8-7 8-11a8 8 0 1 0-16 0c0 4 4 7.5 8 11Z"/><path d="M8 11a4 4 0 0 1 4-4"/></svg>', "desc": "让机器人拥有自己的日常作息、经历、日记与梦，让聊天更有活人感", "fields": []},
        {"key": "features", "title": "功能配置", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="7" height="7" x="14" y="3" rx="1"/><path d="M10 21V8a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1v12a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-5a1 1 0 0 0-1-1H3"/></svg>', "desc": "配置功能", "fields": [
            field("Others.sensitive_words", "屏蔽词", "list", "一行一条，格式「原词=替换词」，只写原词则删除（仅处理用户消息）"),
            field("Others.emoji_plus_one_cooldown_seconds", "表情 +1 冷却秒数", "number", "单个表情自动复读的防抖时间"),
            field("Others.weak_blacklist_trigger_probability", "弱黑名单回复概率", "number", "黑名单用户的 AI 回复放行概率，支持 0~1 或 0~100（0=不回复，1=全部放行）", 0.3, min=0, max=100, step=0.05),
            field("Others.weak_blacklist_users", "弱黑名单用户", "list", "一行一个 QQ 号，按上方概率限制这些用户的 AI 回复"),
            field("Others.group_random_reply_probability", "群聊概率触发概率", "number", "普通群消息命中该概率时，机器人会主动接话。支持 0~1，也兼容 0~100；填 0 表示关闭"),
            field("Others.group_random_reply_quote", "群聊概率触发时引用消息", "bool", "开启后，概率触发的回复会引用原消息；关闭则直接发送"),
            field("Others.group_chat_context_max_messages", "群聊上下文最大条数", "number", "功能配置里开启「群聊上下文感知」后，每个群旁听缓冲最多保留多少条", 30, min=1, max=300),
            field("Others.poke_cooldown_seconds", "拍一拍冷却秒数", "number", "拍一拍自动回复的防抖时间"),
            field("Others.group_join_welcome_text", "入群欢迎语", "textarea", "完整欢迎语，支持换行。占位符：{at} @新成员、{user_nickname} 昵称、{user_id} QQ号、{group_id} 群号、{bot_name} 机器人名字。留空则使用默认文案"),
            field("Others.group_join_welcome_send_avatar", "欢迎时发送头像图片", "bool", "开启后在欢迎消息中附上新成员头像；关闭后只发 @ + 欢迎语"),
            field("Others.summary_max_messages", "每次最多总结消息数", "number", "单次群聊总结最多读取多少条消息"),
            field("Others.system.log_retention_days", "日志保留天数", "number", "data/webui 下超出天数的 runtime-*.log 会被自动删除。每小时检查一次，保存配置时立即执行一次", 7, category="系统设置", min=1, max=365),
            field("Others.system.trace_max_records", "追踪保存条数", "number", "AI 对话追踪最多保留多少条记录，超出丢最旧的。条数越多占用磁盘和内存越大", 100, category="系统设置", min=1, max=1000),
        ]},
        {"key": "proactive", "title": "主动回复", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/><path d="M8 9h8"/><path d="M8 13h6"/></svg>', "desc": "群聊与私聊的主动回复", "fields": [
            field("ProactiveReply.group.enabled", "群聊：启用主动回复", "bool", "开启后在群聊空闲时由规划器决定是否主动发言", False, category="群聊"),
            field("ProactiveReply.group.trigger_probability", "群聊：触发概率", "number", "0~1，冷场时抽中后才会触发思考是否发言；调高更活跃", 0.25, category="群聊", min=0, max=1, step=0.05),
            field("ProactiveReply.group.check_interval_seconds", "群聊：检查间隔（秒）", "number", "调度器对同一个群的最短检查间隔", 180, category="群聊", min=10, max=3600),
            field("ProactiveReply.group.idle_threshold_seconds", "群聊：群空闲阈值（秒）", "number", "群里最后一条消息距今超过该时长才考虑主动发言（默认 30 分钟）", 1800, category="群聊", min=60, max=86400),
            field("ProactiveReply.group.max_consecutive_bot_messages", "群聊：连发熔断", "number", "AI 连发 N 条没人接话就停止主动，直到有真人发言", 3, category="群聊", min=1, max=10),
            field("ProactiveReply.group.min_interval_between_proactive_seconds", "群聊：最小主动间隔（秒）", "number", "同一群两次主动发言的最短间隔（默认 1 小时）", 3600, category="群聊", min=300, max=86400),
            field("ProactiveReply.group.max_contacts_per_day", "群聊：每日最多主动次数", "number", "单个群 24 小时内最多主动发起多少次聊天；填 0 表示不限制（默认 0）", 0, category="群聊", min=0, max=50),
            field("ProactiveReply.group.whitelist", "群聊：白名单", "list", "一行一个群号；非空时仅对名单内群主动，留空表示不限群（黑名单除外）", category="群聊"),
            field("ProactiveReply.group.blacklist", "群聊：黑名单", "list", "一行一个群号；名单内群不触发主动回复", category="群聊"),
            field("ProactiveReply.group.observation.enabled", "群聊：发完后继续观察", "bool", "发言后短时间留意群聊是否继续，由规划器决定是否续聊", True, category="群聊观察"),
            field("ProactiveReply.group.observation.trigger_probability", "群聊：发言后继续观察概率", "number", "0~1，普通回复或首次主动发言后是否进入观察的概率", 0.35, category="群聊观察", min=0, max=1, step=0.05),
            field("ProactiveReply.group.observation.default_wait_seconds", "规划器等待默认/上限（秒）", "number", "规划器可选等待时间的上限与兜底默认值", 60, category="群聊观察", min=1, max=3600, step=1),
            field("ProactiveReply.group.observation.min_wait_seconds", "最少等多久再判断（秒）", "number", "规划器可选等待时间的下限", 10, category="群聊观察", min=1, max=3600, step=1),
            field("ProactiveReply.group.observation.max_wait_seconds", "等待工具上限（秒）", "number", "AI 工具单次 wait_for_messages 最长可预约的秒数", 600, category="群聊观察", min=1, max=3600, step=1),
            field("ProactiveReply.group.observation.debounce_seconds", "有人接话后合并几秒再判断", "number", "把短时间内的群消息合并后再判断，0 表示不合并等待", 8, category="群聊观察", min=0, max=300, step=1),
            field("ProactiveReply.group.observation.max_debounce_seconds", "最多合并等待几秒", "number", "从第一条新消息起最多合并等待多久", 20, category="群聊观察", min=0, max=300, step=1),
            field("ProactiveReply.group.observation.min_continuation_interval_seconds", "续聊最小发言间隔（秒）", "number", "观察续聊两次主动发言的最短间隔", 30, category="群聊观察", min=1, max=3600, step=1),
            field("ProactiveReply.private.enabled", "私聊：启用主动回复", "bool", "开启后在私聊沉默时由规划器决定是否主动开口", False, category="私聊"),
            field("ProactiveReply.private.trigger_probability", "私聊：触发概率", "number", "0~1，冷场抽中后由规划器结合状态决定是否开口", 0.2, category="私聊", min=0, max=1, step=0.05),
            field("ProactiveReply.private.check_interval_seconds", "私聊：检查间隔（秒）", "number", "对同一个用户的最短检查间隔", 180, category="私聊", min=30, max=7200),
            field("ProactiveReply.private.idle_threshold_seconds", "私聊：用户沉默阈值（秒）", "number", "对方最后一条消息距今超过该时长后才考虑主动开口（默认 2 小时）", 7200, category="私聊", min=300, max=604800),
            field("ProactiveReply.private.max_unanswered_messages", "私聊：未回复熔断", "number", "连续 N 条主动消息未获回复即停止主动，直到对方再次发言", 3, category="私聊", min=1, max=10),
            field("ProactiveReply.private.min_interval_between_proactive_seconds", "私聊：最小主动间隔（秒）", "number", "同一用户两次主动发言的最短间隔（默认 3 小时）", 10800, category="私聊", min=300, max=604800),
            field("ProactiveReply.private.max_contacts_per_day", "私聊：每日最多主动次数", "number", "单个好友 24 小时内最多主动发起多少次聊天；填 0 表示不限制（默认 0）", 0, category="私聊", min=0, max=50),
            field("ProactiveReply.private.whitelist", "私聊：白名单", "list", "一行一个 QQ 号；非空时仅对名单内用户主动，留空表示不限用户（黑名单除外）", category="私聊"),
            field("ProactiveReply.private.blacklist", "私聊：黑名单", "list", "一行一个 QQ 号；名单内用户不触发主动回复", category="私聊"),
            field("ProactiveReply.private.observation.enabled", "私聊：发完后继续观察", "bool", "发言后短时间留意对方是否继续聊，由规划器决定是否续聊", False, category="私聊观察"),
            field("ProactiveReply.private.observation.trigger_probability", "私聊：发言后继续观察概率", "number", "0~1，普通回复或首次主动发言后是否进入观察的概率", 0.35, category="私聊观察", min=0, max=1, step=0.05),
            field("ProactiveReply.private.observation.default_wait_seconds", "规划器等待默认/上限（秒）", "number", "规划器可选等待时间的上限与兜底默认值", 60, category="私聊观察", min=1, max=3600, step=1),
            field("ProactiveReply.private.observation.min_wait_seconds", "最少等多久再判断（秒）", "number", "规划器可选等待时间的下限", 10, category="私聊观察", min=1, max=3600, step=1),
            field("ProactiveReply.private.observation.max_wait_seconds", "等待工具上限（秒）", "number", "AI 工具单次 wait_for_messages 最长可预约的秒数", 600, category="私聊观察", min=1, max=3600, step=1),
            field("ProactiveReply.private.observation.debounce_seconds", "有人接话后合并几秒再判断", "number", "把短时间内的私聊消息合并后再判断，0 表示不合并等待", 8, category="私聊观察", min=0, max=300, step=1),
            field("ProactiveReply.private.observation.max_debounce_seconds", "最多合并等待几秒", "number", "从第一条新消息起最多合并等待多久", 20, category="私聊观察", min=0, max=300, step=1),
            field("ProactiveReply.private.observation.min_continuation_interval_seconds", "续聊最小发言间隔（秒）", "number", "观察续聊两次主动发言的最短间隔", 30, category="私聊观察", min=1, max=3600, step=1),
        ]},
        {"key": "agent", "title": "Agent", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M2 14h2"/><path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/></svg>', "desc": "配置 AI 自主调用工具的基本设置、执行限制与联网搜索", "fields": [
            field("Agent.enabled", "启用 Agent", "bool", "开启后允许 AI 自主调用已启用的工具", category="基本设置"),
            field("Agent.max_rounds", "最大工具轮数", "number", "单次任务最多允许连续调用工具的轮数", 30, category="基本设置", min=1, max=50),
            field("Agent.retry_attempts", "失败后额外重试次数", "number", "当前模型失败后的重试次数，用尽后按轮换切换下一个（0 表示直接轮换）", 3, category="执行限制", min=0, max=5),
            field("Agent.clear_workspace_on_reset", "/reset 命令清空工作区", "bool", "开启后 /reset 会同时清空当前会话的 Agent 工作区", category="执行限制"),
            field("Agent.tool_result_max_chars", "工具结果最大字数", "number", "超出部分写入 data/agent_overflow，仅回灌预览与路径", 8000, category="执行限制", min=500, max=60000),
            field("Agent.tool_timeout", "工具超时秒数", "number", "单个工具的执行上限", 120, category="执行限制", min=10, max=600),
            field("Agent.parallel_tools", "并发执行工具", "bool", "同一轮多个工具并发执行，加快响应速度", category="执行限制"),
            field("Agent.show_time", "显示当前时间", "bool", "开启后在用户消息末尾附加当前时间", category="基本设置"),
            field("Agent.search.provider", "搜索源", "select", "auto=有 Key 优先付费源，否则回落百度/DuckDuckGo", "auto", ["auto", "tavily", "bocha", "baidu", "duckduckgo"], category="联网搜索"),
            field("Agent.search.tavily_api_key", "Tavily API Key", "password", "留空则不使用", category="联网搜索"),
            field("Agent.search.bocha_api_key", "博查 API Key", "password", "国内搜索源，留空则不使用", category="联网搜索"),
            field("Agent.exec_timeout", "代码执行超时秒数", "number", "execute_shell / execute_python 的执行上限", 60, category="执行限制", min=5, max=600),
        ]},
        {"key": "store", "title": "插件管理", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 2 3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><line x1="3" x2="21" y1="6" y2="6"/><path d="M16 10a4 4 0 0 1-8 0"/></svg>', "desc": "管理已安装插件的配置项，或从插件商店下载新插件", "fields": []},
        {"key": "security", "title": "权限/名单", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2-1 4-2 7-2 2.5 0 4.5 1 6.5 2a1 1 0 0 1 1 1v7z"/><path d="m9 12 2 2 4-4"/></svg>', "desc": "设置管理用户和黑名单", "fields": [
            field("manage_users", "管理用户", "list", "管理员 QQ 号，一行一个"),
            field("black_list", "配置黑名单", "list", "用户号或群号，一行一个"),
        ]},
        {"key": "connection", "title": "连接", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>', "desc": "OneBot / Hyper 连接参数", "fields": [
            field("Connection.mode", "连接模式", "select", options=["FWS"]),
            field("Connection.host", "连接地址", "text"),
            field("Connection.port", "连接端口", "number"),
            field("Connection.listener_host", "监听地址", "text"),
            field("Connection.listener_port", "监听端口", "number"),
            field("Connection.retries", "重试次数", "number"),
            field("Connection.access_token", "OneBot 连接 Token", "password", "NapCat / OneBot WebSocket 认证 Token，保存后会重启连接。"),
            field("Log_level", "日志等级", "select", options=["DEBUG", "INFO", "WARNING", "ERROR"]),
        ]},
        {"key": "webui", "title": "WebUI", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect width="18" height="18" x="3" y="3" rx="2"/><path d="M3 9h18"/><path d="M9 21V9"/></svg>', "desc": "配置 WebUI 访问与服务、更新与网络及界面外观", "fields": [
            field("WebUI.host", "监听地址", "text", category="访问与服务"),
            field("WebUI.port", "监听端口", "number", category="访问与服务"),
            field("WebUI.access_token", "访问 Token", "password", "暴露到公网时请务必设置", category="访问与服务"),
            field("Others.github_repo", "GitHub 更新仓库", "text", "格式 owner/repo，例如 Qzy327422/XcBot；留空使用默认仓库", category="更新与网络"),
            field("Others.github_download_mirrors", "GitHub 备用更新镜像", "list", "一行一个镜像前缀。检查/下载更新时先直连 GitHub，失败后按顺序尝试这些地址", category="更新与网络"),
            field("Others.http_proxy", "HTTP 代理", "text", "格式 http://127.0.0.1:7890，影响 GitHub 更新检查 / 插件市场与 Agent 联网（搜索、抓网页）；模型调用请在「提供商」里为每个提供商单独填代理。留空不使用代理", category="更新与网络"),
            field("WebUI.ui_version", "WebUI 界面风格", "select", "自由切换经典卡片风（classic）与现代工作台（modern），切换后实时预览，点「保存设置」持久化", "classic", ["classic", "modern"], category="界面外观"),
            field("WebUI.theme_preset", "主题色", "select", "选择一套背景主题色", "aurora", ["aurora", "midnight", "sakura", "forest", "sunset", "ocean"], category="界面外观"),
            field("WebUI.background_image", "自定义背景图片", "background_image", "从本机选一张图，点「保存设置」时上传", category="界面外观"),
            field("WebUI.background_blur", "背景模糊度", "range", "0 到 40，数值越大越柔和", 10, category="界面外观", min=0, max=40, step=1),
            field("WebUI.liquid_glass", "液态玻璃UI", "bool", "开启半透明毛玻璃折射效果；低配设备可保持关闭", category="界面外观"),
            field("WebUI.disable_background_blur", "禁用背景模糊", "bool", "仅在液态玻璃UI开启时生效，开启后将忽略「背景模糊度」选项", True, category="界面外观"),
            field("WebUI.liquid_glass_refraction", "液态玻璃折射强度", "range", "0 到 30，数值越大折射扭曲越明显", 1, category="界面外观", min=0, max=30, step=1),
            field("WebUI.card_background_blur", "卡片背景模糊度", "range", "0 到 10，控制液态玻璃卡片背景的模糊程度", 3, category="界面外观", min=0, max=10, step=1),
        ]},
        {"key": "trace", "title": "追踪", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" x2="15.42" y1="13.51" y2="17.49"/><line x1="15.41" x2="8.59" y1="6.51" y2="10.49"/></svg>', "desc": "最近 24 小时内 AI 对话明细", "fields": []},
        {"key": "logs", "title": "实时日志", "icon": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/><path d="M10 9H8"/><path d="M16 13H8"/><path d="M16 17H8"/></svg>', "desc": "查看完整运行日志", "fields": []},
    ]


def get_ui_value(bundle: Dict[str, Any], path: str, default=None):
    if path == "Others.command_prefixes":
        from bot.command_prefix import resolve_command_prefixes
        return resolve_command_prefixes(bundle.get("config_json", {}).get("Others", {}), default="/")
    if path == "Others.auto_compress_after_messages":
        return compression_trigger_rounds(bundle.get("config_json", {}).get("Others", {}))
    if path == "manage_users":
        return bundle.get("manage_users", [])
    if path == "black_list":
        return bundle.get("blacklist_file", deep_get(bundle.get("config_json", {}), path, default) or [])
    if path == "KnowledgeBase.embedding_model_ref":
        cfg = bundle.get("config_json", {})
        current = str(deep_get(cfg, path, "") or "").strip()
        if current:
            return current
        provider_id = str(deep_get(cfg, "KnowledgeBase.embedding_provider_id", "") or "").strip()
        model = str(deep_get(cfg, "KnowledgeBase.embedding_model", "") or "").strip()
        return f"{provider_id}/{model}" if provider_id and model else ""
    return deep_get(bundle.get("config_json", {}), path, default)


def set_ui_value(payload: Dict[str, Any], path: str, value):
    if not isinstance(path, str):
        raise ValueError("配置路径必须是字符串")
    if path == "PluginConfigs" or path.startswith("PluginConfigs."):
        parts = path.split(".")
        if len(parts) != 3 or not all(_safe_plugin_config_name(x) for x in parts[1:]):
            raise ValueError("插件配置路径必须是 PluginConfigs.<插件名>.<字段>")
        configs = payload.setdefault("config_json", {}).setdefault("PluginConfigs", {})
        configs.setdefault(parts[1], {})[parts[2]] = value
        return
    if path == "ProactiveReply" or path.startswith("ProactiveReply."):
        allowed = {
            f["path"] for s in build_ui_schema({}) for f in s.get("fields", [])
            if f["path"].startswith("ProactiveReply.")
        }
        if path not in allowed:
            raise ValueError("未知或无效的主动回复配置路径")
    if path == "manage_users":
        payload["manage_users"] = value
        payload["super_users"] = value
        return
    if path == "black_list":
        payload["blacklist_file"] = value
        deep_set(payload.setdefault("config_json", {}), path, value)
        return
    if path == "KnowledgeBase.embedding_model_ref":
        ref = str(value or "").strip()
        cfg = payload.setdefault("config_json", {})
        deep_set(cfg, path, ref)
        matches = []
        providers = deep_get(cfg, "Others.llm_providers", [])
        for provider in providers if isinstance(providers, list) else []:
            if not isinstance(provider, dict):
                continue
            provider_id = str(provider.get("id", "") or "").strip()
            models = provider.get("embedding_models", [])
            for item in models if isinstance(models, list) else []:
                name = (
                    str(item.get("name", "") or item.get("model", "") or "").strip()
                    if isinstance(item, dict) else str(item or "").strip()
                )
                if name and f"{provider_id}/{name}" == ref:
                    matches.append((provider_id, name))
        provider_id, model = matches[0] if len(matches) == 1 else ("", "")
        deep_set(cfg, "KnowledgeBase.embedding_provider_id", provider_id)
        deep_set(cfg, "KnowledgeBase.embedding_model", model)
        return
    if path == "Others.command_prefixes":
        from bot.command_prefix import normalize_command_prefixes, primary_command_prefix
        prefixes = normalize_command_prefixes(value)
        cfg = payload.setdefault("config_json", {})
        deep_set(cfg, "Others.command_prefixes", prefixes)
        deep_set(cfg, "Others.reminder", primary_command_prefix(prefixes))
        return
    if path == "Others.reminder":
        from bot.command_prefix import normalize_command_prefixes, primary_command_prefix
        prefixes = normalize_command_prefixes(value)
        cfg = payload.setdefault("config_json", {})
        deep_set(cfg, "Others.command_prefixes", prefixes)
        deep_set(cfg, "Others.reminder", primary_command_prefix(prefixes))
        return
    deep_set(payload.setdefault("config_json", {}), path, value)


def collect_ui_state(log_limit: int = 100) -> Dict[str, Any]:
    bundle = collect_config_bundle()
    values = {}
    for section in bundle["ui_schema"]:
        for item in section.get("fields", []):
            values[item["path"]] = get_ui_value(bundle, item["path"], item.get("default"))
    return {**bundle, "form_values": values, "status": get_status(), "logs": get_recent_logs(log_limit), "statistics": collect_statistics()}


def save_ui_state(data: Dict[str, Any]):
    # 这里读出来的 cfg 会一路带到 save_config_bundle 写回去，
    # 整段都要在同一事务内，否则中途被别的请求改过的字段会丢
    with config_transaction(CONFIG_PATH):
        result = _save_ui_state_locked(data)
    # 系统设置改动后立即生效：同步追踪条数上限、按新保留天数清一次日志。
    # 放在事务外，避免清理 IO 拖长持锁时间。
    try:
        apply_trace_max_records()
        prune_old_logs(force=True)
    except Exception:
        pass
    return result


def _save_ui_state_locked(data: Dict[str, Any]):
    cfg = read_json(CONFIG_PATH, {})
    payload = {
        "config_json": cfg,
    }
    values = data.get("form_values", {}) if isinstance(data, dict) else {}
    for path, value in values.items():
        set_ui_value(payload, path, value)
    if "Others.auto_compress_after_messages" in values:
        cfg.get("Others", {}).pop("compression_threshold", None)
    if isinstance(values, dict) and "manage_users" in values:
        payload["manage_users"] = values.get("manage_users") or []
        payload["super_users"] = values.get("manage_users") or []
    if isinstance(values, dict) and "black_list" in values:
        payload["blacklist_file"] = values.get("black_list") or []
    if isinstance(data, dict):
        for key in ("feature_switches", "super_users", "manage_users", "blacklist_file", "agent_tools"):
            if key in data:
                if key in {"super_users", "manage_users"} and isinstance(values, dict) and "manage_users" in values:
                    continue
                if key == "blacklist_file" and isinstance(values, dict) and "black_list" in values:
                    continue
                payload[key] = data[key]
    if "manage_users" in payload:
        payload["manage_users"] = normalize_string_list(payload.get("manage_users", []))
    if "blacklist_file" in payload:
        payload["blacklist_file"] = normalize_string_list(payload.get("blacklist_file", []))
    # 调 _locked 版本：外层已经持有事务锁，再走 save_config_bundle 会重入死锁
    _save_config_bundle_locked(payload)


def get_recent_logs(limit: int = 100) -> list[Dict[str, str]]:
    # 顺带做一次日志清理，内部按小时防抖，不会每次都扫目录
    prune_old_logs()
    try:
        limit = max(1, min(int(limit), 5000))
    except (TypeError, ValueError):
        limit = 100
    with _log_lock:
        logs = list(_log_buffer)[-limit:]
    # 内存足够时保留 ANSI 颜色；刚重启时内存通常只有几条启动日志，不能因此
    # 完全跳过当天磁盘日志，否则“实时日志”页看起来像只保留了几条。
    if len(logs) >= limit:
        return logs
    today = _log_file()
    if today.exists():
        lines = _iter_runtime_log_lines(limit)
        if lines:
            rows = []
            pattern = re.compile(r"^\[([^]]*)\]\s+\[([^]]*)\]\s?(.*)$")
            for line in lines:
                match = pattern.match(line)
                if match:
                    rows.append({"time": match.group(1), "stream": match.group(2), "message": match.group(3)})
                else:
                    rows.append({"time": "", "stream": "file", "message": line})
            return rows[-limit:]
    return logs


def _iter_runtime_log_lines(limit: int = 20000) -> list[str]:
    """读日志尾部若干行。

    不能用 read_text().splitlines()[-limit:]：那会把整个日志文件读进内存再丢掉
    绝大部分，跑一天的日志能有几十 MB，低配机器上光这一下就够卡。
    改成从文件末尾按块回读，只解码真正需要的那一段。
    """
    today = _log_file()
    if not today.exists():
        return []
    try:
        chunks = []
        newlines = 0
        with open(today, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            start = fp.tell()
            while start > 0 and newlines <= limit:
                size = min(start, 65536)
                start -= size
                fp.seek(start)
                chunk = fp.read(size)
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
        raw = b"".join(reversed(chunks))
        if start > 0:
            raw = raw[raw.find(b"\n") + 1:]
        return raw.decode("utf-8", errors="replace").splitlines()[-limit:]
    except Exception:
        return []


# ==================== 系统设置：日志保留 / 追踪条数 ====================

DEFAULT_LOG_RETENTION_DAYS = 7
DEFAULT_TRACE_MAX_RECORDS = 100
# 日志清理防抖：进程内最多每小时扫一次 logs 目录
_LOG_PRUNE_INTERVAL = 3600.0
_last_log_prune = 0.0
_log_prune_lock = threading.Lock()


def get_system_settings() -> Dict[str, int]:
    """读系统设置（日志保留天数 / 追踪条数上限）。"""
    cfg = read_json(CONFIG_PATH, {})
    others = cfg.get("Others", {}) if isinstance(cfg.get("Others"), dict) else {}
    sysc = others.get("system", {}) if isinstance(others.get("system"), dict) else {}

    def _int_of(key: str, fallback: int, low: int, high: int) -> int:
        try:
            return max(low, min(int(sysc.get(key, fallback)), high))
        except (TypeError, ValueError):
            return fallback

    return {
        "log_retention_days": _int_of("log_retention_days", DEFAULT_LOG_RETENTION_DAYS, 1, 365),
        "trace_max_records": _int_of("trace_max_records", DEFAULT_TRACE_MAX_RECORDS, 1, 1000),
    }


def prune_old_logs(force: bool = False) -> int:
    """删掉超出保留天数的旧日志文件，返回删除数量。

    文件名形如 runtime-YYYY-MM-DD.log，按文件名里的日期判断，
    不用 mtime——手工拷贝或恢复备份会把 mtime 打乱。
    """
    global _last_log_prune
    now = time.time()
    with _log_prune_lock:
        if not force and (now - _last_log_prune) < _LOG_PRUNE_INTERVAL:
            return 0
        _last_log_prune = now
    try:
        days = get_system_settings()["log_retention_days"]
        cutoff = (datetime.now() - timedelta(hours=4) - timedelta(days=days)).date()
        removed = 0
        if not LOG_DIR.exists():
            return 0
        with os.scandir(LOG_DIR) as it:
            for de in it:
                name = de.name
                if not (name.startswith("runtime-") and name.endswith(".log")):
                    continue
                try:
                    d = datetime.strptime(name[8:-4], "%Y-%m-%d").date()
                except ValueError:
                    continue
                if d < cutoff:
                    try:
                        os.remove(de.path)
                        removed += 1
                    except OSError:
                        pass
        return removed
    except Exception:
        return 0


def apply_trace_max_records() -> None:
    """把配置里的追踪条数上限同步到 TraceStore。"""
    try:
        _trace_store().set_max_records(get_system_settings()["trace_max_records"])
    except Exception:
        pass


def _parse_log_timestamp(text: str) -> Optional[int]:
    try:
        return int(datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S").timestamp())
    except Exception:
        return None


_API_REQ_RE = re.compile(
    r"^\[(?P<time>[^\]]+)\] \[[^\]]+\] \[API\] (?P<scene>.+?) -> (?P<model>.+?) @(?P<host>[^\s]+) key=(?P<key>[^\s]+) msg=(?P<msg>\d+) q=(?P<preview>.*)$"
)
_API_OK_RE = re.compile(
    r"^\[(?P<time>[^\]]+)\] \[[^\]]+\] \[API\] (?P<scene>.+?) <- (?P<model>.+?) ok tokens=(?P<tokens>\d+)(?: prompt=(?P<prompt>\d+) cached=(?P<cached>\d+))? a=(?P<reply>.*)$"
)
_API_FAIL_RE = re.compile(
    r"^\[(?P<time>[^\]]+)\] \[[^\]]+\] \[API\] (?P<scene>.+?) xx (?P<model>.+?) key=(?P<key>[^\s]+) err=(?P<error>.*)$"
)
# 三条正则都要求行里有 [API]，先做一次廉价的子串判断能跳过绝大多数行
_API_MARK = "[API] "
_ROLE_LIFE_SCENE_NAMES = {
    "schedule": "日程",
    "activity": "经历",
    "diary": "日记",
    "dream": "梦境",
}


def _pretty_scene(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("proactive_judge_group_"):
        return f"规划器 · 群聊 {raw[22:]}"
    if raw.startswith("proactive_judge_private_"):
        return f"规划器 · 私聊 {raw[24:]}"
    if raw.startswith("proactive_judge_"):
        return f"规划器 {raw[16:]}"
    if raw.startswith("role_life_"):
        kind = raw[10:].strip()
        label = _ROLE_LIFE_SCENE_NAMES.get(kind, kind)
        return f"角色生活 · {label}" if label else "角色生活"
    if raw.startswith("group_"):
        rest = raw[6:]
        if rest.endswith(":vision"):
            return f"群聊 {rest[:-7]} (识图)"
        return f"群聊 {rest}"
    if raw.startswith("private_"):
        rest = raw[8:]
        if rest.endswith(":vision"):
            return f"私聊 {rest[:-7]} (识图)"
        return f"私聊 {rest}"
    return raw


def _scene_bucket(scene: str) -> str:
    if scene.startswith("私聊"):
        return "私聊"
    if scene.startswith("群聊"):
        return "群聊"
    if scene.startswith("规划器"):
        return "规划器"
    if scene.startswith("角色生活"):
        return "角色生活"
    return "其他"


def _stat_new_accumulator() -> Dict[str, Any]:
    return {
        "total_messages": 0,
        "message_trend": Counter(),
        "message_scene": Counter(),
        "api_request_history": [],
        "model_rank": defaultdict(lambda: {
            "calls": 0,
            "tokens": 0,
            "success": 0,
            "failure": 0,
            "prompt_tokens": 0,
            "cached_tokens": 0,
        }),
        "session_tokens_1d": defaultdict(lambda: {"tokens": 0, "calls": 0, "last_time": 0}),
        "token_trend_1d": Counter(),
        "pending_api_by_scene": {},
        "total_prompt_tokens": 0,
        "total_cached_tokens": 0,
        "cache_measured_calls": 0,
    }


def _stat_feed_lines(acc: Dict[str, Any], lines, one_day_ago: int) -> None:
    """把日志行喂给累加器。只做增量部分，不重扫历史。"""
    model_rank = acc["model_rank"]
    session_tokens_1d = acc["session_tokens_1d"]
    pending = acc["pending_api_by_scene"]
    for line in lines:
        # 廉价前置过滤：没有 [API] 标记的行三条正则都不可能命中
        if _API_MARK not in line:
            continue

        m = _API_REQ_RE.match(line)
        if m:
            ts = _parse_log_timestamp(m.group("time")) or 0
            scene = _pretty_scene(m.group("scene"))
            model = m.group("model").strip()
            acc["total_messages"] += 1
            if ts:
                acc["message_trend"][datetime.fromtimestamp(ts).strftime("%m-%d %H:00")] += 1
            acc["message_scene"][_scene_bucket(scene)] += 1
            item = {
                "time": m.group("time").strip(),
                "timestamp": ts,
                "scene": scene,
                "model": model,
                "host": m.group("host").strip(),
                "message_count": int(m.group("msg") or 0),
                "preview": m.group("preview").strip(),
                "status": "pending",
                "tokens": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
            }
            acc["api_request_history"].append(item)
            pending[scene] = item
            model_rank[model]["calls"] += 1
            continue

        m = _API_OK_RE.match(line)
        if m:
            ts = _parse_log_timestamp(m.group("time")) or 0
            scene = _pretty_scene(m.group("scene"))
            model = m.group("model").strip()
            tokens = int(m.group("tokens") or 0)
            prompt_tokens = int(m.group("prompt") or 0)
            cached_tokens = int(m.group("cached") or 0)
            stats = model_rank[model]
            stats["tokens"] += tokens
            stats["success"] += 1
            if prompt_tokens > 0:
                acc["total_prompt_tokens"] += prompt_tokens
                acc["total_cached_tokens"] += cached_tokens
                acc["cache_measured_calls"] += 1
                stats["prompt_tokens"] += prompt_tokens
                stats["cached_tokens"] += cached_tokens
            if ts >= one_day_ago:
                session_key = scene[:-5] if scene.endswith(" (识图)") else scene
                row = session_tokens_1d[session_key or "unknown"]
                row["tokens"] += tokens
                row["calls"] += 1
                row["last_time"] = max(row["last_time"], ts)
                acc["token_trend_1d"][datetime.fromtimestamp(ts).strftime("%m-%d %H:00")] += tokens
            if scene in pending:
                pending[scene]["status"] = "success"
                pending[scene]["tokens"] = tokens
                pending[scene]["prompt_tokens"] = prompt_tokens
                pending[scene]["cached_tokens"] = cached_tokens
            continue

        m = _API_FAIL_RE.match(line)
        if m:
            scene = _pretty_scene(m.group("scene"))
            model_rank[m.group("model").strip()]["failure"] += 1
            if scene in pending:
                pending[scene]["status"] = "failed"


def _stat_read_incremental(one_day_ago: int) -> Dict[str, Any]:
    """增量读取日志并累加统计。

    首次（或日志换天/被截断/累加器过期）时全量回读一次尾部；之后只从上次读到的
    字节偏移继续往后读，正则只跑在新增的那几行上。低配机上 WebUI 每分钟刷一次
    统计，原实现每次都要重扫 12000 行、跑三万多次正则匹配，增量之后几乎为零。
    """
    path = _log_file()
    with _stat_inc_lock:
        st = _stat_inc_state
        try:
            size = path.stat().st_size if path.exists() else 0
        except OSError:
            size = 0

        same_file = st["log_path"] == str(path)
        # 文件变小说明被轮转/清空过，之前的偏移量失效
        rewound = size < st["file_size"]
        # 累加器里的 24h 窗口数据会过期，超过 6 小时就重建一次，
        # 否则 message_trend / token_trend 会一直留着一天前的桶
        stale = (int(time.time()) - int(st.get("last_rebuild") or 0)) > 6 * 3600
        acc = st.get("_acc")

        if acc is None or not same_file or rewound or stale:
            acc = _stat_new_accumulator()
            # 全量回读：拿尾部 12000 行重建
            _stat_feed_lines(acc, _iter_runtime_log_lines(12000), one_day_ago)
            st["_acc"] = acc
            st["log_path"] = str(path)
            st["file_size"] = size
            now_ts = int(time.time())
            st["last_rebuild"] = now_ts
            st["last_check"] = now_ts
            return acc

        if size > st["file_size"]:
            # 只解码新增的那一段
            try:
                with open(path, "rb") as fp:
                    fp.seek(st["file_size"])
                    chunk = fp.read()
                text = chunk.decode("utf-8", errors="replace")
                # 末尾可能是半行（正在写入），留到下次；据此回退偏移量
                cut = text.rfind("\n")
                if cut < 0:
                    return acc  # 连一个完整行都没有，等下次
                consumed = len(text[: cut + 1].encode("utf-8", errors="replace"))
                _stat_feed_lines(acc, text[:cut].splitlines(), one_day_ago)
                st["file_size"] += consumed
            except OSError:
                pass
        st["last_check"] = int(time.time())
        return acc


def collect_statistics() -> Dict[str, Any]:
    # 每 60 秒最多重算一次：统计页会被前端轮询，不缓存会把 CPU 打满
    now = int(time.time())
    with _statistics_cache_lock:
        if _statistics_cache["data"] is not None and now - _statistics_cache["timestamp"] < 60:
            return _statistics_cache["data"]
    one_day_ago = now - 86400
    acc = _stat_read_incremental(one_day_ago)

    total_messages = acc["total_messages"]
    message_trend = acc["message_trend"]
    message_scene = acc["message_scene"]
    model_rank = acc["model_rank"]
    session_tokens_1d = acc["session_tokens_1d"]
    token_trend_1d = acc["token_trend_1d"]

    message_trend_list = [
        {"label": key, "value": message_trend[key]}
        for key in sorted(message_trend.keys())[-24:]
    ]
    token_trend_list = [
        {"label": key, "value": token_trend_1d[key]}
        for key in sorted(token_trend_1d.keys())[-24:]
    ]
    model_rank_list = sorted([
        {
            "model": model,
            **values,
            "cache_hit_rate": (
                round(min(100.0, values.get("cached_tokens", 0) * 100.0 / values["prompt_tokens"]), 1)
                if values.get("prompt_tokens", 0) > 0 else None
            ),
        }
        for model, values in model_rank.items()
    ], key=lambda x: (x.get("tokens", 0), x.get("calls", 0)), reverse=True)
    session_top10 = sorted([
        {
            "session": key,
            "tokens": values["tokens"],
            "calls": values["calls"],
            "last_time": values["last_time"],
        }
        for key, values in session_tokens_1d.items()
    ], key=lambda x: (x.get("tokens", 0), x.get("calls", 0)), reverse=True)[:10]
    # 累加器里的 history 会一直增长，这里只取最近 30 条给前端；
    # 同时把累加器内部也裁一下，避免长期运行后列表无限膨胀
    history = acc["api_request_history"]
    if len(history) > 200:
        del history[:-200]
    api_request_history = sorted(history, key=lambda x: x.get("timestamp", 0), reverse=True)[:30]

    total_api_calls = sum(item.get("calls", 0) for item in model_rank_list)
    total_api_tokens = sum(item.get("tokens", 0) for item in model_rank_list)
    total_success_calls = sum(item.get("success", 0) for item in model_rank_list)
    total_failure_calls = sum(item.get("failure", 0) for item in model_rank_list)
    completed_calls = total_success_calls + total_failure_calls
    total_prompt_tokens = int(acc.get("total_prompt_tokens", 0) or 0)
    total_cached_tokens = int(acc.get("total_cached_tokens", 0) or 0)
    cache_hit_rate = (
        round(min(100.0, total_cached_tokens * 100.0 / total_prompt_tokens), 1)
        if total_prompt_tokens > 0 else None
    )
    success_rate = (
        round(total_success_calls * 100.0 / completed_calls, 1)
        if completed_calls > 0 else None
    )
    avg_tokens_per_call = round(total_api_tokens / total_success_calls) if total_success_calls > 0 else 0

    result = {
        "summary": {
            "message_count": total_messages,
            "api_calls": total_api_calls,
            "api_tokens": total_api_tokens,
            "model_count": len(model_rank_list),
            "success_calls": total_success_calls,
            "failure_calls": total_failure_calls,
            "success_rate": success_rate,
            "avg_tokens_per_call": avg_tokens_per_call,
            "total_prompt_tokens": total_prompt_tokens,
            "total_cached_tokens": total_cached_tokens,
            "cache_hit_rate": cache_hit_rate,
            "cache_measured_calls": int(acc.get("cache_measured_calls", 0) or 0),
        },
        "message_scene": [
            {"label": label, "value": value}
            for label, value in message_scene.items()
        ],
        "message_trend": message_trend_list,
        "api_history": api_request_history,
        "model_ranking": model_rank_list,
        "token_trend_1d": token_trend_list,
        "session_tokens_top10_1d": session_top10,
        "generated_at": now,
        "has_data": bool(total_messages or total_api_calls),
    }
    with _statistics_cache_lock:
        _statistics_cache["data"] = result
        _statistics_cache["timestamp"] = now
    return result


from webui_core.versioning import compare_versions as _compare_versions
from webui_core.versioning import parse_version_parts as _parse_version_parts

def _set_update_install_status(state: str, text: str, detail: str = "") -> None:
    global _update_install_status
    _update_install_status = {
        "state": str(state or "idle"),
        "text": str(text or ""),
        "detail": str(detail or ""),
        "updated_at": int(time.time()),
    }


def _extract_model_context_window(item: Dict[str, Any]) -> int:
    """从 /v1/models 单条记录里尽力挖出上下文窗口 token 数。

    OpenAI 官方接口不返回这个字段，但各家中转站/自建网关几乎都会带，只是键名各异：
    One API / new-api 用 context_length，vLLM 用 max_model_len，
    OpenRouter 顶层给 context_length、也可能塞在 top_provider 里。
    挖不到就返回 0，交给用户手填。
    """
    if not isinstance(item, dict):
        return 0
    candidates = (
        "context_length", "context_window", "max_model_len", "max_context_length",
        "max_input_tokens", "n_ctx",
    )
    nests = ("top_provider", "limit", "limits", "meta", "metadata", "spec")
    for key in candidates:
        try:
            value = int(float(item.get(key) or 0))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    for nest in nests:
        sub = item.get(nest)
        if not isinstance(sub, dict):
            continue
        for key in candidates + ("context",):
            try:
                value = int(float(sub.get(key) or 0))
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return 0


def _resolve_python_executable() -> str:
    """尽量解析出当前环境可用的 Python 可执行文件路径。"""
    candidates = []
    seen = set()

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        # 排除空字符串或仅仅是一个空参数
        if not text or text in seen:
            return
        seen.add(text)
        candidates.append(text)

    if sys.executable and str(sys.executable).strip():
        _add(sys.executable)

    for arg in getattr(sys, "orig_argv", []) or []:
        if arg and not str(arg).startswith("-"):
            # 有时 orig_argv 里的 python 可能是命令名
            if "python" in str(arg).lower() or "py" == str(arg).lower():
                _add(arg)

    argv0 = str((sys.argv or [""])[0] or "").strip()
    if argv0 and not argv0.endswith(".py"):
        _add(argv0)

    for name in ("python3", "python", "py"):
        found = shutil.which(name)
        if found:
            _add(found)

    for candidate in candidates:
        # 排除空字符串
        if not candidate:
            continue
        if os.path.isabs(candidate) and os.path.exists(candidate):
            return candidate
        found = shutil.which(candidate)
        if found:
            return found

    # 如果实在找不到，回退到当前环境的 "python"
    return "python"


def _copy_tree_contents(src: Path, dst: Path, skip_names: set[str] = None):
    if skip_names is None:
        skip_names = set()
    for item in src.iterdir():
        if item.name in skip_names:
            continue
        target = dst / item.name
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            _copy_tree_contents(item, target, skip_names)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)


UPDATE_SKIP_NAMES = {".git", ".github", "config_backup", "data", "temps", "Tools", "__pycache__", "my_bot.lock", "my_bot.pid", "update_backup"}


def _get_github_download_mirrors() -> list[str]:
    """GitHub 更新镜像前缀。空字符串表示直连。

    用户可在 WebUI / config.json 里配置：
      Others.github_download_mirrors = ["https://your-proxy.example/"]

    切换策略固定为：先直连 GitHub，失败后再按用户配置的镜像依次尝试。
    每个镜像会按 `prefix + github_url` 拼接，例如：
      https://your-proxy.example/https://github.com/{repo}/releases/latest
    """
    values = [""]
    try:
        cfg = read_json(CONFIG_PATH, {})
        raw = (cfg.get("Others") or {}).get("github_download_mirrors")
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.splitlines() if x.strip()]
        if isinstance(raw, list):
            for item in raw:
                text = str(item or "").strip()
                if not text:
                    continue
                if text.lower() in {"direct", "github", "直连"}:
                    text = ""
                elif not text.endswith("/"):
                    text += "/"
                if text not in values:
                    values.append(text)
    except Exception:
        pass
    return values


def _get_http_proxy() -> str:
    try:
        return str((read_json(CONFIG_PATH, {}).get("Others") or {}).get("http_proxy") or "").strip()
    except Exception:
        return ""

def _make_opener(proxy: str = ""):
    """GitHub / 更新检查等自身请求用的 opener，走全局 Others.http_proxy。"""
    if not proxy:
        proxy = _get_http_proxy()
    if proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener()


def _make_provider_opener(proxy_or_endpoint):
    """提供商请求专用 opener：只认该提供商自己的 http_proxy，不回退全局代理。

    传入可以是代理字符串，也可以是带 http_proxy 的 endpoint / provider 字典。
    ProxyHandler({}) 会显式禁用代理，避免继承环境变量里的 HTTP_PROXY。
    """
    if isinstance(proxy_or_endpoint, dict):
        proxy = str(proxy_or_endpoint.get("http_proxy", "") or "").strip()
    else:
        proxy = str(proxy_or_endpoint or "").strip()
    proxy = _normalize_proxy_url(proxy)
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
    return urllib.request.build_opener(handler)


def _github_accelerated_urls(github_url: str) -> list[str]:
    result = []
    for prefix in _get_github_download_mirrors():
        url = github_url if not prefix else prefix + github_url
        if url not in result:
            result.append(url)
    return result


def _update_source_label(url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.netloc or "github.com"
        return "GitHub 直连" if host.lower() == "github.com" else host
    except Exception:
        return "未知更新源"


def _create_update_backup(version: str) -> Path:
    """更新前备份当前项目核心文件，失败时可回滚。"""
    safe_version = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(version or "unknown"))[:80]
    backup_root = BASE_DIR / "update_backup"
    backup_dir = backup_root / f"before_{safe_version}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    _copy_tree_contents(BASE_DIR, backup_dir, skip_names=UPDATE_SKIP_NAMES)
    return backup_dir


def _restore_update_backup(backup_dir: Path) -> None:
    """从更新备份回滚。为避免新版本残留文件干扰，先清理可覆盖区域，再拷回备份。"""
    if not backup_dir or not backup_dir.exists():
        return
    for item in BASE_DIR.iterdir():
        if item.name in UPDATE_SKIP_NAMES:
            continue
        try:
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        except Exception as e:
            print(f"[更新回滚] 清理 {item} 失败，继续尝试覆盖：{e}")
    _copy_tree_contents(backup_dir, BASE_DIR, skip_names=set())


def set_pre_restart_callback(fn) -> None:
    """供外部注册：自动更新完成在拉起新进程之前会被调用一次，
    用来保存内存状态、释放外部资源等。失败不会中断重启流程。
    """
    global _pre_restart_callback
    _pre_restart_callback = fn


def set_qq_send_callback(fn) -> None:
    """供 main.py 注册通过当前 OneBot / Hyper 连接发消息的同步入口。"""
    global _qq_send_callback
    _qq_send_callback = fn


def set_debug_self_message_callback(fn) -> None:
    """供 main.py 注册调试用的“给机器人自己发消息”入口。"""
    global _debug_self_message_callback
    _debug_self_message_callback = fn



def set_chatroom_agent_callbacks(send_fn, stop_fn=None, split_fn=None, filter_fn=None) -> None:
    """供 main.py 注册统一聊天室 Agent 入口、中断入口、回复分段与回复过滤关键词检测。"""
    global _chatroom_agent_callback, _chatroom_stop_callback, _chatroom_split_callback, _chatroom_filter_callback
    _chatroom_agent_callback = send_fn
    _chatroom_stop_callback = stop_fn
    _chatroom_split_callback = split_fn
    _chatroom_filter_callback = filter_fn


def is_feature_enabled_now(key: str, default: bool = True) -> bool:
    """每次读取当前 config.json，使功能开关无需重启即可生效。"""
    raw = read_json(CONFIG_PATH, {}).get("FeatureSwitches", {})
    fallback = DEFAULT_FEATURE_SWITCHES.get(key, default)
    if isinstance(raw, dict) and key in raw:
        return normalize_bool_config(raw.get(key), default=fallback)
    return normalize_bool_config(fallback, default=default)


_trace_store_fallback = None


def _trace_store():
    """取 AI 追踪存储。

    正常部署下 WebUI 是 main.py 的线程，import __main__ 拿到的就是同一个
    TraceStore 单例，读写共享同一把锁。仅在独立运行 webui.py 时才懒建兜底实例，
    此时 Bot 没在跑，不存在并发写。
    """
    global _trace_store_fallback
    try:
        import __main__ as main_mod  # type: ignore
        store = getattr(main_mod, "trace_store", None)
        if store is not None:
            return store
    except Exception:
        pass
    if _trace_store_fallback is None:
        from bot.trace_store import create_trace_store
        _trace_store_fallback = create_trace_store(register_atexit=False)
    return _trace_store_fallback


def _restart_current_process_after_update() -> None:
    """自动更新完成后，拉起新进程并退出旧进程。

    要点：
      1) 启动新进程前调用 _pre_restart_callback，让旧进程先保存状态、释放外部资源；
      2) 旧进程退出前先 stop_webui / flush，并把等待时间放大到 1.8s 给新进程喘息；
      3) 保留原 close_fds，但显式 stdin=DEVNULL/stdout=stderr，避免句柄继承问题。
    """
    # 先执行外部收尾回调（仅旧进程一次）。main.py 注册的是
    # save_state_before_restart：保存记忆/统计并释放目录锁——下面用
    # os._exit(0) 退出，atexit 不会触发，这里不做就等于丢数据。
    try:
        if callable(_pre_restart_callback):
            try:
                _pre_restart_callback("重启")
            except TypeError:
                # 兼容不接受参数的旧回调
                _pre_restart_callback()
    except Exception as e:
        print(f"[更新] pre_restart 回调失败（忽略继续）：{e}")

    # 再停 WebUI（释放端口，避免新旧进程抢同端口）
    try:
        stop_webui()
    except Exception:
        pass

    argv = []
    orig_argv = [str(x).strip() for x in (getattr(sys, "orig_argv", []) or []) if str(x or "").strip()]
    if orig_argv:
        argv = orig_argv
    else:
        python_exe = _resolve_python_executable()
        argv = [python_exe] + list(sys.argv)

    try:
        if os.name == "nt":
            # Windows 下继续继承当前控制台，更新后能直接在原窗口看到新进程日志。
            subprocess.Popen(
                argv,
                cwd=str(BASE_DIR),
                close_fds=False,
            )
        else:
            # Linux/macOS 下旧进程退出时，终端/SSH 可能给同一进程组发送 SIGHUP。
            # 新进程必须脱离旧会话，否则会出现“安装完成后窗口没了、服务没起来”。
            log_dir = BASE_DIR / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            # 注意：log_file 必须保持打开，不能放在 with 里随 Popen 后关闭。
            # 否则新进程启动时 stdout 指向已关闭的 fd，会直接崩溃退出。
            stdin = open(os.devnull, "rb")
            log_file = open(log_dir / "update-restart.log", "ab", buffering=0)
            # 日志内容是新进程 stdout 的原样重定向，本身没有时间戳；
            # 这里在每次重启前写一行带时间的分隔头，方便区分每次重启的输出。
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            log_file.write(f"\n===== [{stamp}] 自动更新重启，启动新进程 =====\n".encode("utf-8"))
            subprocess.Popen(
                argv,
                cwd=str(BASE_DIR),
                stdin=stdin,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                close_fds=True,
                start_new_session=True,
            )
            # 父进程不再需要使用这两个 fd，关闭自己的副本；新进程继承的副本不受影响。
            stdin.close()
            log_file.close()
    except Exception as e:
        raise RuntimeError(f"启动新进程失败: {e}") from e

    def _exit_later():
        try:
            time.sleep(1.8)
        finally:
            os._exit(0)

    threading.Thread(target=_exit_later, name="XcBot-ExitAfterUpdate", daemon=True).start()


def restart_bot_process(reason: str = "手动重启") -> None:
    """重启整个进程。复用自动更新那套拉起新进程 + 退出旧进程的流程。

    自动更新的重启路径已经处理好了 Windows 控制台继承、Linux 脱离会话、
    pre_restart 回调保存记忆、以及先 stop_webui 释放端口这些细节，
    这里没有理由再写一份。
    """
    print(f"[重启] {reason}，正在启动新进程…")
    _restart_current_process_after_update()


def install_latest_update() -> None:
    if not _update_install_lock.acquire(blocking=False):
        raise RuntimeError("已有更新任务正在执行")

    def _worker():
        update_backup_dir = None
        rollback_done = False
        try:
            info = fetch_update_info(force=True)
            latest_version = str(info.get("latest_version") or "").strip()
            tag_name = str(info.get("tag_name") or latest_version).strip()
            asset_zip_url = str(info.get("asset_zip_url") or "").strip()
            zip_url = str(info.get("zipball_url") or "").strip()
            if not latest_version:
                raise RuntimeError("未获取到可安装的更新包")

            _set_update_install_status("downloading", "正在下载更新", latest_version)
            with tempfile.TemporaryDirectory(prefix="xcbot_update_") as tmp:
                tmp_dir = Path(tmp)
                zip_path = tmp_dir / "update.zip"
                extract_dir = tmp_dir / "extract"
                old_config_copy = tmp_dir / "config-old.json"
                had_old_config = CONFIG_PATH.exists()

                download_candidates = []
                cfg_for_repo = read_json(CONFIG_PATH, {})
                repo = str((cfg_for_repo.get("Others") or {}).get("github_repo", "") or "").strip() or GITHUB_REPO
                raw_tag = urllib.parse.quote(tag_name)
                github_asset_url = asset_zip_url or (
                    f"https://github.com/{repo}/releases/download/{raw_tag}/XcBot.zip"
                    if repo and tag_name else ""
                )
                github_zip_url = zip_url or (f"https://github.com/{repo}/archive/refs/tags/{raw_tag}.zip" if repo and tag_name else "")
                # Release 附件是发布者实际上传的成品包；GitHub 自动生成的 Tag
                # 源码包可能与附件内容不同，因此附件必须优先，Tag 仅作后备。
                if github_asset_url:
                    download_candidates.extend(_github_accelerated_urls(github_asset_url))
                if github_zip_url:
                    for candidate in _github_accelerated_urls(github_zip_url):
                        if candidate not in download_candidates:
                            download_candidates.append(candidate)
                if not download_candidates:
                    raise RuntimeError("未获取到可下载的更新地址")

                last_error = None
                tried = []
                for candidate in download_candidates:
                    tried.append(candidate)
                    try:
                        _set_update_install_status("downloading", f"正在下载更新（{urllib.parse.urlparse(candidate).netloc or 'github.com'}）", latest_version)
                        req = urllib.request.Request(
                            candidate,
                            headers={
                                "User-Agent": "XcBot-WebUI/1.0",
                                "Accept": "*/*",
                            },
                        )
                        with _make_opener().open(req, timeout=60) as resp, zip_path.open("wb") as f:
                            _read_capped_response(resp, sink=f)
                        last_error = None
                        print(f"[更新] 下载成功: {candidate}")
                        break
                    except Exception as download_error:
                        last_error = download_error
                        print(f"[更新] 下载失败，尝试下一个镜像: {candidate} -> {download_error}")
                if last_error is not None:
                    raise RuntimeError(f"所有下载源均失败，最后错误: {last_error}\n已尝试:\n" + "\n".join(tried))

                _set_update_install_status("extracting", "正在解压更新", latest_version)
                extract_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(zip_path, "r") as zf:
                    _check_zip_safety(zf)
                    extract_root = extract_dir.resolve()
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        safe_rel = _safe_extract_relpath(info.filename)
                        if not safe_rel:
                            print(f"[更新] 跳过可疑路径: {info.filename}")
                            continue
                        out = (extract_root / safe_rel).resolve()
                        try:
                            out.relative_to(extract_root)
                        except ValueError:
                            print(f"[更新] 跳过越界路径: {info.filename}")
                            continue
                        out.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info, "r") as src, out.open("wb") as dst:
                            shutil.copyfileobj(src, dst)

                # Release 附件通常把 main.py 直接放在 ZIP 根目录；GitHub 自动
                # 生成的 Tag ZIP 则会额外套一层 "repo-tag" 目录。两种都支持，
                # 并用项目标志文件识别根目录，不能随便取第一个子目录。
                if (extract_dir / "main.py").is_file() and (extract_dir / "webui.py").is_file():
                    release_root = extract_dir
                else:
                    candidates = [
                        x for x in extract_dir.iterdir()
                        if x.is_dir() and (x / "main.py").is_file() and (x / "webui.py").is_file()
                    ]
                    if len(candidates) != 1:
                        raise RuntimeError(
                            "更新包解压失败：未找到唯一项目目录"
                            f"（候选数量 {len(candidates)}）"
                        )
                    release_root = candidates[0]

                if had_old_config:
                    shutil.copy2(CONFIG_PATH, old_config_copy)

                _set_update_install_status("backup", "正在备份当前版本", latest_version)
                update_backup_dir = _create_update_backup(latest_version)
                print(f"[更新] 当前版本已备份到: {update_backup_dir}")

                try:
                    _set_update_install_status("installing", "正在安装更新", latest_version)
                    _copy_tree_contents(release_root, BASE_DIR, skip_names=UPDATE_SKIP_NAMES)

                    if had_old_config and old_config_copy.exists() and CONFIG_PATH.exists():
                        _set_update_install_status("migrating", "正在迁移配置", latest_version)
                        from config_migrate import migrate as migrate_config
                        migrate_config(
                            str(old_config_copy),
                            str(CONFIG_PATH),
                            str(BASE_DIR / "config_backup"),
                            remove_old=True,
                        )
                    else:
                        print("[更新] 未找到旧版 config.json，已直接使用新版本自带 config.json。")

                    try:
                        cfg = read_json(CONFIG_PATH, {})
                        if not isinstance(cfg, dict):
                            cfg = {}
                        others = cfg.get("Others", {})
                        if not isinstance(others, dict):
                            others = {}
                            cfg["Others"] = others
                        others["version_name"] = latest_version
                        write_json(CONFIG_PATH, cfg)
                    except Exception as version_error:
                        print(f"[更新] 同步 config.json 版本号失败: {version_error}")

                    _set_update_install_status("dependencies", "正在安装依赖", latest_version)
                    python_exe = _resolve_python_executable()
                    result = subprocess.run(
                        [python_exe, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt"), "--disable-pip-version-check"],
                        cwd=str(BASE_DIR),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=True,
                    )
                    if result.stdout:
                        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
                except Exception:
                    if update_backup_dir and update_backup_dir.exists():
                        _set_update_install_status("rollback", "更新失败，正在回滚", latest_version)
                        _restore_update_backup(update_backup_dir)
                        rollback_done = True
                        print(f"[更新回滚] 已从备份恢复: {update_backup_dir}")
                    raise

            _set_update_install_status("restarting", "安装完成，正在重启", latest_version)
            with _update_cache_lock:
                _update_cache["timestamp"] = 0.0
                _update_cache["data"] = None
            _restart_current_process_after_update()
        except Exception as e:
            detail = str(e)
            if isinstance(e, subprocess.CalledProcessError):
                output = getattr(e, "stdout", None) or getattr(e, "output", None) or getattr(e, "stderr", None) or ""
                if isinstance(output, bytes):
                    output = output.decode("utf-8", errors="replace")
                if output:
                    detail += "\n" + str(output).rstrip()
            if rollback_done:
                detail = "更新失败，已自动回滚。\n" + detail
            elif update_backup_dir:
                detail = f"更新失败，备份保留在 {update_backup_dir}。\n" + detail
            _set_update_install_status("error", "更新失败", detail)
            print(f"自动更新失败: {detail}")
            traceback.print_exc()
        finally:
            _update_install_lock.release()

    threading.Thread(target=_worker, name="XcBot-AutoUpdate", daemon=True).start()


def _scrape_latest_tag_via_redirect(repo: str, timeout: float = 6.0) -> Tuple[str, str]:
    """不走 GitHub API，靠 `/releases/latest` 的 302 重定向拿 tag。

    支持 GitHub 加速/镜像：先直连，再按 Others.github_download_mirrors 配置的前缀尝试。
    例如 prefix=https://gh.llkk.cc/ 时访问：
      https://gh.llkk.cc/https://github.com/{repo}/releases/latest
    """
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    proxy = _get_http_proxy()
    handlers = [_NoRedirect]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    github_url = f"https://github.com/{repo}/releases/latest"
    last_error = None
    for url in _github_accelerated_urls(github_url):
        req = urllib.request.Request(url, headers={"User-Agent": "XcBot-WebUI/1.0"})
        final_url = ""
        try:
            with opener.open(req, timeout=timeout) as resp:
                final_url = resp.geturl()
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                final_url = e.headers.get("Location", "") or ""
            else:
                last_error = e
                continue
        except Exception as e:
            last_error = e
            continue

        if not final_url:
            last_error = RuntimeError("未拿到 GitHub releases 重定向地址")
            continue

        # 兼容直连或镜像后 URL：.../releases/tag/<tag>
        m = re.search(r"/releases/tag/([^/?#]+)", final_url)
        if not m:
            last_error = RuntimeError(f"无法从重定向地址提取 tag：{final_url}")
            continue
        tag = urllib.parse.unquote(m.group(1))
        return tag, f"https://github.com/{repo}/releases/tag/{urllib.parse.quote(tag)}"

    if last_error:
        raise last_error
    raise RuntimeError("未拿到 GitHub releases 重定向地址")


def _scrape_release_atom(repo: str, target_tag: str, timeout: float = 6.0) -> Dict[str, str]:
    """读 `/releases.atom`（公开 RSS feed），补全 release 标题/时间/正文。

    也会走可配置镜像，失败时返回空字段，不影响主流程。
    """
    out = {"release_name": "", "published_at": "", "body": ""}
    raw = ""
    github_url = f"https://github.com/{repo}/releases.atom"
    for url in _github_accelerated_urls(github_url):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "XcBot-WebUI/1.0"})
            with _make_opener().open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            if raw:
                break
        except Exception:
            continue
    if not raw:
        return out

    # 用极简正则解析 entry，避免引入 XML 解析器及命名空间复杂度
    entries = re.findall(r"<entry>(.*?)</entry>", raw, flags=re.DOTALL)
    for entry in entries:
        id_match = re.search(r"<id>([^<]+)</id>", entry)
        if not id_match:
            continue
        # id 形如 tag:github.com,2008:Repository/12345/v1.2.3
        if not id_match.group(1).rstrip().endswith("/" + target_tag):
            continue
        title_match = re.search(r"<title>([^<]*)</title>", entry)
        updated_match = re.search(r"<updated>([^<]+)</updated>", entry)
        content_match = re.search(r"<content[^>]*>(.*?)</content>", entry, flags=re.DOTALL)
        if title_match:
            out["release_name"] = html.unescape(title_match.group(1).strip())
        if updated_match:
            out["published_at"] = updated_match.group(1).strip()
        if content_match:
            # content 是 HTML 片段，剥掉标签当纯文本展示（避免在 WebUI 里渲染 raw HTML）
            text = re.sub(r"<[^>]+>", "", content_match.group(1))
            out["body"] = html.unescape(text).strip()
        break
    return out


def get_cached_update_info() -> Dict[str, Any]:
    with _update_cache_lock:
        cached = _update_cache.get("data")
        if isinstance(cached, dict):
            return dict(cached)
    return dict(_UPDATE_UNKNOWN)


def _safe_len(value: Any) -> int:
    try:
        return len(value)
    except Exception:
        return 0


def _debug_runtime_snapshot() -> Dict[str, Any]:
    snapshot: Dict[str, Any] = {
        "generated_at": int(time.time()),
        "gc": {
            "counts": list(gc.get_count()),
            "thresholds": list(gc.get_threshold()),
            # ponytail: gc.get_objects() 在大进程里会分配几百MB临时列表，每3s触发一次会OOM，改为gc.get_count()之和估算
            "tracked_objects": sum(gc.get_count()),
        },
        "webui": {
            "log_buffer": _safe_len(_log_buffer),
            "update_cache": bool(_update_cache.get("data")),
            "update_cache_age_seconds": int(max(0, time.time() - float(_update_cache.get("timestamp") or 0))) if _update_cache.get("timestamp") else None,
            "server_alive": _server is not None,
            "host": get_webui_config().get("host"),
            "port": get_actual_webui_port(),
            "configured_port": get_webui_config().get("port"),
            "has_access_token": bool(str(get_webui_config().get("access_token") or "").strip()),
        },
        # 前端读 debug.resource_usage；原先只放在 status 顶层导致调试页资源全是 0
        "resource_usage": _get_resource_usage(),
        "update_install": dict(_update_install_status),
        "runtime": {},
    }

    # —— 系统级资源（不依赖 bot 主模块）——
    try:
        import psutil  # type: ignore
        vm = psutil.virtual_memory()
        snapshot["system"] = {
            "memory_total_mb": round(vm.total / 1024 / 1024, 1),
            "memory_used_mb": round(vm.used / 1024 / 1024, 1),
            "memory_available_mb": round(vm.available / 1024 / 1024, 1),
            "memory_percent": round(float(vm.percent), 1),
            "boot_time": int(getattr(psutil, "boot_time", lambda: 0)() or 0),
        }
        try:
            du = psutil.disk_usage(str(BASE_DIR))
            snapshot["system"]["disk_total_gb"] = round(du.total / 1024 / 1024 / 1024, 2)
            snapshot["system"]["disk_used_gb"] = round(du.used / 1024 / 1024 / 1024, 2)
            snapshot["system"]["disk_free_gb"] = round(du.free / 1024 / 1024 / 1024, 2)
            snapshot["system"]["disk_percent"] = round(float(du.percent), 1)
        except Exception:
            pass
        try:
            proc = psutil.Process(os.getpid())
            snapshot["process"] = {
                "pid": proc.pid,
                "create_time": int(proc.create_time()),
                "status": str(proc.status()),
                "num_handles": int(proc.num_handles()) if hasattr(proc, "num_handles") else None,
                "cwd": str(proc.cwd()),
            }
            threads = []
            for t in proc.threads()[:30]:
                threads.append({"id": int(getattr(t, "id", 0) or 0), "user_time": round(float(getattr(t, "user_time", 0) or 0), 2), "system_time": round(float(getattr(t, "system_time", 0) or 0), 2)})
            snapshot["process"]["thread_samples"] = threads
            # 命名线程（Python 层）
            import threading as _threading
            snapshot["process"]["thread_names"] = [th.name for th in _threading.enumerate()][:40]
        except Exception:
            pass
    except Exception as e:
        snapshot["system_error"] = repr(e)

    # —— 本地目录体量（temps / data / plugins）——
    try:
        def _dir_stats(path: Path, max_files: int = 5000) -> Dict[str, Any]:
            if not path.exists():
                return {"exists": False, "files": 0, "size_mb": 0}
            files = 0
            size = 0
            for root, _, names in os.walk(path):
                for name in names:
                    files += 1
                    if files > max_files:
                        return {"exists": True, "files": files, "size_mb": round(size / 1024 / 1024, 2), "truncated": True}
                    try:
                        size += (Path(root) / name).stat().st_size
                    except Exception:
                        pass
            return {"exists": True, "files": files, "size_mb": round(size / 1024 / 1024, 2), "truncated": False}

        snapshot["paths"] = {
            "base_dir": str(BASE_DIR),
            "temps": _dir_stats(BASE_DIR / "temps"),
            "data": _dir_stats(BASE_DIR / "data"),
            "plugins": _dir_stats(PLUGIN_DIR),
            "config_exists": CONFIG_PATH.exists(),
            "config_size_kb": round(CONFIG_PATH.stat().st_size / 1024, 2) if CONFIG_PATH.exists() else 0,
        }
    except Exception as e:
        snapshot["paths_error"] = repr(e)

    # —— webui 自身的连接状态（不依赖 bot 进程）——
    try:
        snapshot["connection"] = dict(_connection_status)
    except Exception:
        pass

    try:
        import __main__ as main_mod  # type: ignore
        runtime: Dict[str, Any] = {}

        nickname_cache = getattr(main_mod, "nickname_cache", None)
        if nickname_cache is not None:
            runtime["nickname_cache"] = {
                "items": _safe_len(nickname_cache),
                "max": getattr(main_mod, "MAX_NICKNAME_CACHE", None),
            }

        chat_db = getattr(main_mod, "chat_db", None)
        if isinstance(chat_db, dict):
            group_rows = []
            total_history = 0
            for group_id, data in chat_db.items():
                history = data.get("history", []) if isinstance(data, dict) else []
                count = _safe_len(history)
                total_history += count
                group_rows.append({"group": str(group_id), "history": count, "tokens": data.get("token_counter", 0) if isinstance(data, dict) else 0})
            group_rows.sort(key=lambda r: r["history"], reverse=True)
            runtime["chat_db"] = {"groups": _safe_len(chat_db), "history_total": total_history, "top_groups": group_rows[:20]}

        token_stats = getattr(main_mod, "token_stats", None)
        if token_stats is not None:
            try:
                # 触发 24h 窗口裁剪，保证 total_tokens 等是滚动窗口值
                if hasattr(token_stats, "get_stats"):
                    token_stats.get_stats()
            except Exception:
                pass
            runtime["token_stats"] = {
                "total_tokens": getattr(token_stats, "total_tokens", 0),
                "sessions": _safe_len(getattr(token_stats, "session_tokens", {})),
                "users": _safe_len(getattr(token_stats, "user_tokens", {})),
                "groups": _safe_len(getattr(token_stats, "group_tokens", {})),
                "detail_sessions": _safe_len(getattr(token_stats, "detailed_stats", {})),
                "window_hours": 24,
            }
            # Top sessions by tokens if available
            try:
                session_tokens = getattr(token_stats, "session_tokens", {}) or {}
                if isinstance(session_tokens, dict) and session_tokens:
                    top = sorted(
                        [{"session": str(k), "tokens": int(v or 0)} for k, v in session_tokens.items()],
                        key=lambda x: x["tokens"],
                        reverse=True,
                    )[:15]
                    runtime["token_stats"]["top_sessions"] = top
            except Exception:
                pass

        # —— 增强上下文管理器 cmc（当前真实使用的上下文）——
        cmc = getattr(main_mod, "cmc", None)
        if cmc is not None:
            groups = getattr(cmc, "groups", {}) or {}
            privates = getattr(cmc, "private_chats", {}) or {}
            def _ctx_msgs(c):
                try:
                    fn = getattr(c, "get_message_count", None)
                    if callable(fn):
                        return int(fn())
                    return _safe_len(getattr(c, "history", []))
                except Exception:
                    return 0
            client_pool = 0
            top_ctx = []
            for kind, mapping in (("group", groups), ("private", privates)):
                for sid, c in list(mapping.items())[:200]:
                    msgs = _ctx_msgs(c)
                    client_pool += _safe_len(getattr(c, "_client_pool", {}))
                    top_ctx.append({
                        "kind": kind,
                        "id": str(sid),
                        "messages": msgs,
                        "tokens": int(getattr(c, "total_tokens", 0) or 0),
                        "calls": int(getattr(c, "total_calls", 0) or 0),
                    })
            top_ctx.sort(key=lambda x: (x["messages"], x["tokens"]), reverse=True)
            ctx_info = {
                "group_contexts": _safe_len(groups),
                "private_contexts": _safe_len(privates),
                "loaded_messages": sum(item["messages"] for item in top_ctx),
                "client_pool": client_pool,
                "top_contexts": top_ctx[:15],
            }
            compressor = getattr(cmc, "compressor", None)
            if compressor is not None:
                try:
                    cstat = compressor.get_compression_stats() if hasattr(compressor, "get_compression_stats") else {}
                except Exception:
                    cstat = {}
                ctx_info["compression"] = {
                    "total_sessions": cstat.get("total_sessions", _safe_len(getattr(compressor, "compression_count", {}))),
                    "total_compressions": cstat.get("total_compressions", 0),
                    "threshold": cstat.get("threshold", getattr(compressor, "compression_threshold", None)),
                    "keep_recent": cstat.get("keep_recent", getattr(compressor, "keep_recent", None)),
                    "client_pool": _safe_len(getattr(compressor, "_client_pool", {})),
                }
            runtime["cmc"] = ctx_info

        # —— 已落盘 AI 记忆 ——
        chat_memory = getattr(main_mod, "chat_memory", None)
        if chat_memory is not None and hasattr(chat_memory, "get_all_sessions"):
            try:
                sess = chat_memory.get_all_sessions() or {}
                runtime["ai_memory"] = {
                    "private": _safe_len(sess.get("private", [])),
                    "group": _safe_len(sess.get("group", [])),
                }
            except Exception:
                pass

        # —— 功能热开关 ——
        get_fs = getattr(main_mod, "get_feature_switches", None)
        if callable(get_fs):
            try:
                fs = get_fs() or {}
                runtime["feature_switches"] = {str(k): bool(v) for k, v in fs.items()}
            except Exception:
                pass
        else:
            # 回退读配置
            try:
                runtime["feature_switches"] = collect_config_bundle().get("feature_switches", {})
            except Exception:
                pass

        # —— API / Key 状态（脱敏，由 key_manager 返回）——
        km = getattr(main_mod, "key_manager", None)
        if km is not None:
            api: Dict[str, Any] = {}
            try:
                if hasattr(km, "get_status_list"):
                    status_list = km.get_status_list() or []
                    now_ts = time.time()
                    kl = getattr(km, "key_list", []) or []
                    active = disabled = multimodal = fails = 0
                    error_items = []
                    for it in kl:
                        if not isinstance(it, dict):
                            continue
                        if it.get("disabled"):
                            disabled += 1
                        else:
                            active += 1
                        if it.get("supports_multimodal"):
                            multimodal += 1
                        fails += int(it.get("fail_count", 0) or 0)
                        if it.get("last_error"):
                            error_items.append({
                                "model": it.get("display_model") or it.get("model") or "",
                                "error": str(it.get("last_error") or "")[:200],
                                "fail_count": int(it.get("fail_count", 0) or 0),
                            })
                    slots = getattr(km, "model_slots", []) or []
                    switch_logs = []
                    if hasattr(km, "get_switch_logs"):
                        try:
                            switch_logs = km.get_switch_logs(15) or []
                        except Exception:
                            switch_logs = list(getattr(km, "switch_logs", []) or [])[-15:]
                    api = {
                        "total": _safe_len(status_list),
                        "active": active,
                        "cooldown": 0,
                        "disabled": disabled,
                        "multimodal": multimodal,
                        "fail_total": fails,
                        "model_slots": _safe_len(slots),
                        "current": km.get_current_display() if hasattr(km, "get_current_display") else "",
                        "default": km.get_default_display() if hasattr(km, "get_default_display") else "",
                        "switch_logs_count": _safe_len(getattr(km, "switch_logs", [])),
                        "switch_logs": switch_logs,
                        "recent_errors": error_items[:12],
                        "items": status_list,
                    }
            except Exception as e:
                api = {"error": repr(e)}
            runtime["api_keys"] = api

        # —— 插件 ——
        loaded = getattr(main_mod, "loaded_plugins", None)
        if loaded is not None:
            runtime["plugins"] = {
                "loaded": _safe_len(loaded),
                "disabled": _safe_len(getattr(main_mod, "disabled_plugins", [])),
                "failed": _safe_len(getattr(main_mod, "failed_plugins", [])),
                "modules": _safe_len(getattr(main_mod, "plugins", [])),
                "loaded_names": [str(x) for x in list(loaded)[:50]],
                "disabled_names": [str(x) for x in list(getattr(main_mod, "disabled_plugins", []) or [])[:50]],
                "failed_names": [str(x) for x in list(getattr(main_mod, "failed_plugins", []) or [])[:50]],
            }

        # —— 权限名单 ——
        perm: Dict[str, Any] = {
            "admin": _safe_len(getattr(main_mod, "ROOT_User", [])),
            "admin_preview": [str(x) for x in list(getattr(main_mod, "ROOT_User", []) or [])[:20]],
        }
        get_bl = getattr(main_mod, "get_all_blacklist", None)
        if callable(get_bl):
            try:
                bl = get_bl()
                perm["blacklist"] = _safe_len(bl)
                if isinstance(bl, (list, tuple, set)):
                    perm["blacklist_preview"] = [str(x) for x in list(bl)[:20]]
            except Exception:
                pass
        runtime["permissions"] = perm

        # —— 连接快照（bot 进程内）——
        conn_snap = getattr(main_mod, "RUNTIME_CONNECTION_SNAPSHOT", None)
        if isinstance(conn_snap, dict):
            runtime["connection_snapshot"] = {str(k): str(v) for k, v in conn_snap.items()}
        hot = getattr(main_mod, "HOT_SWITCH_IN_PROGRESS", None)
        if hot is not None and hasattr(hot, "is_set"):
            try:
                runtime["hot_switch"] = bool(hot.is_set())
            except Exception:
                pass

        # —— 缓存 / 冷却 / 运行时长 ——
        runtime["counters"] = {
            "poke_cooldowns": _safe_len(getattr(main_mod, "poke_cooldowns", {})),
            "summary_groups": _safe_len(getattr(main_mod, "daily_summary_records", {})),
            "generating": bool(getattr(main_mod, "generating", False)),
            "running": bool(getattr(main_mod, "running", False)),
            "bot_name": str(getattr(main_mod, "bot_name", "") or ""),
            "version_name": str(getattr(main_mod, "version_name", "") or ""),
            "reminder": str(getattr(main_mod, "reminder", "") or ""),
            "command_prefixes": list(getattr(main_mod, "command_prefixes", []) or []),
        }
        second_start = getattr(main_mod, "second_start", None)
        if isinstance(second_start, (int, float)):
            runtime["counters"]["uptime_seconds"] = int(time.time() - second_start)

        # —— 聊天室会话（WebUI chatroom 落盘）——
        try:
            chat_dir = CHATROOM_DIR
            if chat_dir.exists():
                sessions = [p for p in chat_dir.glob("*.json") if p.is_file()]
                runtime["webui_chat"] = {
                    "sessions": len(sessions),
                    "size_mb": round(sum(p.stat().st_size for p in sessions) / 1024 / 1024, 2),
                }
        except Exception:
            pass

        snapshot["runtime"] = runtime
    except Exception as e:
        snapshot["runtime_error"] = repr(e)

    return snapshot


def fetch_update_info(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    with _update_cache_lock:
        cached = _update_cache.get("data")
        if not force and cached and (now - float(_update_cache.get("timestamp") or 0)) < 600:
            return dict(cached)

    cfg = read_json(CONFIG_PATH, {})
    others_cfg = cfg.get("Others") or {}
    current_version = str(others_cfg.get("version_name", "") or "").strip()
    repo = str(others_cfg.get("github_repo", "") or "").strip() or GITHUB_REPO

    html_url = f"https://github.com/{repo}/releases/latest" if repo else ""
    result = {
        "repo": repo,
        "current_version": current_version,
        "tag_name": "",
        "latest_version": "",
        "has_update": False,
        "status": "unknown",
        "message": "暂未检查更新",
        "release_name": "",
        "published_at": "",
        "release_url": html_url,
        "asset_zip_url": "",
        "zipball_url": "",
        "body": "",
        "update_sources": _github_accelerated_urls(html_url) if html_url else [],
        "update_source": "",
    }
    if not repo:
        result.update({
            "status": "unknown",
            "message": "未配置 GitHub 仓库（Others.github_repo），已跳过在线检查。",
        })
        with _update_cache_lock:
            _update_cache["timestamp"] = now
            _update_cache["data"] = dict(result)
        return result

    # —— 直接扒 GitHub 网页路径，不走 api.github.com，无 60 次/小时限制 ——
    err_msg = ""
    tag_name = ""
    release_url = html_url
    try:
        tag_name, release_url = _scrape_latest_tag_via_redirect(repo)
    except urllib.error.HTTPError as e:
        code = int(getattr(e, "code", 0) or 0)
        if code == 404:
            err_msg = f"HTTP 404（未找到仓库 {repo} 或它没有 releases，请确认 Others.github_repo）"
        else:
            err_msg = f"HTTP {code}"
    except Exception as e:
        err_msg = str(e)

    if not tag_name:
        result.update({"status": "error", "message": f"获取更新失败：{err_msg or '未知错误'}"})
        with _update_cache_lock:
            _update_cache["timestamp"] = now
            _update_cache["data"] = dict(result)
        return result

    latest_version = tag_name
    # zip 下载地址不依赖 API，按 GitHub 固定 URL 规则拼即可
    asset_zip_url = f"https://github.com/{repo}/releases/download/{urllib.parse.quote(tag_name)}/XcBot.zip"
    zipball_url = f"https://github.com/{repo}/archive/refs/tags/{urllib.parse.quote(tag_name)}.zip"

    # 用 atom feed 补一下名字/时间/正文。失败也无所谓，不阻断。
    extra = _scrape_release_atom(repo, tag_name)
    release_name = extra.get("release_name") or latest_version
    published_at = extra.get("published_at") or ""
    body = extra.get("body") or ""

    compare = _compare_versions(current_version, latest_version) if current_version and latest_version else 0
    has_update = bool(current_version and latest_version and compare < 0)
    if has_update:
        status = "outdated"
        message = f"发现新版本：{latest_version}"
    elif current_version and latest_version:
        status = "latest"
        message = "当前已是最新版本"
    else:
        status = "unknown"
        message = "已获取发布信息，但当前版本号为空"

    result.update({
        "latest_version": latest_version,
        "tag_name": tag_name,
        "has_update": has_update,
        "status": status,
        "message": message,
        "release_name": release_name,
        "published_at": published_at,
        "release_url": release_url,
        "asset_zip_url": asset_zip_url,
        "zipball_url": zipball_url,
        "body": body,
    })

    with _update_cache_lock:
        _update_cache["timestamp"] = now
        _update_cache["data"] = dict(result)
    return result


_plugin_schemas_callback = None


def set_plugin_schemas_callback(callback) -> None:
    """注册 main 的 get_all_plugin_config_schemas；传入 None 时回退到读取 YAML。"""
    if callback is not None and not callable(callback):
        raise TypeError("callback 必须可调用或为 None")
    global _plugin_schemas_callback
    _plugin_schemas_callback = callback


def _read_plugin_metadata(text: str) -> dict:
    import yaml
    try:
        meta = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _visible_plugin_name(name) -> bool:
    return _safe_plugin_config_name(name) and not name.startswith("d_") and name != "__pycache__"


def _collect_plugin_schemas() -> Dict[str, Any]:
    """优先使用注入的运行时 schema，仅在独立运行时读取 YAML。

    获取 schema 时绝不导入 main 或执行插件。
    """
    if _plugin_schemas_callback is not None:
        source = _plugin_schemas_callback()
        source = source if isinstance(source, dict) else {}
    else:
        source = {}
        if PLUGIN_DIR.exists():
            for d in sorted(PLUGIN_DIR.iterdir()):
                if not _visible_plugin_name(d.name):
                    continue
                if d.is_dir():
                    mf = d / "metadata.yaml"
                    try:
                        meta = _read_plugin_metadata(mf.read_text(encoding="utf-8")) if mf.exists() else {}
                    except (OSError, UnicodeError):
                        meta = {}
                    source[d.name] = {"schema": meta.get("config_schema", {})}
            # 独立运行时不导入单文件插件。
            for f in sorted(PLUGIN_DIR.glob("*.py")):
                if _visible_plugin_name(f.stem) and f.stem != "__init__":
                    source.setdefault(f.stem, {"schema": {}})
    cfg = read_json(CONFIG_PATH, {})
    configs = cfg.get("PluginConfigs", {})
    configs = configs if isinstance(configs, dict) else {}
    result = {}
    for name, info in source.items():
        if not _visible_plugin_name(name) or not isinstance(info, dict):
            continue
        raw_schema = info.get("schema", {})
        raw_schema = raw_schema if isinstance(raw_schema, dict) else {}
        schema = {key: copy.deepcopy(spec) for key, spec in raw_schema.items()
                  if _safe_plugin_config_name(key) and isinstance(spec, dict)}
        current = configs.get(name, {})
        current = current if isinstance(current, dict) else {}
        fallback = info.get("values", info.get("current_values", {}))
        fallback = fallback if isinstance(fallback, dict) else {}
        values = {}
        for key, spec in schema.items():
            if key in current:
                values[key] = copy.deepcopy(current[key])
            elif key in fallback and fallback[key] is not None:
                values[key] = copy.deepcopy(fallback[key])
            elif "default" in spec and spec["default"] is not None:
                values[key] = copy.deepcopy(spec["default"])
        result[name] = {"schema": schema, "values": values}
    return result


def _store_metadata(text: str) -> dict:
    # name/path/installed 取自压缩包结构或本地目录，
    # 不能由 metadata 覆盖，尤其不能混入嵌套的 config_schema 字段。
    allowed = {"version", "description", "author", "entry", "min_xcbot_version"}
    return {key: value for key, value in _read_plugin_metadata(text).items()
            if key in allowed and isinstance(value, str)}


def _store_registry() -> list:
    """下载仓库 zip，从每个插件的 metadata.yaml 构建列表，合并本地已安装插件"""
    zip_url = f"https://github.com/{PLUGIN_STORE_REPO}/archive/refs/heads/main.zip"
    raw = None
    for url in _github_accelerated_urls(zip_url):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "XcBot-WebUI"})
            with _make_opener().open(req, timeout=20) as r:
                raw = _read_capped_response(r)
            break
        except Exception:
            pass
    data = []
    if raw:
        repo_short = PLUGIN_STORE_REPO.split("/")[-1]
        prefix = f"{repo_short}-main/plugins/"
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            _check_zip_safety(zf)
            for m in zf.namelist():
                if not m.endswith("/metadata.yaml") or not m.startswith(prefix):
                    continue
                parts = m[len(prefix):].split("/")
                if len(parts) != 2:
                    continue
                plugin_name = parts[0]
                if not _visible_plugin_name(plugin_name):
                    continue
                meta = {"name": plugin_name, "version": "?", "description": "", "author": "-", "path": f"plugins/{plugin_name}", "entry": "setup.py"}
                meta.update(_store_metadata(zf.read(m).decode("utf-8")))
                meta["installed"] = (PLUGIN_DIR / plugin_name).is_dir()
                data.append(meta)
    names_in_registry = {item["name"] for item in data}
    if PLUGIN_DIR.exists():
        for d in sorted(PLUGIN_DIR.iterdir()):
            if d.is_dir() and _visible_plugin_name(d.name) and d.name not in names_in_registry:
                meta = {"name": d.name, "version": "?", "description": "本地插件", "author": "-", "path": "", "installed": True, "local_only": True}
                mf = d / "metadata.yaml"
                if mf.exists():
                    try:
                        meta.update(_store_metadata(mf.read_text(encoding="utf-8")))
                    except Exception:
                        pass
                data.append(meta)
    return data


def _safe_extract_relpath(member: str) -> Optional[str]:
    """规范化 zip 成员相对路径；含穿越/绝对路径时返回 None。"""
    raw = str(member or "").replace("\\", "/").strip()
    if not raw or raw.endswith("/"):
        return None
    # zip 内绝对路径或盘符
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return None
    parts = []
    for part in raw.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


# 解压防护上限。压缩率极高的「zip 炸弹」用几十 KB 的包就能解出几十 GB，
# 只限制压缩包本身的字节数是不够的。
ZIP_MAX_MEMBERS = 3000
ZIP_MAX_MEMBER_BYTES = 32 * 1024 * 1024
ZIP_MAX_TOTAL_BYTES = 256 * 1024 * 1024


# 网络下载压缩包的字节上限。_check_zip_safety 只能在包已经下载完之后检查，
# 所以下载阶段必须自己限量——否则一个几 GB 的响应在检查前就把磁盘/内存吃满。
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024


def _read_capped_response(resp, limit: int = MAX_DOWNLOAD_BYTES, sink=None) -> bytes:
    """按上限读取 HTTP 响应。sink 非空时边读边写文件，返回空 bytes。

    先看 Content-Length 提前拒绝，再边读边累计——只信声明长度是不够的，
    分块传输根本不带这个头。
    """
    declared = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
    if declared and str(declared).isdigit() and int(declared) > limit:
        raise ValueError(f"下载内容过大（声明 {declared} 字节，上限 {limit}）")
    total = 0
    chunks = []
    while True:
        chunk = resp.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError(f"下载内容超过上限（{limit} 字节），已中断")
        if sink is not None:
            sink.write(chunk)
        else:
            chunks.append(chunk)
    return b"" if sink is not None else b"".join(chunks)


def _check_zip_safety(zf, *, max_members: int = ZIP_MAX_MEMBERS,
                      max_member: int = ZIP_MAX_MEMBER_BYTES,
                      max_total: int = ZIP_MAX_TOTAL_BYTES) -> None:
    """按成员数、单文件解压大小和解压总量校验 zip，超限直接抛错。

    用 infolist 里的 file_size 判断，不用真的解压——那正是炸弹想要的。
    """
    infos = zf.infolist()
    if len(infos) > max_members:
        raise ValueError(f"压缩包内文件过多（{len(infos)} 个，上限 {max_members}）")
    total = 0
    for info in infos:
        size = int(getattr(info, "file_size", 0) or 0)
        if size > max_member:
            raise ValueError(
                f"压缩包内单个文件过大（{info.filename} 解压后 {size} 字节，"
                f"上限 {max_member}）"
            )
        total += size
        if total > max_total:
            raise ValueError(f"压缩包解压后总大小超过上限（{max_total} 字节）")


def _safe_write_zip_member(dest_root: Path, rel: str, data: bytes) -> bool:
    """把 zip 成员写到 dest_root 下；越界则跳过。"""
    safe_rel = _safe_extract_relpath(rel)
    if not safe_rel:
        return False
    dest_root = dest_root.resolve()
    out = (dest_root / safe_rel).resolve()
    try:
        out.relative_to(dest_root)
    except ValueError:
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    return True


def _safe_plugin_dest(name: str) -> Path:
    raw = str(name or "").strip()
    if (
        not raw
        or raw in (".", "..")
        or any(ch in raw for ch in ("/", "\\", ":"))
        or any(ord(ch) < 32 for ch in raw)
        or raw.endswith((".", " "))
    ):
        raise ValueError("无效的插件名")
    root = PLUGIN_DIR.resolve()
    dest = (root / raw).resolve()
    if dest.parent != root or dest == root:
        raise ValueError("无效的插件名")
    return dest


def _extract_plugin_zip_safely(raw: bytes, dest: Path) -> int:
    """安全校验并原子替换解压上传的插件 zip。

    要点：
      1) 先完整校验 zip 与成员安全性，解压到临时目录确认有有效文件后再替换 dest，
         避免损坏包覆盖安装时把用户原有的好插件删没；
      2) 仅当 zip 内所有非目录成员共享同一个顶层目录时才剥离该前缀；
         若根目录本身包含文件（如 setup.py + utils/helper.py），则完整保留子目录结构。
    """
    PLUGIN_DIR.mkdir(exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        _check_zip_safety(zf)
        file_members = [m for m in zf.namelist() if not m.endswith("/")]
        if not file_members:
            raise ValueError("插件解压失败：压缩包为空")
        normalized = [m.replace("\\", "/").lstrip("/") for m in file_members]
        first_parts = {p.split("/", 1)[0] for p in normalized if "/" in p}
        has_root_file = any("/" not in p for p in normalized)
        strip_top_dir = (not has_root_file) and len(first_parts) == 1

        staging = dest.parent / f".{dest.name}.staging-{uuid.uuid4().hex[:8]}"
        staging.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            for orig, norm in zip(file_members, normalized):
                rel = norm.split("/", 1)[1] if strip_top_dir else norm
                if _safe_write_zip_member(staging, rel, zf.read(orig)):
                    written += 1
            if written <= 0:
                raise ValueError("插件解压失败：无有效文件或路径不合法")
            backup = None
            if dest.exists():
                backup = dest.parent / f".{dest.name}.backup-{uuid.uuid4().hex[:8]}"
                dest.rename(backup)
            try:
                staging.rename(dest)
            except Exception:
                if backup is not None and backup.exists() and not dest.exists():
                    try:
                        backup.rename(dest)
                    except Exception:
                        pass
                raise
            else:
                if backup is not None:
                    shutil.rmtree(backup, ignore_errors=True)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return written


def _store_install(name: str, path: str) -> str:
    """下载并解压单个插件到 plugins/ 目录，返回安装结果描述"""
    dest = _safe_plugin_dest(name)
    path = str(path or "").replace("\\", "/").strip().strip("/")
    if not path or ".." in path.split("/") or path.startswith("/"):
        raise ValueError("无效的插件路径")
    zip_url = f"https://github.com/{PLUGIN_STORE_REPO}/archive/refs/heads/main.zip"
    urls = _github_accelerated_urls(zip_url)
    last_err = ""
    data = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "XcBot-WebUI"})
            with _make_opener().open(req, timeout=30) as r:
                data = _read_capped_response(r)
            break
        except Exception as e:
            last_err = str(e)
            data = None
    if not data:
        raise RuntimeError(f"下载插件仓库失败：{last_err}")

    PLUGIN_DIR.mkdir(exist_ok=True)
    repo_short = PLUGIN_STORE_REPO.split("/")[-1]
    prefix = f"{repo_short}-main/{path}/"
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        _check_zip_safety(zf)
        members = [m for m in zf.namelist() if m.startswith(prefix) and not m.endswith("/")]
        if not members:
            raise RuntimeError(f"zip 中找不到路径 {prefix}")
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        written = 0
        for m in members:
            rel = m[len(prefix):]
            if _safe_write_zip_member(dest, rel, zf.read(m)):
                written += 1
        if written <= 0:
            shutil.rmtree(dest, ignore_errors=True)
            raise RuntimeError("插件解压失败：无有效文件或路径不合法")

    # 尝试通知 main 重载插件
    try:
        import __main__ as main_mod  # type: ignore
        reload_fn = getattr(main_mod, "load_plugins", None)
        if callable(reload_fn):
            main_mod.plugins = reload_fn()
    except Exception:
        pass
    return f"插件 {name} 已安装到 plugins/{name}，如未自动重载请发送 /重载插件"


def get_status() -> Dict[str, Any]:
    cfg = read_json(CONFIG_PATH, {})
    connection_cfg = cfg.get("Connection", {}) if isinstance(cfg.get("Connection", {}), dict) else {}
    return {
        "project": (cfg.get("Others") or {}).get("project_name", "XcBot"),
        "version": (cfg.get("Others") or {}).get("version_name", ""),
        "bot_name": (cfg.get("Others") or {}).get("bot_name", ""),
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "python": sys.executable,
        "python_version": sys.version,
        "platform": platform.platform(),
        "argv": sys.argv,
        "uptime_seconds": int(time.time() - _started_at),
        "uptime_text": _format_uptime(int(time.time() - _started_at)),
        "resource_usage": _get_resource_usage(),
        "webui": get_webui_config(),
        "connection": {
            "mode": connection_cfg.get("mode", ""),
            "host": connection_cfg.get("host", ""),
            "port": connection_cfg.get("port", ""),
            "listener_host": connection_cfg.get("listener_host", ""),
            "listener_port": connection_cfg.get("listener_port", ""),
        },
        "update": get_cached_update_info(),
        "update_install": dict(_update_install_status),
        "connection_status": dict(_connection_status),
        "feature_switches": collect_config_bundle().get("feature_switches", {}),
        "debug": _debug_runtime_snapshot(),
    }


def _chat_archive():
    from bot.chat_archive import get_chat_archive
    return get_chat_archive()


def _archive_nonnegative_int(value: Any, name: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be an integer")
    if parsed < 0:
        raise ValueError(f"{name} must be non-negative")
    return parsed


def _archive_time_filters(qs):
    result = {}
    for name in ("start_time", "end_time"):
        raw = (qs.get(name) or [""])[0]
        if raw == "":
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{name} must be an epoch-seconds number")
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a finite non-negative epoch-seconds number")
        result[name] = value
    if "start_time" in result and "end_time" in result and result["start_time"] > result["end_time"]:
        raise ValueError("start_time must be less than or equal to end_time")
    return result


def _archive_query_page(qs, query):
    limit = min(100, max(1, _archive_nonnegative_int((qs.get("limit") or ["50"])[0], "limit")))
    offset = _archive_nonnegative_int((qs.get("offset") or ["0"])[0], "offset")
    return query(limit, offset)


def _login_html() -> str:
    # Public login markup reveals only an allow-listed visual variant, never config.
    version = get_webui_config().get("ui_version", "classic")
    if version not in ("classic", "modern"):
        version = "classic"
    return LOGIN_HTML.replace(
        'data-webui-version="classic"',
        f'data-webui-version="{version}" data-webui-version-source="server"',
        1,
    )


def _json_response(handler: BaseHTTPRequestHandler, data: Any, status: int = 200):
    body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
        pass


def _text_response(handler: BaseHTTPRequestHandler, text: str, content_type="text/html; charset=utf-8", status: int = 200, cache: str = "no-store"):
    body = text.encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", cache)
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
        pass


BACKGROUND_EXTS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                   ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}
# 上传的背景图统一存这里。文件名带内容哈希，换图就是换文件名。
BACKGROUND_UPLOAD_DIR = BASE_DIR / "data" / "webui_bg"
MAX_BACKGROUND_BYTES = 12 * 1024 * 1024


def save_uploaded_background(filename: str, raw: bytes) -> str:
    """把浏览器上传的图片存到服务器，返回写进配置的相对路径。

    机器人常跑在远程服务器上，用户通过端口转发访问 WebUI。那种情况下
    在「自定义背景图片」里填本机路径是找不到文件的——服务端按那个路径去
    自己的磁盘上找。所以要支持把图片真正传上来。

    文件名带内容哈希（bg_<hash>.png）。固定叫 background.png 的话，
    换图后 URL 一模一样，浏览器会继续用缓存里的旧图——重启程序、
    刷新页面都没用，因为缓存在浏览器那边。名字变了 URL 就变了，
    这件事不依赖任何缓存头是否被正确遵守。
    """
    ext = Path(str(filename or "")).suffix.lower()
    if ext not in BACKGROUND_EXTS:
        raise ValueError("只支持 jpg / png / webp / gif / bmp")
    if not raw:
        raise ValueError("图片内容为空")
    if len(raw) > MAX_BACKGROUND_BYTES:
        raise ValueError(f"图片过大（上限 {MAX_BACKGROUND_BYTES // 1048576}MB）")
    BACKGROUND_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()[:16]
    target = BACKGROUND_UPLOAD_DIR / f"bg_{digest}{ext}"
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, target)
    # 换图后清掉其他的：只保留当前这张，目录不会越堆越多。
    # 放在写入成功之后做，中途失败时旧图还在，背景不会突然消失。
    for old in BACKGROUND_UPLOAD_DIR.iterdir():
        if old != target and old.is_file() and old.name.lower().startswith(("bg_", "background.")):
            try:
                old.unlink()
            except OSError:
                pass
    return str(target.relative_to(BASE_DIR)).replace("\\", "/")


def _configured_background_image_response(handler: BaseHTTPRequestHandler):
    # 始终以服务端 config 当前配置的背景图为准；URL 上的 v 只用于换图后触发浏览器重取，
    # 不参与选择文件。这样任何设备（哪怕本地 bundle 还是旧的、带着旧 v，甚至旧文件已被
    # 换图时删掉）都能直接拿到当前最新壁纸，不用重启程序、也不用等对端刷新配置。
    # 顺带堵掉旧实现里「v 可传任意路径读盘」的口子。
    path_text = str((read_json(CONFIG_PATH, {}).get("WebUI") or {}).get("background_image", "") or "").strip()
    if not path_text or re.match(r"^https?://", path_text, flags=re.I):
        _json_response(handler, {"ok": False, "error": "未配置本地背景图片"}, 404)
        return
    path = Path(path_text)
    if not path.is_absolute():
        path = BASE_DIR / path
    try:
        resolved = path.resolve()
    except Exception:
        _json_response(handler, {"ok": False, "error": "背景图片路径无效"}, 400)
        return
    # 只允许读程序目录内的图，避免配置被写入越界路径时读到别的文件
    try:
        resolved.relative_to(BASE_DIR.resolve())
    except Exception:
        _json_response(handler, {"ok": False, "error": "背景图片路径越界"}, 400)
        return
    if not resolved.exists() or not resolved.is_file() or resolved.suffix.lower() not in BACKGROUND_EXTS:
        _json_response(handler, {"ok": False, "error": "背景图片不存在或格式不支持"}, 404)
        return
    content_type = BACKGROUND_EXTS.get(resolved.suffix.lower(), "application/octet-stream")
    # 上传的图文件名是 bg_<内容哈希>，内容变则文件名变、URL 自然跟着变，
    # 所以这种图可以放心长缓存：刷新时浏览器直接用本地副本，不再来回校验。
    # 局域网/远程服务器上这次校验的往返正是刷新后「先白一下」的主要来源。
    # 手工放进去、文件名固定的图仍用 no-cache，避免换图后一直显示旧图。
    immutable = bool(re.match(r"^bg_[0-9a-f]{16}\.", resolved.name, re.I))
    cache_control = "public, max-age=31536000, immutable" if immutable else "no-cache"
    # 固定名称的手工背景图也会被覆盖；ETag 必须随内容变化，不能只看文件名。
    body = resolved.read_bytes()
    etag = '"' + (resolved.name if immutable else hashlib.sha256(body).hexdigest()) + '"'
    if handler.headers.get("If-None-Match") == etag:
        try:
            handler.send_response(304)
            handler.send_header("ETag", etag)
            handler.send_header("Cache-Control", cache_control)
            handler.end_headers()
        except Exception:
            pass
        return
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", cache_control)
        handler.send_header("ETag", etag)
        handler.end_headers()
        handler.wfile.write(body)
    except Exception:
        pass


def _binary_response(handler: BaseHTTPRequestHandler, body: bytes, content_type="application/octet-stream",
                     status: int = 200, cache: str = "public, max-age=3600"):
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", cache)
        handler.end_headers()
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
        pass


def _is_loopback_host(host: str) -> bool:
    """判断监听地址是否只有本机可达。

    空字符串和 0.0.0.0 / :: 都表示「所有网卡」，必须算作非回环。
    """
    text = str(host or "").strip().strip("[]")
    if not text:
        return False
    if text.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        # 域名无法判断，保守起见按非回环处理
        return False


def _token_equal(given: str, expected: str) -> bool:
    """恒定时间比较访问 Token。

    不能用 == ：str.__eq__ 在首个不同字符处就返回，攻击者可以逐字符测量响应
    时间把 Token 还原出来。compare_digest 要求两侧同为 bytes 且非 ASCII 会抛
    TypeError，所以统一先 encode。
    """
    try:
        return hmac.compare_digest(
            str(given or "").encode("utf-8"), str(expected or "").encode("utf-8")
        )
    except Exception:
        return False


# ==================== 登录失败冷却 ====================
# 取代原来「Token 至少 8 位」的硬限制：长度不该由程序替用户决定，但短 Token
# 必须有速率限制兜着，否则几千次尝试就能撞开。按来源 IP 记连续失败次数，
# 连错 LOGIN_MAX_FAILS 次锁 LOGIN_LOCK_SECONDS，锁定期内即使 Token 正确也拒绝。
# 30 秒对自己人几乎无感，对爆破却是量级差别：5 次/30 秒 ≈ 每天 1.4 万次，
# 面对稍有随机性的 Token 依然不够看，而输错一次的正常用户也不会被罚站太久。
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SECONDS = 30
# 距上次失败超过这个时间就把计数清零，避免「一天里零散错 5 次」被判为暴力破解
LOGIN_FAIL_WINDOW_SECONDS = 900
# 上限防内存膨胀：伪造 X-Forwarded-For 或大范围扫描会撑出无限多个 key
_LOGIN_STATE_MAX_KEYS = 2048
# {ip: [失败次数, 最后一次失败时间, 锁定到期时间]}
_login_fails: "dict[str, list[float]]" = {}
_login_fails_lock = threading.Lock()


def _login_client_key(handler: BaseHTTPRequestHandler) -> str:
    """限流的归组键。

    只用 TCP 对端地址，**不读 X-Forwarded-For**：那个头客户端可以任意伪造，
    读了等于把限流开关交给攻击者（每次换一个假 IP 就永不触发冷却）。
    代价是反代后面所有用户共用一个 key；WebUI 是单人管理面板，可以接受。
    """
    try:
        return str(handler.client_address[0])
    except Exception:
        return "unknown"


def _login_locked_for(key: str) -> float:
    """返回该来源还需锁定的秒数；0 表示未锁定。"""
    now = time.time()
    with _login_fails_lock:
        row = _login_fails.get(key)
        if not row:
            return 0.0
        remain = row[2] - now
        if remain > 0:
            return remain
        # 锁已过期：清掉锁与计数，给一个干净的重试窗口
        if row[2]:
            _login_fails.pop(key, None)
        elif now - row[1] > LOGIN_FAIL_WINDOW_SECONDS:
            _login_fails.pop(key, None)
        return 0.0


def _login_note_failure(key: str) -> "tuple[int, float]":
    """记一次失败，返回（当前连续失败次数, 本次触发的锁定秒数）。"""
    now = time.time()
    with _login_fails_lock:
        row = _login_fails.get(key)
        if row and now - row[1] <= LOGIN_FAIL_WINDOW_SECONDS:
            row[0] += 1
            row[1] = now
        else:
            row = [1.0, now, 0.0]
            _login_fails[key] = row
        locked = 0.0
        if row[0] >= LOGIN_MAX_FAILS:
            row[2] = now + LOGIN_LOCK_SECONDS
            locked = float(LOGIN_LOCK_SECONDS)
        if len(_login_fails) > _LOGIN_STATE_MAX_KEYS:
            # 先清掉已过期的；仍超限就丢最旧的那批，保住正在锁定中的记录
            for k, v in [(k, v) for k, v in _login_fails.items()
                         if v[2] <= now and now - v[1] > LOGIN_FAIL_WINDOW_SECONDS]:
                _login_fails.pop(k, None)
            if len(_login_fails) > _LOGIN_STATE_MAX_KEYS:
                for k in sorted(_login_fails, key=lambda x: _login_fails[x][1])[:256]:
                    if _login_fails.get(k, [0, 0, 0])[2] <= now:
                        _login_fails.pop(k, None)
        return int(row[0]), locked


def _login_note_success(key: str) -> None:
    with _login_fails_lock:
        _login_fails.pop(key, None)


def _fmt_lock_remain(seconds: float) -> str:
    total = max(1, int(seconds + 0.5))
    if total < 60:
        return f"{total} 秒"
    return f"{total // 60} 分 {total % 60} 秒" if total % 60 else f"{total // 60} 分钟"


class WebUIHandler(BaseHTTPRequestHandler):
    server_version = "XcBotWebUI/1.0"

    # 允许用 ?token= 传凭据的白名单。query string 会进浏览器历史、Referer、
    # 反代 access log，所以只留给必须直接嵌在 <img src> / <a href> 里的资源，
    # 其余接口一律只认 X-WebUI-Token 头。
    QUERY_TOKEN_PATHS = frozenset({"/api/webui/background", "/api/raw-log"})

    def log_message(self, fmt, *args):
        return

    def _auth_ok(self) -> bool:
        token = str(get_webui_config().get("access_token", "") or "")
        if not token:
            return True
        parsed = urllib.parse.urlparse(self.path)
        # 用 compare_digest 而不是 ==：str.__eq__ 首字符不同就立即返回，
        # 攻击者能逐字符测量响应时间把 Token 猜出来
        if _token_equal(self.headers.get("X-WebUI-Token", ""), token):
            return True
        if parsed.path in self.QUERY_TOKEN_PATHS:
            qs = urllib.parse.parse_qs(parsed.query)
            return _token_equal((qs.get("token") or [""])[0], token)
        return False

    def _read_body_json(self, max_bytes: int = 20 * 1024 * 1024) -> Tuple[Optional[Any], Optional[str]]:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
            # 防止超大 body 撑爆内存（聊天附件/插件上传已另有业务上限）
            if length < 0 or length > max_bytes:
                self._discard_body(length)
                return None, "请求体过大"
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            return json.loads(raw), None
        except Exception as e:
            return None, str(e)

    def _discard_body(self, length: int, chunk: int = 64 * 1024):
        """丢弃超限请求体，避免直接关连接导致客户端收不到 413。"""
        remaining = min(max(length, 0), 256 * 1024 * 1024)
        try:
            while remaining > 0:
                data = self.rfile.read(min(chunk, remaining))
                if not data:
                    break
                remaining -= len(data)
        except Exception:
            pass

    def _guard(self) -> bool:
        # 必须用解析后的 path 判断，不能用原始 self.path：客户端可以发
        # absolute-form 请求目标（GET http://host:port/api/config HTTP/1.1），
        # 原始字符串不以 /api/ 开头就跳过了鉴权，而后面的路由用的是 parsed.path，
        # 照样命中 /api/config —— 鉴权被完全绕过。
        raw = str(self.path or "")
        # 顺手拒掉 absolute-form：这是给正向代理用的形式，直连服务端没有正当用途
        if "://" in raw.split("?", 1)[0]:
            _json_response(self, {"ok": False, "error": "不支持的请求目标形式"}, 400)
            return False
        try:
            path = urllib.parse.urlparse(raw).path or ""
        except Exception:
            _json_response(self, {"ok": False, "error": "请求路径无法解析"}, 400)
            return False
        if not path.startswith("/api/"):
            return True
        client = _login_client_key(self)
        remain = _login_locked_for(client)
        if remain > 0:
            _json_response(self, {
                "ok": False,
                "error": f"登录失败次数过多，请等待 {_fmt_lock_remain(remain)} 后重试",
                "locked": True, "retry_after": int(remain + 0.5),
                "login": "/auth/login",
            }, 429)
            return False
        if not self._auth_ok():
            fails, locked = _login_note_failure(client)
            if locked:
                try:
                    print(f"[警告] WebUI 登录连续失败 {fails} 次（来源 {client}），"
                          f"已锁定 {_fmt_lock_remain(locked)}。")
                except Exception:
                    pass
                _json_response(self, {
                    "ok": False,
                    "error": f"登录失败次数过多，请等待 {_fmt_lock_remain(locked)} 后重试",
                    "locked": True, "retry_after": int(locked),
                    "login": "/auth/login",
                }, 429)
                return False
            left = max(0, LOGIN_MAX_FAILS - fails)
            _json_response(self, {
                "ok": False,
                "error": f"访问 Token 不正确（还可尝试 {left} 次）" if left
                         else "访问 Token 不正确",
                "remaining_attempts": left, "login": "/auth/login",
            }, 401)
            return False
        _login_note_success(client)
        return True

    def do_GET(self):
        if not self._guard():
            return
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path in ("/", "/index.html"):
                _text_response(self, INDEX_HTML)
            elif parsed.path == "/auth/login":
                _text_response(self, _login_html())
            elif parsed.path in ("/assets/icon.jpg", "/favicon.ico"):
                if BOT_ICON_PATH.exists():
                    _binary_response(self, BOT_ICON_PATH.read_bytes(), "image/jpeg")
                else:
                    _json_response(self, {"ok": False, "error": "Icon Not Found"}, 404)
            elif parsed.path.startswith("/static/"):
                fname = parsed.path[len("/static/"):]
                cached = _STATIC_ASSET_CONTENT.get(fname)
                static_root = (BASE_DIR / "static").resolve()
                fpath = (static_root / fname).resolve()
                if cached is not None:
                    ct = "text/javascript" if fname.endswith(".js") else "text/css"
                    _text_response(self, cached, ct + "; charset=utf-8", cache="public, max-age=31536000, immutable")
                elif fpath.is_file() and fpath.is_relative_to(static_root):
                    ct = "text/javascript" if fname.endswith(".js") else "text/css"
                    _text_response(self, fpath.read_text(encoding="utf-8"), ct + "; charset=utf-8", cache="public, max-age=31536000, immutable")
                else:
                    _json_response(self, {"ok": False, "error": "Not Found"}, 404)
            elif parsed.path == "/api/webui/background":
                _configured_background_image_response(self)
            elif parsed.path == "/api/status":
                _json_response(self, {"ok": True, "data": get_status()})
            elif parsed.path == "/api/auth/state":
                # 无需鉴权（token 为空时本来就全放行；设了 token 后此接口已被
                # _guard 拦住，只有已登录才能查）——前端靠它决定是否弹设置窗口
                _json_response(self, {"ok": True, "data": {
                    "has_token": bool(str(get_webui_config().get("access_token", "") or "").strip()),
                    "host": str(get_webui_config().get("host", "")),
                    "loopback_only": _is_loopback_host(get_webui_config().get("host", "")),
                }})
            elif parsed.path == "/api/config":
                _json_response(self, {"ok": True, "data": collect_config_bundle()})
            elif parsed.path == "/api/logs":
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    limit = max(1, min(int((qs.get("limit") or ["100"])[0]), 5000))
                except (TypeError, ValueError):
                    limit = 100
                _json_response(self, {"ok": True, "data": get_recent_logs(limit)})
            elif parsed.path == "/api/features":
                bundle = collect_config_bundle()
                _json_response(self, {"ok": True, "data": {"feature_switches": bundle.get("feature_switches", {}), "feature_meta": bundle.get("feature_meta", FEATURE_META)}})
            elif parsed.path == "/api/agent/mcp":
                _json_response(self, {"ok": True, "data": get_mcp_state()})
            elif parsed.path == "/api/archive/accounts":
                try:
                    _json_response(self, {"ok": True, "data": {"items": _chat_archive().list_accounts()}})
                except Exception:
                    _json_response(self, {"ok": False, "code": "ARCHIVE_UNAVAILABLE", "error": "归档查询暂不可用"}, 503)
            elif parsed.path == "/api/archive/sessions":
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    account = (qs.get("account_id") or [None])[0]
                    chat_type = (qs.get("chat_type") or [None])[0]
                    if chat_type not in (None, "", "group", "private"):
                        raise ValueError("chat_type must be group or private")
                    time_filters = _archive_time_filters(qs)
                    chat_id = (qs.get("chat_id") or [None])[0]
                    keyword = (qs.get("keyword") or [""])[0]
                    object_search = (qs.get("object_search") or [""])[0]
                    legacy_search = (qs.get("search") or [""])[0]
                    data = _archive_query_page(qs, lambda limit, offset: _chat_archive().list_sessions(
                        account_id=account, chat_type=chat_type or None, chat_id=chat_id or None,
                        keyword=keyword, object_search=object_search,
                        search=legacy_search if not (keyword or object_search) else "",
                        **time_filters, limit=limit, offset=offset))
                    _json_response(self, {"ok": True, "data": data})
                except ValueError as e:
                    _json_response(self, {"ok": False, "code": "INVALID_PARAMETER", "error": str(e)}, 400)
                except Exception:
                    _json_response(self, {"ok": False, "code": "ARCHIVE_UNAVAILABLE", "error": "归档查询暂不可用"}, 503)
            elif parsed.path == "/api/archive/messages":
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    account = str((qs.get("account_id") or [""])[0]).strip()
                    chat_type = str((qs.get("chat_type") or [""])[0]).strip()
                    chat_id = str((qs.get("chat_id") or [""])[0]).strip()
                    if not account or not chat_id or chat_type not in ("group", "private"):
                        raise ValueError("account_id, chat_type and chat_id are required")
                    before_raw = (qs.get("before_id") or [""])[0]
                    before_id = _archive_nonnegative_int(before_raw, "before_id") if before_raw else None
                    time_filters = _archive_time_filters(qs)
                    keyword = (qs.get("keyword") or [""])[0]
                    legacy_search = (qs.get("search") or [""])[0]
                    data = _archive_query_page(qs, lambda limit, offset: _chat_archive().list_messages(
                        account, chat_type, chat_id, keyword=keyword,
                        search=legacy_search if not keyword else "",
                        before_id=before_id, **time_filters, limit=limit, offset=offset))
                    _json_response(self, {"ok": True, "data": data})
                except ValueError as e:
                    _json_response(self, {"ok": False, "code": "INVALID_PARAMETER", "error": str(e)}, 400)
                except Exception:
                    _json_response(self, {"ok": False, "code": "ARCHIVE_UNAVAILABLE", "error": "归档查询暂不可用"}, 503)
            elif parsed.path == "/api/ui-state":
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    log_limit = max(1, min(int((qs.get("log_limit") or ["100"])[0]), 5000))
                except (TypeError, ValueError):
                    log_limit = 100
                _json_response(self, {"ok": True, "data": collect_ui_state(log_limit=log_limit)})
            elif parsed.path == "/api/statistics":
                _json_response(self, {"ok": True, "data": collect_statistics()})
            elif parsed.path == "/api/update/check":
                _json_response(self, {"ok": True, "data": fetch_update_info(force=True)})
            elif parsed.path == "/api/debug/test-log":
                qs = urllib.parse.parse_qs(parsed.query)
                level = qs.get("level", ["info"])[0]
                if level == "error":
                    print("[TEST] \x1b[31mERROR 测试日志：这是一条错误日志\x1b[0m")
                elif level == "warn":
                    print("[TEST] \x1b[33mWARN 测试日志：这是一条警告日志\x1b[0m")
                else:
                    print("[TEST] INFO 测试日志：这是一条普通日志")
                _json_response(self, {"ok": True})
            elif parsed.path == "/api/raw-log":
                text = _log_file().read_text(encoding="utf-8", errors="replace") if _log_file().exists() else ""
                _text_response(self, text, "text/plain; charset=utf-8")
            elif parsed.path == "/api/plugins/store":
                _json_response(self, {"ok": True, "data": _store_registry()})
            elif parsed.path == "/api/plugins/schemas":
                # 插件配置子页：返回所有声明了 config_schema 的插件的 schema 与当前值。
                # 注意：不能 import main——它是入口脚本，import 会触发抢目录锁等副作用。
                # 优先主程序注入的运行时 schema，standalone 才独立解析 YAML。
                try:
                    _json_response(self, {"ok": True, "data": _collect_plugin_schemas()})
                except Exception as e:
                    _json_response(self, {"ok": False, "error": str(e), "data": {}})
            elif parsed.path == "/api/knowledge/documents":
                _json_response(self, {"ok": True, "data": _knowledge_base.list_documents()})
            elif parsed.path == "/api/knowledge/status":
                _json_response(self, {"ok": True, "data": {"documents": _knowledge_base.list_documents()}})
            elif parsed.path == "/api/knowledge/capabilities":
                _json_response(self, {"ok": True, "data": {"upload_path": "/api/knowledge/documents/upload", "version": 1}})
            elif parsed.path == "/api/role-life":
                qs = urllib.parse.parse_qs(parsed.query)
                account = str((qs.get("account") or [""])[0] or "").strip()
                role_id = str((qs.get("role") or [""])[0] or "").strip()
                try:
                    _json_response(self, {"ok": True, "data": collect_role_life_state(account, role_id)})
                except ValueError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 400)
            elif parsed.path == "/api/role-life/records":
                qs = urllib.parse.parse_qs(parsed.query)
                kind = str((qs.get("kind") or ["experiences"])[0] or "").strip()
                try:
                    page = max(1, int((qs.get("page") or ["1"])[0] or 1))
                    page_size = max(1, min(50, int((qs.get("page_size") or ["20"])[0] or 20)))
                except (TypeError, ValueError):
                    page, page_size = 1, 20
                if kind not in ("experiences", "activity", "diary", "dream", "plans", "jobs", "sleep"):
                    _json_response(self, {"ok": False, "error": "不支持的记录类型"}, 400)
                    return
                runtime, _running = _effective_role_life_runtime()
                try:
                    from bot.role_life_store import GLOBAL_ACCOUNT, GLOBAL_ROLE
                    data = _role_life_records_for_route(
                        runtime, GLOBAL_ACCOUNT, GLOBAL_ROLE, kind, page, page_size)
                    _json_response(self, {"ok": True, "data": data})
                except RoleLifeUnavailableError as e:
                    _json_response(self, {"ok": False, "error": str(e),
                                          "retryable": True}, 503)
                except ValueError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 400)
                except Exception as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 503)
            elif parsed.path == "/api/chat/models":
                _json_response(self, {"ok": True, "data": _chatroom_models()})
            elif parsed.path == "/api/chat/personas":
                _json_response(self, {"ok": True, "data": _chatroom_personas()})
            elif parsed.path == "/api/chat/sessions":
                _json_response(self, {"ok": True, "data": _chatroom_list_sessions()})
            elif parsed.path == "/api/chat/session":
                qs = urllib.parse.parse_qs(parsed.query)
                sid = (qs.get("id") or [""])[0]
                obj = _chatroom_load(sid)
                if obj is None:
                    _json_response(self, {"ok": False, "error": "会话不存在"}, 404)
                else:
                    _json_response(self, {"ok": True, "data": _chatroom_public(obj)})
            elif parsed.path == "/api/trace/list":
                qs = urllib.parse.parse_qs(parsed.query)
                try:
                    limit = int((qs.get("limit") or ["0"])[0] or 0)
                except (TypeError, ValueError):
                    limit = 0
                _json_response(self, {"ok": True, "data": _trace_store().list_records(limit=limit or None)})
            elif parsed.path == "/api/trace/detail":
                qs = urllib.parse.parse_qs(parsed.query)
                obj = _trace_store().get_record((qs.get("id") or [""])[0])
                if obj is None:
                    _json_response(self, {"ok": False, "error": "记录不存在或已被新记录挤出保存上限"}, 404)
                else:
                    _json_response(self, {"ok": True, "data": obj})
            elif parsed.path == "/api/trace/switch":
                _json_response(self, {"ok": True, "data": {"enabled": bool(_trace_store().enabled)}})
            else:
                _json_response(self, {"ok": False, "error": "Not Found"}, 404)
        except Exception as e:
            _json_response(self, {"ok": False, "error": str(e), "traceback": traceback.format_exc()}, 500)

    def do_POST(self):
        if not self._guard():
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/auth/login":
            # 登录表单带 method="post" 只是为了让浏览器/密码管理器把它识别成
            # 标准登录表单（进而愿意填充和保存凭据）；正常路径由 login.js 拦截
            # submit、走 fetch 校验，不会真的提交到这里。
            # 这里只兜住禁用 JS 的情况：读掉表单体后重新渲染登录页。不设 action
            # 时若用 GET 提交，Token 会以 ?password= 落进地址栏和浏览器历史，
            # 所以表单固定用 POST。
            try:
                self._discard_body(int(self.headers.get("Content-Length", "0") or 0))
            except Exception:
                pass
            _text_response(self, _login_html())
            return
        if parsed.path == "/api/send":
            # 单张 3MB 原图经 base64 编码后正好 4MB，需为 JSON 外壳与其他消息段预留余量
            body_limit = 5 * 1024 * 1024
        elif parsed.path in ("/api/knowledge/documents/upload", "/api/knowledge/upload"):
            # 16MB 原文件经 base64 后约 21.34MB，再加 JSON 字段会超过通用 20MB。
            body_limit = 24 * 1024 * 1024
        else:
            body_limit = 20 * 1024 * 1024
        data, err = self._read_body_json(max_bytes=body_limit)
        if err:
            status = 413 if err == "请求体过大" else 400
            code = "PAYLOAD_TOO_LARGE" if status == 413 else "INVALID_JSON"
            _json_response(self, {"ok": False, "code": code, "error": err if status == 413 else "JSON 解析失败: " + err}, status)
            return
        try:
            if parsed.path == "/api/config":
                save_config_bundle(data or {})
                _json_response(self, {"ok": True, "message": "配置已保存并已尝试热应用。", "data": collect_config_bundle()})
            elif parsed.path == "/api/auth/set-token":
                # 首次设置 Token。设过之后此接口已被 _guard 保护，
                # 想改 Token 得先登录，或直接改 config.json。
                current = str(get_webui_config().get("access_token", "") or "").strip()
                if current:
                    raise ValueError("已设置过访问 Token。如需修改请在「WebUI」页面改，或直接编辑 config.json")
                new_token = str((data or {}).get("token", "") or "").strip()
                # 不再限制最短长度。短 Token 的风险由登录失败冷却兜住
                # （连续错 5 次锁 5 分钟，见 _login_attempt_state），
                # 逐个尝试的暴力破解在这种速率下不成立。
                if not new_token:
                    raise ValueError("Token 不能为空")
                if len(new_token) > 256:
                    raise ValueError("Token 过长（超过 256 字符）")
                with config_transaction(CONFIG_PATH):
                    cfg = read_json(CONFIG_PATH, {})
                    webui_cfg = cfg.setdefault("WebUI", {})
                    if not isinstance(webui_cfg, dict):
                        webui_cfg = {}
                        cfg["WebUI"] = webui_cfg
                    webui_cfg["access_token"] = new_token
                    write_json(CONFIG_PATH, cfg)
                if callable(_config_saved_callback):
                    _config_saved_callback()
                _json_response(self, {"ok": True, "message": "访问 Token 已设置，请用它登录。"})
            elif parsed.path == "/api/features":
                payload = data or {}
                feature_switches = payload.get("feature_switches", payload)
                with config_transaction(CONFIG_PATH):
                    cfg = read_json(CONFIG_PATH, {})
                    raw = cfg.get("FeatureSwitches", {})
                    merged = dict(DEFAULT_FEATURE_SWITCHES)
                    if isinstance(raw, dict):
                        for key in merged.keys():
                            if key in raw:
                                merged[key] = normalize_bool_config(raw.get(key), default=merged[key])
                    if isinstance(feature_switches, dict):
                        for key in merged.keys():
                            if key in feature_switches:
                                merged[key] = normalize_bool_config(feature_switches[key], default=merged[key])
                    cfg["FeatureSwitches"] = {"_comment": raw.get("_comment", "功能热开关") if isinstance(raw, dict) else "功能热开关", **merged}
                    write_json(CONFIG_PATH, cfg)
                if callable(_config_saved_callback):
                    _config_saved_callback()
                _json_response(self, {"ok": True, "message": "功能开关已保存并热应用。", "data": {"feature_switches": merged, "feature_meta": FEATURE_META}})
            elif parsed.path == "/api/webui/background/upload":
                payload = data or {}
                filename = str(payload.get("filename", "") or "")
                img_b64 = str(payload.get("image_b64", "") or "")
                # base64 膨胀约 4/3，先按文本长度粗筛，避免先解码再判断白吃内存
                if len(img_b64) > MAX_BACKGROUND_BYTES * 4 // 3 + 1024:
                    raise ValueError(f"图片过大（上限 {MAX_BACKGROUND_BYTES // 1048576}MB）")
                # 前端可能连 data:image/png;base64, 前缀一起发过来
                if "," in img_b64[:64]:
                    img_b64 = img_b64.split(",", 1)[1]
                try:
                    raw = base64.b64decode(img_b64, validate=False)
                except Exception:
                    raise ValueError("图片数据无效")
                rel = save_uploaded_background(filename, raw)
                with config_transaction(CONFIG_PATH):
                    cfg = read_json(CONFIG_PATH, {})
                    webui_cfg = cfg.setdefault("WebUI", {})
                    if not isinstance(webui_cfg, dict):
                        webui_cfg = {}
                        cfg["WebUI"] = webui_cfg
                    webui_cfg["background_image"] = rel
                    write_json(CONFIG_PATH, cfg)
                if callable(_config_saved_callback):
                    _config_saved_callback()
                _json_response(self, {"ok": True, "message": "背景图片已上传并生效。",
                                      "data": {"path": rel}})
            elif parsed.path == "/api/validate-config":
                # 请求能被解析为 JSON 即视为通过；这里额外校验关键字段类型。
                cfg = (data or {}).get("config_json", data or {})
                if not isinstance(cfg, dict):
                    raise ValueError("config_json 必须是对象")
                if "Connection" in cfg and not isinstance(cfg["Connection"], dict):
                    raise ValueError("Connection 必须是对象")
                if "Others" in cfg and not isinstance(cfg["Others"], dict):
                    raise ValueError("Others 必须是对象")
                _json_response(self, {"ok": True, "message": "校验通过"})
            elif parsed.path == "/api/agent/mcp":
                payload = data or {}
                action = str(payload.get("action", "") or "").strip()
                if action == "save":
                    servers = payload.get("servers")
                    if not isinstance(servers, dict):
                        raise ValueError("servers 必须是对象")
                    save_mcp_servers(servers)
                    _json_response(self, {"ok": True, "message": "MCP 配置已保存。点击「重新连接」生效。",
                                          "data": get_mcp_state()})
                elif action == "reload":
                    _json_response(self, {"ok": True, "message": reload_mcp_servers(),
                                          "data": get_mcp_state()})
                else:
                    raise ValueError("action 只能是 save 或 reload")
            elif parsed.path == "/api/ui-state":
                save_ui_state(data or {})
                _json_response(self, {"ok": True, "message": "设置已保存并已尝试热应用。", "data": collect_ui_state()})
            elif parsed.path == "/api/role-life/action":
                try:
                    _json_response(self, {"ok": True, "data": role_life_action(data or {})})
                except PermissionError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 403)
                except RoleLifeUnavailableError as e:
                    _json_response(self, {"ok": False, "error": str(e),
                                          "retryable": True}, 503)
                except ValueError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 400)
                except RuntimeError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 409)
                except Exception as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 503)
            elif parsed.path == "/api/role-life/config":
                payload = data or {}
                account = str(payload.get("account", "") or "").strip()
                role_id = str(payload.get("role_id", "") or "").strip()
                cfg = payload.get("config")
                expected_rev = str(payload.get("expected_config_revision", "") or "").strip()
                try:
                    save_role_life_config(
                        account, role_id, cfg, expected_config_revision=expected_rev,
                    )
                    _json_response(self, {"ok": True, "message": "角色生活设置已保存",
                                          "data": collect_role_life_state(account, role_id)})
                except PermissionError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 403)
                except ValueError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 400)
                except RuntimeError as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 409)
                except Exception as e:
                    _json_response(self, {"ok": False, "error": str(e)}, 500)
            elif parsed.path == "/api/update/check":
                _json_response(self, {"ok": True, "message": "已检查更新", "data": fetch_update_info(force=True)})
            elif parsed.path == "/api/providers/detect-models":
                payload = data or {}
                base_url = str(payload.get("base_url", "") or "").strip().rstrip("/")
                keys = _normalize_provider_keys(payload.get("keys", []))
                # 前端会把当前表单里的代理一起传过来（可能还没保存），
                # 包括用户刚清空的情况——所以只在 payload 里完全没这个键时
                # 才退回已保存配置，否则会用旧代理去测新配置。
                if "http_proxy" in payload:
                    provider_proxy = str(payload.get("http_proxy") or "").strip()
                else:
                    provider_proxy = _get_provider_proxy(
                        read_json(CONFIG_PATH, {}).get("Others") or {},
                        str(payload.get("provider_id", "") or ""),
                    )
                if not base_url:
                    raise ValueError("base_url 不能为空")
                if not keys:
                    raise ValueError("至少需要一个 key 才能检测模型")
                req = urllib.request.Request(
                    base_url + "/models",
                    headers={"Authorization": f"Bearer {keys[0]}", "User-Agent": "XcBot-WebUI/1.0"},
                    method="GET",
                )
                try:
                    with _make_provider_opener(provider_proxy).open(req, timeout=20) as resp:
                        obj = json.loads(resp.read().decode("utf-8", errors="replace"))
                    models = []
                    windows = {}
                    for item in obj.get("data", []) if isinstance(obj, dict) else []:
                        if not isinstance(item, dict):
                            continue
                        model_id = str(item.get("id", "") or "").strip()
                        if not model_id:
                            continue
                        models.append(model_id)
                        window = _extract_model_context_window(item)
                        if window > 0:
                            windows[model_id] = window
                    msg = f"检测到 {len(models)} 个模型"
                    if windows:
                        msg += f"，其中 {len(windows)} 个带上下文窗口信息"
                    _json_response(self, {"ok": True, "message": msg, "data": {"models": models, "context_windows": windows, "error": ""}})
                except Exception as e:
                    _json_response(self, {"ok": True, "message": "检测失败", "data": {"models": [], "context_windows": {}, "error": str(e)}})
            elif parsed.path in ("/api/knowledge/documents/upload", "/api/knowledge/upload"):
                payload = data or {}
                filename = str(payload.get("filename", "") or "")
                content_b64 = str(payload.get("content_b64", "") or "")
                if len(content_b64) > 22 * 1024 * 1024:
                    raise ValueError("知识库文件过大（上限 16MB）")
                try:
                    raw = base64.b64decode(content_b64.split(",", 1)[-1], validate=False)
                except Exception as e:
                    raise ValueError("知识库文件数据无效") from e
                cfg = read_json(CONFIG_PATH, {})
                kb_cfg = cfg.get("KnowledgeBase", {}) if isinstance(cfg.get("KnowledgeBase", {}), dict) else {}
                providers = (cfg.get("Others", {}) or {}).get("llm_providers", [])
                result = _knowledge_base.add_document(filename, raw, kb_cfg, providers if isinstance(providers, list) else [])
                _json_response(self, {"ok": True, "data": result, "message": "知识库文档已上传并完成索引"})
            elif parsed.path == "/api/knowledge/documents/delete":
                payload = data or {}
                if not _knowledge_base.delete_document(str(payload.get("document_id", "") or "")):
                    raise ValueError("知识库文档不存在")
                _json_response(self, {"ok": True, "message": "知识库文档已删除"})
            elif parsed.path == "/api/update/install":
                install_latest_update()
                _json_response(self, {"ok": True, "message": "已开始安装更新", "data": {"install": dict(_update_install_status), "update": fetch_update_info()}})
            elif parsed.path == "/api/plugins/install":
                payload = data or {}
                name = str(payload.get("name", "") or "").strip()
                path = str(payload.get("path", "") or "").strip()
                msg = _store_install(name, path)
                _json_response(self, {"ok": True, "message": msg})
            elif parsed.path == "/api/plugins/upload":
                payload = data or {}
                name = str(payload.get("name", "") or "").strip().removesuffix(".zip")
                zip_b64 = str(payload.get("zip_b64", "") or "")
                dest = _safe_plugin_dest(name)
                # 约 12MB 原始 zip 上限（base64 膨胀后约 16MB 文本）
                if len(zip_b64) > 16 * 1024 * 1024:
                    raise ValueError("插件包过大（上限约 12MB）")
                try:
                    raw = base64.b64decode(zip_b64, validate=False)
                except Exception:
                    raise ValueError("插件 zip 数据无效")
                if len(raw) > 12 * 1024 * 1024:
                    raise ValueError("插件包过大（上限约 12MB）")
                _extract_plugin_zip_safely(raw, dest)
                try:
                    import __main__ as main_mod  # type: ignore
                    reload_fn = getattr(main_mod, "load_plugins", None)
                    if callable(reload_fn):
                        main_mod.plugins = reload_fn()
                except Exception:
                    pass
                _json_response(self, {"ok": True, "message": f"插件 {name} 已安装，如未自动重载请发送 /重载插件"})
            elif parsed.path == "/api/plugins/uninstall":
                payload = data or {}
                name = str(payload.get("name", "") or "").strip()
                dest = _safe_plugin_dest(name)
                if not dest.exists():
                    raise RuntimeError(f"插件 {name} 未安装")
                shutil.rmtree(dest)
                try:
                    import __main__ as main_mod  # type: ignore
                    reload_fn = getattr(main_mod, "load_plugins", None)
                    if callable(reload_fn):
                        main_mod.plugins = reload_fn()
                except Exception:
                    pass
                _json_response(self, {"ok": True, "message": f"插件 {name} 已卸载，如未自动重载请发送 /重载插件"})
            elif parsed.path == "/api/plugins/reload":
                payload = data or {}
                name = str(payload.get("name", "") or "").strip()
                try:
                    import __main__ as main_mod  # type: ignore
                    reload_fn = getattr(main_mod, "load_plugins", None)
                    if callable(reload_fn):
                        main_mod.plugins = reload_fn()
                        _json_response(self, {"ok": True, "message": f"插件已重载"})
                    else:
                        _json_response(self, {"ok": True, "message": "请手动发送 /重载插件"})
                except Exception as e:
                    _json_response(self, {"ok": True, "message": f"重载失败: {e}，请手动发送 /重载插件"})
            elif parsed.path == "/api/chat/new":
                payload = data or {}
                obj = _chatroom_new_session(str(payload.get("model", "") or ""), str(payload.get("title", "") or ""), str(payload.get("persona", "") or ""))
                _json_response(self, {"ok": True, "data": _chatroom_public(obj)})
            elif parsed.path == "/api/chat/send-stream":
                payload = data or {}
                sid = str(payload.get("id", "") or "")
                model = str(payload.get("model", "") or "")
                text = str(payload.get("text", "") or "")
                attachments = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
                stream_reply = bool(payload.get("stream", True))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                sse_state = {"gone": False}
                def _sse(event: str, obj: Dict[str, Any]):
                    # 浏览器写失败只在这里消化，不能中断生成或后续落盘。
                    # 外层收到的模型异常（即使同为断管/连接重置）仍要保存报错。
                    if sse_state["gone"]:
                        return
                    try:
                        self.wfile.write((f"event: {event}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n").encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        sse_state["gone"] = True
                turn_started = _chatroom_now_monotonic()
                reply_parts = []
                streamed_parts = []
                progress_messages = []
                reasoning_parts = []
                live_steps = []
                live_tools_by_id = {}
                live_thinking = {"step": None}
                agent_state = None
                assistant_saved = False
                obj = None

                def _close_live_thinking():
                    cur = live_thinking["step"]
                    if cur is not None:
                        t0 = cur.pop("_t0", None)
                        if t0 is not None:
                            cur["duration_ms"] = max(0, int((_chatroom_now_monotonic() - t0) * 1000))
                        live_thinking["step"] = None

                with _chatroom_session_lock(sid):
                    try:
                        _chatroom_mark_generating(sid, True)
                        obj, full_text = _chatroom_prepare_user_message(sid, model, text, attachments)
                        hint = _chatroom_handle_command(full_text)
                        if hint is not None:
                            reply_parts.append(hint)
                            _sse("delta", {"text": hint})
                        elif callable(_chatroom_agent_callback):
                            def _emit_progress(progress: str):
                                progress = str(progress or "").strip()
                                if progress:
                                    _close_live_thinking()
                                    progress_messages.append(progress)
                                    live_steps.append({"type": "text", "text": _chatroom_clip_step_text(progress)})
                                    _sse("progress", {"text": progress})

                            def _emit_delta(chunk):
                                # 流式片段要留一份：用户中途点终止时，Agent 内部的
                                # content_so_far 还是空的（它只在一次完整响应结束后
                                # 才赋值），只能返回兜底文案。页面上已经显示的内容
                                # 全靠这里累计下来，才能原样存进会话。
                                text = str(chunk or "")
                                if text:
                                    streamed_parts.append(text)
                                _sse("delta", {"text": text})

                            def _emit_reasoning(chunk):
                                # 思维链走独立事件，前端渲染成可折叠区，不混进正文
                                text = str(chunk or "")
                                if text:
                                    reasoning_parts.append(text)
                                    cur = live_thinking["step"]
                                    if cur is None:
                                        cur = {"type": "thinking", "text": "", "_t0": _chatroom_now_monotonic(), "duration_ms": 0}
                                        live_steps.append(cur)
                                        live_thinking["step"] = cur
                                    cur["text"] += text
                                    cur["duration_ms"] = max(0, int((_chatroom_now_monotonic() - cur["_t0"]) * 1000))
                                    _sse("reasoning", {"text": text})

                            def _emit_agent_event(event):
                                if not isinstance(event, dict):
                                    return
                                ev_type = str(event.get("type") or "")
                                if ev_type == "attempt_reset":
                                    _close_live_thinking()
                                    if not any(s.get("type") == "tool" for s in live_steps):
                                        live_steps.clear()
                                    _sse("agent_event", {"type": "attempt_reset", "model": str(event.get("model") or "")})
                                    return
                                if ev_type == "round_start":
                                    _close_live_thinking()
                                    _sse("agent_event", {"type": "round_start", "round": int(event.get("round") or 1)})
                                    return
                                if ev_type == "tool_start":
                                    _close_live_thinking()
                                    cid = str(event.get("call_id") or "")
                                    step = {
                                        "type": "tool",
                                        "call_id": cid,
                                        "round": int(event.get("round") or 1),
                                        "name": str(event.get("name") or ""),
                                        "arguments": _chatroom_clip_step_text(event.get("arguments") or ""),
                                        "status": "running",
                                        "duration_ms": 0,
                                        "result": "",
                                        "result_chars": 0,
                                    }
                                    live_steps.append(step)
                                    if cid:
                                        live_tools_by_id[cid] = step
                                    _sse("agent_event", {"type": "tool_start", **{k: v for k, v in step.items() if k != "type"}})
                                    return
                                if ev_type == "tool_end":
                                    cid = str(event.get("call_id") or "")
                                    clipped_res = _chatroom_clip_step_text(event.get("result") or "")
                                    dur = max(0, int(event.get("duration_ms") or 0))
                                    st = str(event.get("status") or ("ok" if event.get("ok") else "error"))
                                    ok_flag = bool(event.get("ok", st == "ok"))
                                    chars = int(event.get("result_chars") or len(clipped_res))
                                    existing = live_tools_by_id.get(cid)
                                    if existing is not None:
                                        existing["status"] = st
                                        existing["ok"] = ok_flag
                                        existing["duration_ms"] = dur
                                        existing["result"] = clipped_res
                                        existing["result_chars"] = chars
                                    else:
                                        step = {
                                            "type": "tool",
                                            "call_id": cid,
                                            "round": int(event.get("round") or 1),
                                            "name": str(event.get("name") or ""),
                                            "arguments": _chatroom_clip_step_text(event.get("arguments") or ""),
                                            "status": st,
                                            "ok": ok_flag,
                                            "duration_ms": dur,
                                            "result": clipped_res,
                                            "result_chars": chars,
                                        }
                                        live_steps.append(step)
                                        if cid:
                                            live_tools_by_id[cid] = step
                                    _sse("agent_event", {
                                        "type": "tool_end",
                                        "call_id": cid,
                                        "round": int(event.get("round") or 1),
                                        "name": str(event.get("name") or ""),
                                        "arguments": _chatroom_clip_step_text(event.get("arguments") or ""),
                                        "status": st,
                                        "ok": ok_flag,
                                        "duration_ms": dur,
                                        "result": clipped_res,
                                        "result_chars": chars,
                                    })

                            result = _chatroom_agent_callback({
                                "id": sid,
                                "model": obj.get("model", ""),
                                "text": full_text,
                                "attachments": (obj.get("messages") or [{}])[-1].get("attachments") or [],
                                "persona": obj.get("persona") or "",
                                "agent_history": obj.get("_agent_history") or [],
                                "total_tokens": obj.get("_agent_total_tokens") or 0,
                                "total_calls": obj.get("_agent_total_calls") or 0,
                                "admin": bool(str(get_webui_config().get("access_token", "") or "").strip()),
                                "stream": stream_reply,
                                "progress_callback": _emit_progress,
                                "stream_callback": _emit_delta,
                                "reasoning_callback": _emit_reasoning,
                                "event_callback": _emit_agent_event,
                            })
                            if not isinstance(result, dict):
                                raise RuntimeError("聊天室 Agent 回调返回格式无效")
                            reply_parts.append(
                                _chatroom_merge_aborted_reply(str(result.get("reply") or ""), streamed_parts)
                            )
                            agent_state = result
                        else:
                            llm_messages = _chatroom_build_llm_messages(obj, obj.get("model", ""))
                            if stream_reply:
                                for part, part_reasoning in _chatroom_stream_complete(obj.get("model", ""), llm_messages):
                                    if part:
                                        reply_parts.append(part)
                                        _sse("delta", {"text": part})
                                    if part_reasoning:
                                        reasoning_parts.append(part_reasoning)
                                        _sse("reasoning", {"text": part_reasoning})
                            else:
                                reply, reply_reasoning = _chatroom_complete(obj.get("model", ""), llm_messages)
                                reply_parts.append(reply)
                                _sse("delta", {"text": reply})
                                if reply_reasoning:
                                    reasoning_parts.append(reply_reasoning)
                                    _sse("reasoning", {"text": reply_reasoning})
                        _close_live_thinking()
                        turn_duration = max(0, int((_chatroom_now_monotonic() - turn_started) * 1000))
                        final_steps = (agent_state.get("steps") if isinstance(agent_state, dict) else None)
                        if not final_steps and live_steps:
                            final_steps = live_steps
                        final_duration = (agent_state.get("duration_ms") if isinstance(agent_state, dict) else None) or turn_duration
                        fresh = _chatroom_append_assistant(
                            obj, "".join(reply_parts), agent_state=agent_state,
                            progress_messages=_chatroom_progress_messages(agent_state),
                            reasoning="".join(reasoning_parts),
                            steps=final_steps,
                            duration_ms=final_duration,
                        )
                        assistant_saved = True
                        _sse("done", {"session": _chatroom_public(fresh)})
                    except Exception as e:
                        # 模型网络异常也走统一报错；浏览器断开不影响 user、半篇回复和错误落盘。
                        # 回调抛错时最终 reply 尚未返回，安全可见片段仍在 streamed_parts 中。
                        _close_live_thinking()
                        turn_duration = max(0, int((_chatroom_now_monotonic() - turn_started) * 1000))
                        err_steps = (agent_state.get("steps") if isinstance(agent_state, dict) else None) or (live_steps if live_steps else None)
                        partial = "".join(reply_parts or streamed_parts).strip()
                        if obj is not None and partial and not assistant_saved:
                            try:
                                _chatroom_append_assistant(
                                    obj, partial, agent_state=agent_state,
                                    progress_messages=_chatroom_progress_messages(agent_state) or progress_messages,
                                    reasoning="".join(reasoning_parts),
                                    steps=err_steps,
                                    duration_ms=turn_duration,
                                )
                                assistant_saved = True
                            except Exception as save_error:
                                _append_log(f"[聊天室] 保存未完成回复失败：{save_error}", "webui")
                        err_session = None
                        try:
                            if obj is not None:
                                err_session = _chatroom_public(_chatroom_append_error(
                                    obj, str(e),
                                    steps=(None if assistant_saved else err_steps),
                                    duration_ms=turn_duration,
                                ))
                        except Exception as save_error:
                            # 落盘失败也不能删除已经保存的提问。
                            _append_log(f"[聊天室] 保存报错失败：{save_error}", "webui")
                        _append_log(f"[聊天室] 模型调用失败：{e}", "webui")
                        _sse("error", {"error": str(e), "detail": traceback.format_exc(limit=3), "session": err_session})
                    finally:
                        # 仍在本轮会话锁内清理，避免抹掉随后同会话请求的生成状态。
                        _chatroom_mark_generating(sid, False)

            elif parsed.path == "/api/chat/send":
                payload = data or {}
                result = _chatroom_send(str(payload.get("id", "") or ""), str(payload.get("model", "") or ""), str(payload.get("text", "") or ""), payload.get("attachments") if isinstance(payload.get("attachments"), list) else [])
                _json_response(self, {"ok": True, "data": result})

            elif parsed.path == "/api/chat/stop":
                payload = data or {}
                sid = str(payload.get("id", "") or "")
                stopped = bool(_chatroom_stop_callback(sid)) if callable(_chatroom_stop_callback) else False
                _json_response(self, {"ok": True, "data": {"stopped": stopped}})

            elif parsed.path == "/api/chat/model":
                payload = data or {}
                sid = str(payload.get("id", "") or "")
                model = str(payload.get("model", "") or "").strip()
                available_models = {str(item.get("model", "") or "") for item in _chatroom_models()}
                if _chatroom_is_generating(sid):
                    _json_response(self, {"ok": False, "error": "该会话正在生成，完成或停止后再切换模型"}, 409)
                elif model not in available_models:
                    _json_response(self, {"ok": False, "error": "所选模型不可用，请刷新模型列表"}, 400)
                else:
                    with _chatroom_session_lock(sid):
                        obj = _chatroom_load(sid)
                        if obj is None:
                            _json_response(self, {"ok": False, "error": "会话不存在"}, 404)
                        else:
                            obj["model"] = model
                            obj["_rotation_signature"] = _chatroom_rotation_signature()
                            _chatroom_save(obj)
                            _json_response(self, {"ok": True, "data": _chatroom_public(obj)})

            elif parsed.path == "/api/chat/persona":
                payload = data or {}
                sid = str(payload.get("id", "") or "")
                persona = str(payload.get("persona", "") or "").strip()
                available_personas = {str(item.get("id", "") or "") for item in _chatroom_personas()}
                if _chatroom_is_generating(sid):
                    _json_response(self, {"ok": False, "error": "该会话正在生成，完成或停止后再切换人格"}, 409)
                elif persona and persona not in available_personas:
                    _json_response(self, {"ok": False, "error": "所选人格不可用，请刷新人格列表"}, 400)
                else:
                    with _chatroom_session_lock(sid):
                        obj = _chatroom_load(sid)
                        if obj is None:
                            _json_response(self, {"ok": False, "error": "会话不存在"}, 404)
                        else:
                            # 只改 persona、不动 messages：切人格后带着原有对话历史继续，
                            # 下一条消息就用新人格的系统提示，上一句还是旧人格的回复。
                            obj["persona"] = persona
                            _chatroom_save(obj)
                            _json_response(self, {"ok": True, "data": _chatroom_public(obj)})

            elif parsed.path == "/api/chat/rename":
                payload = data or {}
                sid = str(payload.get("id", "") or "")
                if _chatroom_is_generating(sid):
                    _json_response(self, {"ok": False, "error": "该会话正在生成，完成或停止后再重命名"}, 409)
                else:
                    with _chatroom_session_lock(sid):
                        obj = _chatroom_load(sid)
                        if obj is None:
                            _json_response(self, {"ok": False, "error": "会话不存在"}, 404)
                        else:
                            obj["title"] = (str(payload.get("title", "") or "").strip()[:60]) or obj.get("title", "新会话")
                            _chatroom_save(obj)
                            _json_response(self, {"ok": True, "data": _chatroom_public(obj)})
            elif parsed.path == "/api/chat/delete":
                payload = data or {}
                sid = str(payload.get("id", "") or "")
                if _chatroom_is_generating(sid):
                    # 删掉正在生成的会话，后台 Agent 收尾时会把它整个写回来
                    _json_response(self, {"ok": False, "error": "该会话正在生成，请先停止后再删除"}, 409)
                else:
                    ok = _chatroom_delete(sid)
                    _json_response(self, {"ok": True, "data": {"deleted": ok}})
            elif parsed.path == "/api/trace/switch":
                payload = data if isinstance(data, dict) else {}
                enabled = normalize_bool_config(payload.get("enabled"), default=False)
                _trace_store().set_enabled(enabled)
                _json_response(self, {
                    "ok": True,
                    "message": "追踪记录已" + ("开启" if enabled else "关闭"),
                    "data": {"enabled": enabled},
                })
            elif parsed.path == "/api/trace/clear":
                _trace_store().clear()
                _json_response(self, {"ok": True, "message": "追踪记录已清空", "data": {"count": 0}})
            elif parsed.path == "/api/send":
                if not is_feature_enabled_now("http_send_api", True):
                    _json_response(self, {
                        "ok": False,
                        "code": "FEATURE_DISABLED",
                        "error": "HTTP 消息发送接口已禁用，请在 WebUI 功能配置中开启",
                    }, 403)
                elif not str(get_webui_config().get("access_token", "") or "").strip():
                    _json_response(self, {
                        "ok": False,
                        "code": "TOKEN_NOT_CONFIGURED",
                        "error": "发送接口要求先配置 WebUI.access_token",
                    }, 503)
                elif not isinstance(data, dict):
                    _json_response(self, {
                        "ok": False,
                        "code": "INVALID_PAYLOAD",
                        "error": "请求体必须是 JSON 对象",
                    }, 400)
                elif not callable(_qq_send_callback):
                    _json_response(self, {
                        "ok": False,
                        "code": "SEND_NOT_READY",
                        "error": "QQ 发送功能尚未初始化",
                    }, 503)
                else:
                    result = _qq_send_callback(data)
                    if not isinstance(result, dict):
                        result = {"ok": False, "code": "INTERNAL_ERROR", "error": "发送回调返回格式无效", "status": 500}
                    status = int(result.pop("status", 200 if result.get("ok") else 500))
                    _json_response(self, result, status)
            elif parsed.path == "/api/debug/restart":
                # 立即回响应再重启：_restart_current_process_after_update 会在
                # 1.8 秒后 os._exit，先把响应写出去，前端才能提示"正在重启"。
                # 但它自己会先 stop_webui() 释放端口，所以必须延后一点再动手，
                # 否则响应还没送到浏览器，服务就被关了。
                _json_response(self, {"ok": True, "message": "正在重启，约 3~10 秒后自动刷新页面"})
                try:
                    self.wfile.flush()
                except Exception:
                    pass

                def _delayed_restart():
                    time.sleep(0.4)
                    restart_bot_process("WebUI 调试页手动重启")

                threading.Thread(
                    target=_delayed_restart,
                    name="XcBot-ManualRestart", daemon=True,
                ).start()
            elif parsed.path == "/api/debug/self-message":
                if not callable(_debug_self_message_callback):
                    _json_response(self, {
                        "ok": False,
                        "code": "SEND_NOT_READY",
                        "error": "调试自检功能尚未初始化，请确认 Bot 主进程已启动",
                    }, 503)
                else:
                    result = _debug_self_message_callback(data if isinstance(data, dict) else {})
                    if not isinstance(result, dict):
                        result = {"ok": False, "code": "INTERNAL_ERROR", "error": "调试回调返回格式无效", "status": 500}
                    status = int(result.pop("status", 200 if result.get("ok") else 500))
                    _json_response(self, result, status)
            else:
                _json_response(self, {"ok": False, "error": "Not Found"}, 404)
        except Exception as e:
            _json_response(self, {"ok": False, "error": str(e), "traceback": traceback.format_exc()}, 500)


# 端口被占用时向后顺延的次数。同一台机器上跑多份 XcBot 时，第二份会从
# 7891 试到 7892、7893……；上限设小一点，避免配置写错时一路试到天荒地老。
WEBUI_PORT_FALLBACK_LIMIT = 10
# 实际监听的端口（与配置里的 port 可能不同）。调试页与 /api/ui-state 展示它，
# 否则用户看到配置是 7891、实际在 7892，会以为 WebUI 没起来。
_actual_port: Optional[int] = None


class _WebUIServer(ThreadingHTTPServer):
    """allow_reuse_address 必须按平台区分，不能一刀切关掉。

    Windows：SO_REUSEADDR 是「强制复用」语义，允许另一个进程绑定到**已被监听**
    的同一个端口，两个服务同时监听成功、请求随机落到其中一个。关掉它之后
    多开抢 7891 会正常抛错，_bind_webui_server 才能据此顺延，而不是静默双开。

    Linux/macOS：SO_REUSEADDR 只影响 TIME_WAIT，不会有「强制复用」问题。
    关掉它反而有害——重启/热更新时旧 WebUI 的 SSE 长连接残留 TIME_WAIT
    （默认 60s），新进程 bind 原端口会被 EADDRINUSE 挡下，误触发端口顺延，
    WebUI 从 7891 漂到 7892。开着它即可快速重绑原端口。
    """

    allow_reuse_address = (os.name != "nt")
    daemon_threads = True


def _bind_webui_server(host: str, port: int, token: str) -> Optional[ThreadingHTTPServer]:
    """在 port 上绑定 WebUI 服务，被占用时按 +1 依次顺延。

    注意只处理「端口被占用」（errno 类 EADDRINUSE）——地址不可用、权限不足
    这类错误顺延也没用，直接报错让用户去改配置。
    """
    global _actual_port
    if not 1 <= port <= 65535:
        print(f"[WebUI] 端口 {port} 无效，必须在 1～65535 之间")
        return None
    last_error = None
    for offset in range(WEBUI_PORT_FALLBACK_LIMIT):
        candidate_port = port + offset
        if candidate_port > 65535:
            print("[WebUI] 已达到最大端口 65535，无法继续顺延，服务未启动")
            return None
        try:
            server = _WebUIServer((host, candidate_port), WebUIHandler)
        except OSError as e:
            last_error = e
            # Windows 上是 WinError 10048，类 Unix 是 errno 98；直接按消息判断更省事
            message = str(e).lower()
            in_use = (
                getattr(e, "errno", None) in (98, 48, 10048)
                or "address already in use" in message
                or "only one usage of each socket address" in message
            )
            if not in_use:
                print(f"[WebUI] 无法监听 {host}:{candidate_port}：{e}")
                return None
            if candidate_port == 65535:
                print("[WebUI] 端口 65535 已被占用，无法继续顺延，服务未启动")
                return None
            print(f"[WebUI] 端口 {candidate_port} 已被占用，尝试 {candidate_port + 1}")
            continue
        if offset > 0:
            print(f"[WebUI] 已改用 {candidate_port}（配置端口 {port} 被占用）")
        _actual_port = candidate_port
        return server
    print(f"[WebUI] 连续 {WEBUI_PORT_FALLBACK_LIMIT} 个端口都被占用，服务未启动：{last_error}")
    return None


def get_actual_webui_port() -> int:
    """当前实际监听的端口。服务未启动时退回配置值，供界面展示。"""
    if _actual_port:
        return int(_actual_port)
    cfg = get_webui_config()
    return int(cfg.get("port", 7891))


def start_webui(host: Optional[str] = None, port: Optional[int] = None, on_config_saved=None) -> Optional[ThreadingHTTPServer]:
    """启动 WebUI 后台线程。重复调用不会启动多个实例。"""
    global _server, _server_thread, _config_saved_callback
    cfg = get_webui_config()
    if not cfg.get("enabled", True):
        print("WebUI 已禁用，如需启用请修改 config.json -> WebUI.enabled")
        return None
    if _server is not None:
        return _server

    _config_saved_callback = on_config_saved
    cleanup_legacy_config_files()
    install_log_capture()
    host = host or cfg["host"]
    port = int(port or cfg["port"])
    token = cfg.get("access_token", "")

    _server = _bind_webui_server(host, port, token)
    if _server is None:
        return None
    # 实际监听端口可能和配置不同（原端口被占用时自动顺延）
    actual_port = int(_server.server_address[1])
    _server_thread = threading.Thread(target=_server.serve_forever, name="XcBot-WebUI", daemon=True)
    _server_thread.start()
    url = f"http://{host}:{actual_port}/" + (f"?token={urllib.parse.quote(token)}" if token else "")
    print(f"[WebUI] 已启动: {url}")
    if not str(token).strip():
        print("[警告] 未设置 WebUI 访问 Token，打开页面后会引导你设置一个。")
        if not _is_loopback_host(host):
            print(f"   注意：当前监听 {host}（不只本机可达），设置前任何人都能读取 LLM API Key。")
    print("[WebUI] 保存配置后将尝试热应用开关与大部分运行参数。")
    return _server


def stop_webui():
    global _server, _server_thread, _actual_port
    server = _server
    thread = _server_thread
    _server = None
    _server_thread = None
    _actual_port = None

    if server:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass

    if thread and thread.is_alive() and thread is not threading.current_thread():
        try:
            thread.join(timeout=2)
        except Exception:
            pass


atexit.register(stop_webui)


LOGIN_HTML = r'''<!doctype html>
<html lang="zh-CN" data-theme="light" data-webui-version="classic">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>XcBot WebUI 登录</title><link rel="icon" href="/assets/icon.jpg">
  <style>

    :root{--bg0:#06151b;--bg1:#0b2b26;--bg2:#12384a;--bg3:#071017;--text:#f2fbff;--muted:rgba(224,242,254,.68);--muted2:rgba(224,242,254,.46);--line:rgba(255,255,255,.14);--line2:rgba(255,255,255,.08);--glass:rgba(255,255,255,.105);--glass2:rgba(255,255,255,.072);--glass3:rgba(255,255,255,.045);--accent:#38d5ff;--accent2:#7cf7c8;--accent3:#a78bfa;--accent-rgb:56,213,255;--accent2-rgb:124,247,200;--bad:#fb7185;--shadow:0 24px 90px rgba(0,0,0,.42)}
    html[data-theme="light"]{--bg0:#f4f8fb;--bg1:#eef7f3;--bg2:#edf6ff;--bg3:#f8fbff;--text:#142334;--muted:rgba(44,62,80,.68);--muted2:rgba(44,62,80,.48);--line:rgba(148,163,184,.24);--line2:rgba(148,163,184,.16);--glass:rgba(255,255,255,.78);--glass2:rgba(255,255,255,.64);--glass3:rgba(255,255,255,.48);--accent:#3b82f6;--accent2:#34d399;--accent3:#8b5cf6;--accent-rgb:59,130,246;--accent2-rgb:52,211,153;--bad:#e11d48;--shadow:0 24px 72px rgba(148,163,184,.18)}
    /* 主题预设。与 app.css 里的同名规则保持一致，登录页才不会和主界面两种配色。
       主界面把当前外观缓存在 localStorage，login.js 启动时还原，所以这里不需要
       任何后端接口——登录前不暴露任何数据。 */
    html:not([data-theme="light"]){color-scheme:dark}
    html[data-theme="light"]{color-scheme:light}
    html:not([data-theme="light"]):not([data-webui-version="modern"])[data-webui-preset="aurora"]{--bg0:#061a1f;--bg1:#0e2d28;--accent-rgb:96,205,210;--accent2-rgb:76,192,160;--accent:#60cdd2;--accent2:#4cc0a0}
    html:not([data-theme="light"]):not([data-webui-version="modern"])[data-webui-preset="xcbot"]{--bg0:#06151b;--bg1:#0d2a26;--accent-rgb:96,205,255;--accent2-rgb:76,192,160;--accent:#60cdff;--accent2:#4cc0a0}
    html:not([data-theme="light"]):not([data-webui-version="modern"])[data-webui-preset="midnight"]{--bg0:#080d22;--bg1:#101830;--accent-rgb:96,160,220;--accent2-rgb:130,128,210;--accent:#60a0dc;--accent2:#8280d2}
    html:not([data-theme="light"]):not([data-webui-version="modern"])[data-webui-preset="sakura"]{--bg0:#180810;--bg1:#2a1020;--accent-rgb:210,120,140;--accent2-rgb:200,148,180;--accent:#d2788c;--accent2:#c894b4}
    html:not([data-theme="light"]):not([data-webui-version="modern"])[data-webui-preset="forest"]{--bg0:#061408;--bg1:#0e2414;--accent-rgb:110,185,140;--accent2-rgb:72,178,165;--accent:#6eb98c;--accent2:#48b2a5}
    html:not([data-theme="light"]):not([data-webui-version="modern"])[data-webui-preset="sunset"]{--bg0:#180800;--bg1:#2a1206;--accent-rgb:210,140,80;--accent2-rgb:200,175,70;--accent:#d28c50;--accent2:#c8af46}
    html:not([data-theme="light"]):not([data-webui-version="modern"])[data-webui-preset="ocean"]{--bg0:#021420;--bg1:#062438;--accent-rgb:60,185,205;--accent2-rgb:80,160,210;--accent:#3cb9cd;--accent2:#50a0d2}
    html[data-theme="light"]:not([data-webui-version="modern"])[data-webui-preset="aurora"]{--bg0:#ffffff;--bg1:#f3f3f3;--accent:#0078d4;--accent2:#0b6a0b;--accent-rgb:0,120,212;--accent2-rgb:11,106,11;--text:#142334}
    html[data-theme="light"]:not([data-webui-version="modern"])[data-webui-preset="xcbot"]{--bg0:#ffffff;--bg1:#f3f3f3;--accent:#0078d4;--accent2:#0b6a0b;--accent-rgb:0,120,212;--accent2-rgb:11,106,11;--text:#142334}
    html[data-theme="light"]:not([data-webui-version="modern"])[data-webui-preset="midnight"]{--bg0:#f8fafc;--bg1:#f0f4ff;--accent:#3864b4;--accent2:#645abe;--accent-rgb:56,100,180;--accent2-rgb:100,90,190;--text:#0d1b2a}
    html[data-theme="light"]:not([data-webui-version="modern"])[data-webui-preset="sakura"]{--bg0:#fffbff;--bg1:#fff1f2;--accent:#be5064;--accent2:#aa6496;--accent-rgb:190,80,100;--accent2-rgb:170,100,150;--text:#2a0a15}
    html[data-theme="light"]:not([data-webui-version="modern"])[data-webui-preset="forest"]{--bg0:#fafefb;--bg1:#f0fdf4;--accent:#14783c;--accent2:#289682;--accent-rgb:20,120,60;--accent2-rgb:40,150,130;--text:#0a1f10}
    html[data-theme="light"]:not([data-webui-version="modern"])[data-webui-preset="sunset"]{--bg0:#fffdfa;--bg1:#fff7ed;--accent:#be6428;--accent2:#b48228;--accent-rgb:190,100,40;--accent2-rgb:180,130,40;--text:#2a1000}
    html[data-theme="light"]:not([data-webui-version="modern"])[data-webui-preset="ocean"]{--bg0:#f5feff;--bg1:#ecfeff;--accent:#008296;--accent2:#1e6eaa;--accent-rgb:0,130,150;--accent2-rgb:30,110,170;--text:#042830}
*{box-sizing:border-box}html{min-height:100%;background:var(--bg0)}    /* 背景与主界面同一套：六层 accent 径向光晕 + bg0→bg1 线性底。
       原先登录页写死一组青蓝光晕、四层、还用了 bg2/bg3，换主题色时纹理和主界面
       完全对不上——所以要一比一照抄 app.css 的那两条规则，只跟 accent 变量走。 */
    body{margin:0;min-height:100vh;color:var(--text);font-family:Inter,Segoe UI,Microsoft YaHei,Arial,sans-serif;display:grid;place-items:center;overflow:hidden;
      background:radial-gradient(at 50% 50%,rgba(var(--accent-rgb),.28) 0px,transparent 55%),
                 radial-gradient(at 80% 20%,rgba(var(--accent2-rgb),.24) 0px,transparent 50%),
                 radial-gradient(at 20% 80%,rgba(var(--accent-rgb),.20) 0px,transparent 60%),
                 radial-gradient(at 40% 60%,rgba(var(--accent2-rgb),.20) 0px,transparent 55%),
                 radial-gradient(at 70% 70%,rgba(var(--accent-rgb),.16) 0px,transparent 50%),
                 radial-gradient(at 30% 30%,rgba(var(--accent2-rgb),.16) 0px,transparent 60%),
                 linear-gradient(180deg,var(--bg0),var(--bg1))}
    html[data-theme="light"] body{
      background:radial-gradient(at 50% 50%,rgba(var(--accent-rgb),.35) 0px,transparent 55%),
                 radial-gradient(at 80% 20%,rgba(var(--accent2-rgb),.30) 0px,transparent 50%),
                 radial-gradient(at 20% 80%,rgba(var(--accent-rgb),.25) 0px,transparent 60%),
                 radial-gradient(at 40% 60%,rgba(var(--accent2-rgb),.25) 0px,transparent 55%),
                 radial-gradient(at 70% 70%,rgba(var(--accent-rgb),.20) 0px,transparent 50%),
                 radial-gradient(at 30% 30%,rgba(var(--accent2-rgb),.20) 0px,transparent 60%),
                 linear-gradient(180deg,var(--bg0),var(--bg1))}
    /* 主界面用 body:after{display:none} 关掉了这道内描边，登录页也得关，
       否则浅色模式下四周多一圈白边、看着就是两个页面。 */
    body:after{display:none}
    /* 自定义背景图层。图不由后端下发——登录前不该有可匿名访问的资源出口。
       主界面在 applyWebuiAppearance 里把图片转成 data URL 存进 localStorage，
       login.js 启动时读出来塞进 --user-bg-image。没有缓存时这一层是 none，
       退回上面的渐变色，视觉上仍与主界面同一套配色。 */
    body:before{content:"";position:fixed;inset:0;z-index:0;pointer-events:none;
      background-image:var(--user-bg-image,none);background-size:cover;background-position:center;
      filter:blur(var(--user-bg-blur,0px));opacity:.82;transform:scale(1.06)}
    html.has-bg body{background:var(--bg0)}
    /* 有背景图时卡片压暗一点，白色文字在浅色壁纸上才读得清 */
    html.has-bg .login{background:linear-gradient(145deg,rgba(10,20,30,.52),rgba(10,20,30,.38));border-color:rgba(255,255,255,.22)}
    html.has-bg[data-theme="light"] .login{background:linear-gradient(145deg,rgba(255,255,255,.74),rgba(255,255,255,.6))}.login{position:relative;z-index:1;width:min(360px,calc(100vw - 40px));padding:24px 26px 28px;border:1px solid var(--line);border-radius:26px;background:linear-gradient(145deg,var(--glass),var(--glass2));box-shadow:var(--shadow);backdrop-filter:blur(24px) saturate(145%);overflow:hidden;--cardY:12vh;transform:translateY(var(--cardY))}.login:before{content:"";position:absolute;inset:-1px;border-radius:inherit;pointer-events:none;background:radial-gradient(circle at 20% 0%,rgba(124,247,200,.18),transparent 36%),radial-gradient(circle at 88% 8%,rgba(56,213,255,.16),transparent 36%)}.login>*{position:relative}.head{display:flex;justify-content:space-between;align-items:center;gap:12px}.logo{width:54px;height:54px;border-radius:17px;overflow:hidden;background:linear-gradient(135deg,var(--accent),var(--accent3));display:grid;place-items:center;box-shadow:0 14px 34px rgba(56,213,255,.25)}.logo img{width:100%;height:100%;object-fit:cover}.theme svg{width:17px;height:17px;display:block}.theme{width:38px;height:38px;border-radius:14px;border:1px solid var(--line);background:linear-gradient(180deg,var(--glass),var(--glass2));color:var(--text);cursor:pointer;display:grid;place-items:center;padding:0;box-shadow:inset 0 1px 0 rgba(255,255,255,.10)}h1{font-size:23px;margin:16px 0 6px;font-weight:900;letter-spacing:.2px}.sub{font-size:13px;color:var(--muted);margin-bottom:22px}.field{height:54px;border:1px solid var(--line);border-radius:16px;margin:0 0 14px;display:grid;grid-template-columns:34px 1fr 30px;align-items:center;padding:0 11px;color:var(--muted);background:rgba(5,12,25,.24);box-shadow:inset 0 1px 0 rgba(255,255,255,.08)}html[data-theme="light"] .field{background:rgba(255,255,255,.55)}.field:focus-within{border-color:rgba(56,213,255,.55);box-shadow:0 0 0 4px rgba(56,213,255,.12),inset 0 1px 0 rgba(255,255,255,.10)}.field svg{width:18px;height:18px;opacity:.72}.field input{width:100%;height:38px;align-self:center;border:0;outline:0;background:transparent;color:var(--text);font:inherit;padding:0;line-height:38px;display:block;transform:translateY(2px)}.field input::placeholder{color:var(--muted)}.eye{width:30px;height:30px;border:0;background:transparent;color:var(--muted);cursor:pointer;display:grid;place-items:center;line-height:1;padding:0;border-radius:9px;transition:.16s ease}.eye:hover{color:var(--text);background:rgba(255,255,255,.10)}.eye svg{width:17px;height:17px;display:block}
    /* 关掉 Edge / Chrome 自带的密码显示按钮，否则和我们的眼睛并排出现两个 */
    .field input::-ms-reveal,.field input::-ms-clear{display:none!important;width:0;height:0}/* 登录按钮跟主界面的「保存设置」对齐：accent→accent2 渐变、文字用 --text、
    字重 800。浅色主题下渐变掺白，与 app.css 的 color-mix 处理保持一致。
    文字必须固定深色 #031018：深色主题下 --text 是近白色，白字压浅青渐变
    会糊成一片（主界面的「保存设置」曾经犯过同样的错）。 */
    .btn{width:100%;height:42px;border:0;border-radius:15px;background:linear-gradient(135deg,var(--accent),var(--accent2));color:#031018;font-weight:800;cursor:pointer;margin-top:12px;box-shadow:0 12px 26px rgba(var(--accent-rgb),.20),inset 0 1px 0 rgba(255,255,255,.24);transition:.2s ease}
    html[data-theme="light"] .btn{background:linear-gradient(135deg,color-mix(in srgb,var(--accent) 72%,white),color-mix(in srgb,var(--accent2) 72%,white))}
    .btn:hover{transform:translateY(-1px);box-shadow:0 16px 32px rgba(var(--accent-rgb),.26),inset 0 1px 0 rgba(255,255,255,.28)}.btn:disabled{opacity:.65;cursor:not-allowed}.msg{min-height:18px;margin-top:-4px;color:var(--bad);font-size:12px}/* 出错抖动。原来是 ±4px 抖两轮、linear，晃得很凶；收敛成单轮 ±2px、
    ease-out 衰减，够醒目又不刺眼。注意卡片本身带 translateY(--cardY) 定位，
    关键帧里必须把它一起写上，否则动画期间卡片会瞬间跳到垂直居中再弹回。 */
    .shake{animation:shake .3s cubic-bezier(.36,.07,.19,.97) 1}
    @keyframes shake{
      0%,100%{transform:translateY(var(--cardY)) translateX(0)}
      20%{transform:translateY(var(--cardY)) translateX(-2px)}
      45%{transform:translateY(var(--cardY)) translateX(2px)}
      70%{transform:translateY(var(--cardY)) translateX(-1px)}
      88%{transform:translateY(var(--cardY)) translateX(1px)}
    }
    @media (prefers-reduced-motion: reduce){.shake{animation:none}}
    /* 新版现代工作台登录页样式 */
    html[data-webui-version="modern"]{--bg0:#1d2028;--bg1:#262a34;--text:#f1f3f8;--muted:#a8b0c2;--line:rgba(255,255,255,.10);--accent:#2563eb;--bad:#fb7185}
    html[data-webui-version="modern"][data-theme="light"]{--bg0:#f6f6f7;--bg1:#ffffff;--text:#18181b;--muted:#52525b;--line:#e4e4e7;--accent:#2563eb;--bad:#be123c}
    html[data-webui-version="modern"][data-webui-preset="aurora"],html[data-webui-version="modern"][data-webui-preset="xcbot"]{--accent:#2563eb}
    html[data-webui-version="modern"][data-webui-preset="midnight"]{--accent:#4f46e5}
    html[data-webui-version="modern"][data-webui-preset="sakura"]{--accent:#db2777}
    html[data-webui-version="modern"][data-webui-preset="forest"]{--accent:#047857}
    html[data-webui-version="modern"][data-webui-preset="sunset"]{--accent:#b45309}
    html[data-webui-version="modern"][data-webui-preset="ocean"]{--accent:#0e7490}
    html[data-webui-version="modern"]:not(.has-bg) body{background:var(--bg0) !important}
    html[data-webui-version="modern"] .login{width:min(392px,calc(100vw - 32px));padding:30px;border-radius:14px;background:var(--bg1);border:1px solid var(--line);box-shadow:0 16px 40px -8px rgba(0,0,0,.28);backdrop-filter:blur(18px);--cardY:0px}
    html[data-webui-version="modern"].has-bg .login{background:rgba(38,42,52,.82)}
    html[data-webui-version="modern"][data-theme="light"].has-bg .login{background:rgba(255,255,255,.86)}
    html[data-webui-version="modern"][data-theme="light"] .login{box-shadow:0 4px 20px -2px rgba(0,0,0,.06),0 1px 3px rgba(0,0,0,.04)}
    html[data-webui-version="modern"] .login:before{display:none}
    html[data-webui-version="modern"] .logo{width:42px;height:42px;border-radius:10px;box-shadow:none;border:1px solid var(--line)}
    html[data-webui-version="modern"] .theme{width:34px;height:34px;border-radius:8px;background:transparent;box-shadow:none}
    html[data-webui-version="modern"] h1{font-size:20px;font-weight:600;letter-spacing:-.015em;margin:18px 0 4px}
    html[data-webui-version="modern"] .sub{font-size:13.5px;margin-bottom:22px}
    html[data-webui-version="modern"] .field{height:42px;border-radius:8px;background:#1f232c;border-color:rgba(255,255,255,.15);box-shadow:none}
    html[data-webui-version="modern"][data-theme="light"] .field{background:#ffffff;border-color:#d4d4d8;box-shadow:none}
    html[data-webui-version="modern"] .field:focus-within{border-color:var(--accent);box-shadow:0 0 0 2px color-mix(in srgb,var(--accent) 22%,transparent)}
    html[data-webui-version="modern"] .field input{height:38px;line-height:38px;font-size:14px;transform:none}
    html[data-webui-version="modern"] .btn{height:40px;border-radius:8px;background:var(--accent) !important;color:#ffffff !important;font-weight:500;font-size:14px;box-shadow:0 1px 2px rgba(0,0,0,.14)}
    html[data-webui-version="modern"] .btn:hover{transform:none;filter:brightness(1.06)}
  
  </style>
</head>
<body><main class="login" id="box"><div class="head"><div class="logo"><img src="/assets/icon.jpg" alt="XcBot"></div><button class="theme" id="themeBtn" type="button" onclick="toggleTheme()" title="切换主题"></button></div><h1>XcBot WebUI</h1><div class="sub">请输入访问 Token</div><form method="post" onsubmit="login(event)"><label class="field"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M17 9V7A5 5 0 0 0 7 7v2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8a2 2 0 0 0-2-2Zm-8 0V7a3 3 0 0 1 6 0v2Z"/></svg><input id="tok" type="password" name="password" placeholder="访问 Token" autocomplete="current-password" autofocus><button class="eye" type="button" onclick="togglePwd()" id="eyeBtn" title="显示 / 隐藏"></button></label><div class="msg" id="msg"></div><button class="btn" id="btn" type="submit">登录</button></form></main><script src="/static/login.js"></script></body></html>'''


INDEX_HTML = r'''<!doctype html>
<html lang="zh-CN" data-theme="light" data-webui-version="classic">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>XcBot WebUI</title><link rel="icon" href="/assets/icon.jpg">
  <script>
  /* 首帧就用上一次缓存的主题与壁纸，避免刷新后先白一下再慢慢出图。
     app.js 加载完成后会按服务端真实配置覆盖这些值，这里只是占位。 */
  (function(){try{
    var d=document.documentElement;
    var t=localStorage.getItem('webuiTheme');
    if(t==='light'||t==='dark')d.setAttribute('data-theme',t);
    var o=JSON.parse(localStorage.getItem('xcbotAppearanceCache')||'null');
    if(!o)return;
    if(o.uiVersion==='classic'||o.uiVersion==='modern')d.setAttribute('data-webui-version',o.uiVersion);
    if(o.preset)d.setAttribute('data-webui-preset',o.preset);
    if(typeof o.blur==='number')d.style.setProperty('--user-bg-blur',o.blur+'px');
    if(o.bgUrl){d.style.setProperty('--user-bg-image','url("'+String(o.bgUrl).replace(/"/g,'%22')+'")');d.classList.add('has-bg')}
    if(typeof o.cardBlur==='number')d.style.setProperty('--card-bg-blur',o.cardBlur+'px');
    if(typeof o.refraction==='number')d.style.setProperty('--liquid-glass-refraction',String(o.refraction));
  }catch(e){}})();
  </script>
  <link rel="stylesheet" href="/static/app.css">
</head>
<body><svg style="position:absolute;width:0;height:0;pointer-events:none" aria-hidden="true"><defs><filter id="xcbot-liquid-glass" x="0%" y="0%" width="100%" height="100%" filterUnits="objectBoundingBox" color-interpolation-filters="sRGB"><feImage id="xcbot-liquid-map" x="0" y="0" width="100%" height="100%" preserveAspectRatio="none" result="xcbot-map"/><feDisplacementMap id="xcbot-liquid-displacement-r" in="SourceGraphic" in2="xcbot-map" scale="0" xChannelSelector="R" yChannelSelector="G" result="xcbot-red-displaced"/><feDisplacementMap id="xcbot-liquid-displacement-g" in="SourceGraphic" in2="xcbot-map" scale="0" xChannelSelector="R" yChannelSelector="G" result="xcbot-green-displaced"/><feDisplacementMap id="xcbot-liquid-displacement-b" in="SourceGraphic" in2="xcbot-map" scale="0" xChannelSelector="R" yChannelSelector="G" result="xcbot-blue-displaced"/><feColorMatrix in="xcbot-red-displaced" type="matrix" values="1 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 1 0" result="xcbot-red-channel"/><feColorMatrix in="xcbot-green-displaced" type="matrix" values="0 0 0 0 0  0 1 0 0 0  0 0 0 0 0  0 0 0 1 0" result="xcbot-green-channel"/><feColorMatrix in="xcbot-blue-displaced" type="matrix" values="0 0 0 0 0  0 0 0 0 0  0 0 1 0 0  0 0 0 1 0" result="xcbot-blue-channel"/><feBlend in="xcbot-green-channel" in2="xcbot-blue-channel" mode="screen" result="xcbot-gb"/><feBlend in="xcbot-red-channel" in2="xcbot-gb" mode="screen" result="xcbot-rgb"/><feComposite in="xcbot-rgb" in2="SourceAlpha" operator="in"/></filter></defs></svg><div class="app"><aside class="sidebar"><div class="brand"><div class="logo"><img src="/assets/icon.jpg" alt="XcBot"></div><div><h1 id="brandName">XcBot</h1><p>实时 Web 管理台</p></div></div><div class="nav-title">功能列表</div><nav id="nav" class="nav"></nav><div class="sidebar-foot"><div class="nav-title">OneBot / Hyper 连接状态</div><div id="connectionStatus" class="pill">加载中...</div><div id="connectionDetail" class="desc" style="margin:10px 12px 0 12px"></div></div></aside><div class="nav-scrim" id="navScrim" onclick="closeMobileNav()"></div><main class="main"><div class="topbar"><button class="nav-toggle" id="navToggle" onclick="toggleMobileNav()" aria-label="展开导航" aria-expanded="false"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16"/><path d="M4 12h16"/><path d="M4 17h16"/></svg></button><div class="title"><h2 id="pageTitle">加载中...</h2><p id="pageDesc">正在连接 WebUI</p></div><span id="saveState" class="pill">未加载</span><div class="topbar-actions"><div class="toolbar"><button class="btn" onclick="gotoPage('chatroom')"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:15px;height:15px;vertical-align:-2px;margin-right:5px"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>聊天室</button><button class="btn" onclick="gotoPage('debug')"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="width:15px;height:15px;vertical-align:-2px;margin-right:5px"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>调试</button><button class="btn" id="themeBtn" onclick="toggleTheme()">深色</button><button class="btn primary" onclick="saveAll()">保存设置</button></div></div></div><section id="content" class="grid"></section></main></div><div id="toast" class="toast"></div><div id="submitModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:9999;align-items:center;justify-content:center" onclick="if(event.target===this)closeSubmitModal()"><div style="max-width:420px;width:90%;padding:28px 32px;border-radius:var(--radius,26px);background:var(--bg2);border:1px solid var(--line);box-shadow:0 24px 90px rgba(0,0,0,.4)"><h3 style="margin:0 0 16px;color:var(--text)">提交插件</h3><div style="display:grid;gap:10px"><div style="display:grid;grid-template-columns:1fr 1fr;gap:10px"><div><div class="label">插件名</div><input class="input" id="submitName" placeholder="your_plugin" onkeydown="if(event.key==='Enter'){event.preventDefault();storeSubmit()}else if(event.key==='Escape'){event.preventDefault();closeSubmitModal()}"></div><div><div class="label">作者</div><input class="input" id="submitAuthor" placeholder="你的名字" onkeydown="if(event.key==='Enter'){event.preventDefault();storeSubmit()}else if(event.key==='Escape'){event.preventDefault();closeSubmitModal()}"></div></div><div><div class="label">功能描述</div><textarea class="input" id="submitDesc" rows="3" placeholder="简单描述插件功能" style="resize:vertical" onkeydown="if((event.ctrlKey||event.metaKey)&&event.key==='Enter'){event.preventDefault();storeSubmit()}else if(event.key==='Escape'){event.preventDefault();closeSubmitModal()}"></textarea></div><p class="desc">提交后将打开 GitHub Issue 页面，把 zip 拖入评论框上传后点提交</p><div style="display:flex;gap:10px;justify-content:flex-end"><button class="btn" onclick="closeSubmitModal()">取消</button><button class="btn primary" onclick="storeSubmit()">打开 GitHub Issue</button></div></div></div></div><div id="leaveModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:9999;align-items:center;justify-content:center" onclick="if(event.target===this)leaveCancel()"><div style="max-width:360px;width:90%;padding:28px 32px;border-radius:var(--radius,26px);background:var(--bg2);border:1px solid var(--line);box-shadow:0 24px 90px rgba(0,0,0,.4)"><h3 style="margin:0 0 8px;color:var(--text)">确认操作</h3><p style="margin:0 0 24px;color:var(--muted)">当前页面有未保存修改，离开后将丢失这些更改。是否离开？</p><div style="display:flex;gap:10px;justify-content:flex-end"><button class="btn" onclick="leaveCancel()">取消</button><button class="btn primary" id="leaveConfirmBtn" onclick="leaveConfirm()">确定</button></div></div></div><div id="tokenModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.62);z-index:10000;align-items:center;justify-content:center"><div style="max-width:460px;width:90%;padding:28px 32px;border-radius:var(--radius,26px);background:var(--bg2);border:1px solid var(--line);box-shadow:0 24px 90px rgba(0,0,0,.45)"><h3 style="margin:0 0 10px;color:var(--text)">设置访问 Token</h3><p style="margin:0 0 6px;color:var(--muted);font-size:13px">当前未设置访问 Token，任何能打开这个地址的人都可以查看你的 LLM API Key、以机器人身份发消息。</p><p id="tokenModalHost" style="margin:0 0 18px;color:var(--bad,#e11d48);font-size:13px;display:none"></p><div style="display:grid;gap:10px"><div><div class="label">访问 Token</div><input class="input" id="newToken" type="password" placeholder="建议用随机字符串" autocomplete="new-password" onkeydown="if(event.key==='Enter'){event.preventDefault();const n2=el('newToken2');if(n2&&!n2.value.trim())n2.focus();else submitNewToken()}"></div><div><div class="label">再输入一次</div><input class="input" id="newToken2" type="password" placeholder="确认 Token" autocomplete="new-password" onkeydown="if(event.key==='Enter'){event.preventDefault();submitNewToken()}"></div><div id="tokenModalMsg" class="desc" style="min-height:18px;color:var(--bad,#e11d48)"></div><div style="display:flex;gap:10px;justify-content:flex-end"><button class="btn primary" id="tokenModalBtn" onclick="submitNewToken()">保存并使用</button></div></div></div></div><div id="modelInputModal" style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:10001;align-items:center;justify-content:center" onclick="if(event.target===this)closeModelInput()"><div style="max-width:440px;width:90%;padding:28px 32px;border-radius:var(--radius,26px);background:var(--bg2);border:1px solid var(--line);box-shadow:0 24px 90px rgba(0,0,0,.45)"><h3 id="modelInputTitle" style="margin:0 0 18px;color:var(--text)">添加模型</h3><div class="field"><div class="label"><span id="modelInputLabel">模型名称</span></div><input id="modelInputValue" placeholder="例如 model-name" onkeydown="if(event.key==='Enter'){event.preventDefault();submitModelInput()}else if(event.key==='Escape'){event.preventDefault();closeModelInput()}"><div class="desc">保存后模型将显示为“提供商/模型名”。</div></div><div style="display:flex;gap:10px;justify-content:flex-end;margin-top:18px"><button class="btn" onclick="closeModelInput()">取消</button><button class="btn primary" onclick="submitModelInput()">添加</button></div></div></div><input id="pluginUploadInput" type="file" accept=".zip" style="display:none" onchange="storeUploadFile(this)"><button id="pluginUploadBtn" onclick="el('pluginUploadInput').click()" title="上传本地插件" style="display:none;position:fixed;right:24px;bottom:24px;width:48px;height:48px;border-radius:50%;background:var(--accent,#6366f1);border:none;cursor:pointer;font-size:22px;color:#fff;box-shadow:0 2px 8px #0004;z-index:999">&#8679;</button>
<script src="/static/app.js"></script></body></html>'''

def _static_asset_version(filename: str) -> str:
    """用文件内容 hash 做缓存破坏，用户升级/改前端后无需强刷。

    仍可叠加程序版本号，便于日志辨认；真正触发浏览器重新下载的是内容变化。
    启动时各算一次，约几十 KB，开销可忽略；静态资源继续长期 immutable 缓存。
    """
    path = BASE_DIR / "static" / filename
    digest = "0"
    try:
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
    except Exception:
        pass
    prog = ""
    try:
        prog = str(((read_json(CONFIG_PATH).get("Others") or {}).get("version_name")) or "").strip().replace(" ", "")
    except Exception:
        prog = ""
    return f"{prog}-{digest}" if prog else digest


# 启动时冻结静态资源内容，使带内容 hash 的 URL 始终对应同一份文件。
# 自动更新覆盖磁盘文件但旧进程尚未重启时，不会出现“新 app.js 调旧后端路由”。
for _asset_name in ("app.css", "app.js", "login.js"):
    try:
        _STATIC_ASSET_CONTENT[_asset_name] = (BASE_DIR / "static" / _asset_name).read_text(encoding="utf-8")
    except Exception:
        pass

# 注入到静态资源 URL：内容变了 URL 就变，浏览器自动拉新文件，普通刷新即可
INDEX_HTML = INDEX_HTML.replace('/static/app.css"', f'/static/app.css?v={_static_asset_version("app.css")}"') \
                       .replace('/static/app.js"', f'/static/app.js?v={_static_asset_version("app.js")}"')
LOGIN_HTML = LOGIN_HTML.replace('/static/login.js"', f'/static/login.js?v={_static_asset_version("login.js")}"')


if __name__ == "__main__":
    if "--standalone" not in sys.argv:
        print("[警告] webui.py 不再默认独立运行。请通过 main.py 启动，这样主程序与 WebUI 会同时开启、同时关闭。")
        print("如确实只想单独调试 WebUI，请手动使用：python webui.py --standalone")
        sys.exit(0)

    start_webui()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        stop_webui()
