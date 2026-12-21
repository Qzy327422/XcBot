"""Pytest global test isolation fixtures.

Prevents tests that execute main.py / LoggedActions handlers from writing fake
messages into the user's real `data/chat_archive.sqlite3`.
"""
from __future__ import annotations

import pytest

from bot.chat_archive import ChatArchive, set_default_chat_archive


@pytest.fixture(autouse=True)
def _isolate_default_chat_archive(tmp_path):
    isolated = ChatArchive(tmp_path / "test_chat_archive.sqlite3")
    previous = set_default_chat_archive(isolated)
    try:
        yield isolated
    finally:
        isolated.close(timeout=2.0)
        set_default_chat_archive(previous)
