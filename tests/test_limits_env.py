"""Every limit is editable in .env as LIMIT_<NAME> (the user's request), read through one Limits singleton."""

from __future__ import annotations

from app.core import limits as L


def test_limits_is_a_singleton_backing_the_shared_dict():
    assert L.Limits() is L.get_limits() is L.Limits()
    assert L.LIMITS is L.get_limits().values
    assert L.LIMITS["scheduled_tasks_total"] == L.DEFAULTS["scheduled_tasks_total"] == 50


def test_env_overrides_are_loaded_and_bad_values_ignored(monkeypatch):
    monkeypatch.setenv("LIMIT_SCHEDULED_TASKS_TOTAL", "12")
    monkeypatch.setenv("LIMIT_CHATS_TOTAL", "lots")
    monkeypatch.setenv("LIMIT_NOTES_TOTAL", "-3")
    try:
        L.get_limits().reload()
        assert L.LIMITS["scheduled_tasks_total"] == 12 and L.limit("scheduled_tasks_total") == 12
        assert L.LIMITS["chats_total"] == L.DEFAULTS["chats_total"]
        assert L.LIMITS["notes_total"] == L.DEFAULTS["notes_total"]
        assert L.get_limits().overridden == {"scheduled_tasks_total": 12}
    finally:
        monkeypatch.delenv("LIMIT_SCHEDULED_TASKS_TOTAL")
        monkeypatch.delenv("LIMIT_CHATS_TOTAL")
        monkeypatch.delenv("LIMIT_NOTES_TOTAL")
        L.get_limits().reload()
    assert L.LIMITS["scheduled_tasks_total"] == 50


def test_env_example_lists_every_limit():
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    for name in L.DEFAULTS:
        assert f"LIMIT_{name.upper()}=" in text, name
