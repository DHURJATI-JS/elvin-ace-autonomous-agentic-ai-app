"""Messy prompts are understood through a spelling-corrected copy (symspellpy) - the user's own words are never
changed, and names, code, paths, links and app words are left alone. The first case is the user's screenshot: "run sfc
scannow on my pc everydat" scheduled once on a device called "my pc everydat"."""

from __future__ import annotations

import pytest

from app.services import text_fix


@pytest.mark.parametrize(("typed", "meant"), [
    ("run sfc scannow on my pc everydat at 4am", "run sfc scannow on my pc everyday at 4am"),
    ("i epxect bugs like these to be fixefd", "i expect bugs like these to be fixed"),
    ("remind me tommorow to buy mlik", "remind me tomorrow to buy milk"),
    ("whats the weathr in Tokyo", "what's the weather in Tokyo"),
    ("pls open the calculater", "please open the calculator"),
])
def test_typos_are_read_as_meant(typed, meant):
    assert text_fix.correct(typed) == meant


@pytest.mark.parametrize("text", [
    "Email Aravind about the meeting",  # a name, not "craving"
    "launch notepad on DESKTOP-AB12CD3 and open https://exmaple.com/pathh",
    "run `pyhton manag.py` in C:\\\\proejcts\\\\appp",
    'say "helo wrold" to claude',
    "set the varaible fooBarBaz to 42abc",
])
def test_names_code_paths_links_and_quotes_are_left_alone(text):
    fixed = text_fix.correct(text)
    for part in ("Aravind", "DESKTOP-AB12CD3", "https://exmaple.com/pathh", "`pyhton manag.py`", "C:\\\\proejcts",
                 '"helo wrold"', "fooBarBaz", "42abc"):
        if part in text:
            assert part in fixed


def test_contacts_and_devices_are_never_corrected(monkeypatch):
    monkeypatch.setattr(text_fix, "_NAMES", frozenset({"quillson"}))
    assert text_fix.correct("send quillson a message") == "send quillson a message"


def test_it_is_fast_and_silent_without_the_library(monkeypatch):
    monkeypatch.setattr(text_fix, "_SYM", False)
    assert text_fix.correct("helllo wrold") == "helllo wrold"


@pytest.mark.parametrize("text,english", [
    ("open Calculator", True), ("type 12*3= in Calculator", True), ("send hi to Priya on WhatsApp", True),
    ("öffne den Taschenrechner", False), ("abre la calculadora", False), ("ouvre la calculatrice", False),
    ("calculator kholo", False), ("открой калькулятор", False), ("電卓を開いて", False),
    ("preview https://docs.example.com/zzqx/wvut", True), ("muestra https://docs.example.com/show/me/this", False),
    ("opn calclator", False), ("12*3", False), ("", False),  # it cannot be told: the model answers
])
def test_the_apps_own_english_sentences_are_only_for_english_messages(text, english):
    assert text_fix.in_english(text) is english
