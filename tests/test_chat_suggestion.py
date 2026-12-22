"""The composer's prefill (like Claude Code's suggested prompt): the reply's closing offer becomes the user's likely
next message - Tab accepts it. From the user's screenshots: a music reply ending "Shall I generate a cover image for
this track as well?" and a VS Code reply ending "... like open a specific file or run a command?"."""

from __future__ import annotations

import pytest

from app.services.chat_service import suggest_follow_up


@pytest.mark.parametrize(("answer", "expected"), [
    ("Okay, I've generated a 60-second track.\n\nShall I generate a cover image for this track as well?",
     "Yes, generate a cover image for this track as well"),
    ("I launched VS Code.\n\nWould you like me to do anything else with VS Code, like open a specific file or run a "
     "command?", "Yes, open a specific file"),
    ("Added Riley. Would you like me to add a note to their contact information?",
     "Yes, add a note to their contact information"),
    ("Done. Shall I add a reminder for you too?", "Yes, add a reminder too"),
    ("Here is the poem. Would you like to hear it read aloud?", "Yes, I'd like to hear it read aloud"),
    ("Do you want me to save it to your documents?", "Yes, save it to my documents"),
    # live: the closing quote of the previous sentence ended up in front of the offer
    ('I\'ve added a note titled "idea" with the body "check it." Would you like me to pin it or add any tags?',
     "Yes, pin it or add any tags"),
])
def test_closing_offers_become_the_suggested_reply(answer, expected):
    assert suggest_follow_up(answer) == expected


@pytest.mark.parametrize("answer", [
    "Canberra is the capital of Australia.",
    "What time works best for you?",  # a question for the user, not an offer: no guessing their answer
    "~~I've deleted your notes.~~\n\n> ⚠️ **Correction:** shall I really do that?",  # struck / quoted text is no offer
    "```python\nprint('shall i?')\n```",
    "",
])
def test_no_suggestion_without_an_offer(answer):
    assert suggest_follow_up(answer) is None
