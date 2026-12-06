"""Tests for the Ultron chat memory: the table store and the storage fallback."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.services import chat_memory, chat_storage, supabase_client


@pytest.fixture(autouse=True)
def _reset_table_probe():
    """Every test decides for itself which store is in use."""
    chat_memory._table_available = None
    yield
    chat_memory._table_available = None


@pytest.fixture
def storage_store(monkeypatch):
    """A fake Storage bucket that keeps the objects in a dictionary."""
    objects: dict[str, bytes] = {}

    class FakeBucket:
        def download(self, path: str) -> bytes:
            if path not in objects:
                raise RuntimeError("Object not found")
            return objects[path]

        def upload(
            self,
            path: str,
            body: bytes,
            options: dict[str, Any] | None = None,
        ) -> None:
            objects[path] = body

        def list(self, path: str | None = None) -> list[dict[str, Any]]:
            return [
                {"name": name, "updated_at": datetime.now(timezone.utc).isoformat()}
                for name in objects
                if name.startswith(path or "")
            ]

        def remove(self, paths: list[str]) -> None:
            for path in paths:
                objects.pop(path, None)

    monkeypatch.setattr(chat_storage, "_bucket", lambda: FakeBucket())
    return objects


# --------------------------------------------------------------------------- #
# The storage fallback
# --------------------------------------------------------------------------- #


def test_the_table_is_preferred_when_it_exists(monkeypatch):
    monkeypatch.setattr(chat_memory, "_table_is_ready", lambda: True)
    monkeypatch.setattr(
        supabase_client,
        "select_recent",
        lambda *a, **k: [
            {"role": "assistant", "content": "newest"},
            {"role": "user", "content": "oldest"},
        ],
    )
    turns = chat_memory.load_turns("session")
    # The table returns newest first, the engine wants oldest first.
    assert [turn["content"] for turn in turns] == ["oldest", "newest"]


def test_a_missing_table_falls_back_to_storage(monkeypatch, storage_store):
    def missing_table(*_args, **_kwargs):
        raise RuntimeError("Could not find the table 'public.admin_chat_messages'")

    monkeypatch.setattr(supabase_client, "select_recent", missing_table)
    assert chat_memory._table_is_ready() is False

    chat_memory.append_turn("session", "user", "hello")
    assert chat_memory.load_turns("session") == [{"role": "user", "content": "hello"}]


def test_a_turn_round_trips_through_the_storage_fallback(storage_store):
    chat_memory._table_available = False
    chat_memory.append_turn("session", "user", "how many posts do we have?")
    chat_memory.append_turn("session", "assistant", "Three.")

    turns = chat_memory.load_turns("session")
    assert [turn["content"] for turn in turns] == [
        "how many posts do we have?",
        "Three.",
    ]


def test_the_pending_action_survives_a_restart(storage_store):
    chat_memory._table_available = False
    chat_memory.append_turn(
        "session",
        "assistant",
        "I found 3 posts.",
        metadata={
            "pending_action": {
                "op": "delete",
                "entity": "post",
                "scope": "all",
                "ids": ["p1", "p2", "p3"],
                "labels": ["A", "B", "C"],
                "count": 3,
            }
        },
    )

    pending = chat_memory.load_pending_action("session")
    assert pending["ids"] == ["p1", "p2", "p3"]
    assert pending["scope"] == "all"


def test_a_denied_proposal_clears_the_pending_action(storage_store):
    chat_memory._table_available = False
    chat_memory.append_turn(
        "session",
        "assistant",
        "I found 3 posts.",
        metadata={"pending_action": {"op": "delete", "ids": ["p1", "p2", "p3"]}},
    )
    chat_memory.append_turn(
        "session", "assistant", "Cancelled.", metadata={"pending_action": {}}
    )

    assert chat_memory.load_pending_action("session") == {}


def test_sessions_do_not_see_each_other(storage_store):
    chat_memory._table_available = False
    chat_memory.append_turn("session-a", "user", "in session a")
    chat_memory.append_turn("session-b", "user", "in session b")

    assert chat_memory.load_turns("session-a") == [
        {"role": "user", "content": "in session a"}
    ]
    assert chat_memory.load_turns("session-b") == [
        {"role": "user", "content": "in session b"}
    ]


def test_turns_older_than_the_window_are_ignored(storage_store):
    chat_memory._table_available = False
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()

    objects = storage_store
    objects[chat_storage._path("session")] = json.dumps(
        {
            "turns": [
                {"role": "user", "content": "yesterday", "metadata": {}, "created_at": old},
                {"role": "user", "content": "today", "metadata": {}, "created_at": fresh},
            ]
        }
    ).encode("utf-8")

    turns = chat_memory.load_turns("session")
    assert [turn["content"] for turn in turns] == ["today"]


def test_the_window_keeps_only_the_last_turns(storage_store):
    chat_memory._table_available = False
    for index in range(40):
        chat_memory.append_turn("session", "user", f"message {index}")

    turns = chat_memory.load_turns("session")
    assert len(turns) == chat_memory.MAX_TURNS
    assert turns[-1]["content"] == "message 39"


def test_a_session_id_cannot_escape_the_bucket(storage_store):
    chat_memory._table_available = False
    chat_memory.append_turn("../../evil/../session", "user", "hello")

    paths = list(storage_store)
    assert len(paths) == 1
    assert paths[0].startswith("sessions/")
    assert ".." not in paths[0].replace(".json", "")


def test_a_corrupt_session_file_is_ignored(storage_store):
    chat_memory._table_available = False
    storage_store[chat_storage._path("session")] = b"not json at all"

    assert chat_memory.load_turns("session") == []
    assert chat_memory.load_pending_action("session") == {}
