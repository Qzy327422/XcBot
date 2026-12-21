"""Shared multi-prefix command normalization and matching helpers.

Used by main.py, webui.py, and config_migrate.py so QQ group/private chat,
WebUI chatroom, plugin bridge, and config persistence follow one exact contract.
"""
from __future__ import annotations

from typing import Any, Iterable


def normalize_command_prefixes(value: Any) -> list[str]:
    """Normalize command prefixes into an ordered, deduplicated list of non-empty strings.

    An explicit empty value (`[]`, `""`, or whitespace-only) returns `[]` and does
    NOT silently fall back to `["/"]`. Callers that need a default for missing
    config fields should use `resolve_command_prefixes()`.
    """
    if isinstance(value, str):
        # Support multi-line strings (e.g. textarea) while preserving single-line tokens.
        raw_items: Iterable[Any] = value.splitlines() if ("\n" in value or "\r" in value) else [value]
    elif isinstance(value, (list, tuple)):
        raw_items = value
    else:
        return []

    prefixes: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in prefixes:
            prefixes.append(cleaned)
    return prefixes


def resolve_command_prefixes(others: Any, *, default: str = "/") -> list[str]:
    """Resolve effective command prefixes from a config `Others` dict.

    Distinguishes:
    - `command_prefixes` explicitly present (including `[]` -> no prefixes enabled)
    - legacy `reminder` explicitly present (including `""` -> no prefixes enabled)
    - both keys absent -> `[default]`
    """
    if isinstance(others, dict):
        if "command_prefixes" in others and others["command_prefixes"] is not None:
            return normalize_command_prefixes(others["command_prefixes"])
        if "reminder" in others and others["reminder"] is not None:
            return normalize_command_prefixes(others["reminder"])
    return [default] if default else []


def primary_command_prefix(prefixes: Iterable[str]) -> str:
    """Return the first configured prefix for display / legacy string contract, or `""`."""
    for item in prefixes or ():
        if isinstance(item, str) and item:
            return item
    return ""


def match_command_prefix(message: str, prefixes: Iterable[str]) -> tuple[str, str] | None:
    """Match the longest configured prefix at message start and strip it once.

    Returns `(matched_prefix, remainder)` or `None`. Empty `prefixes` never matches.
    """
    text = str(message or "").strip()
    valid = [p for p in (prefixes or ()) if isinstance(p, str) and p]
    if not valid:
        return None
    for prefix in sorted(valid, key=len, reverse=True):
        if text.startswith(prefix):
            return prefix, text[len(prefix):].strip()
    return None


def strip_command_prefix(message: str, prefixes: Iterable[str]) -> str | None:
    """Strip the longest matching command prefix once, or return `None` if unmatched."""
    matched = match_command_prefix(message, prefixes)
    return matched[1] if matched else None


def is_summary_command_order(order: str | None) -> bool:
    """Match `/总结`, `/总结 10`, `/总结以上10条消息`, etc. after prefix stripping."""
    text = str(order or "").strip()
    return bool(text) and text.startswith("总结")
