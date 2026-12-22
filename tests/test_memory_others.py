"""The "Others" memory category (the user's request): anything worth remembering that fits none of the categories is
kept under "Others" - never passed off as a fact about the user."""

from __future__ import annotations

import pytest

from app.models.memory import MEMORY_KINDS
from app.services.memory import classify_kind


def test_others_is_a_category_the_user_can_add_to():
    from app.routers.memory_page import DESCRIPTIONS, USER_KINDS
    from app.skills.core_tools import REMEMBER_KINDS

    assert MEMORY_KINDS["other"] == "Others"
    assert "other" in USER_KINDS and "other" in REMEMBER_KINDS and DESCRIPTIONS["other"]
    kinds = list(MEMORY_KINDS)
    assert kinds.index("other") == kinds.index("event") + 1  # last of the user's own categories on the page


@pytest.mark.parametrize(("text", "kind"), [
    ("Remember that the wifi password at the cabin is on the fridge", "other"),
    ("Remember this: the spare key is under the blue pot", "other"),
    ("Remember that I love jazz", "like"),
    ("Remember that my sister Ana lives in Porto", "relationship"),
    ("Please remember my name is Sam", "fact"),
])
def test_explicit_remember_requests_get_the_right_category(text, kind):
    assert classify_kind(text) == kind


def test_an_unknown_kind_is_kept_under_others(auth_client):
    from app.services.memory import remember
    from tests.conftest import run_db

    async def save(db):
        mem = await remember("trivia", "The cabin wifi password is on the fridge", db=db, embedding=None)
        return mem.kind

    assert run_db(auth_client, save) == "other"


def test_memory_search_accepts_every_category():
    import app.skills.core_tools  # noqa: F401 - registers the memory tools
    from app.skills.tools import TOOLS

    spec = TOOLS["memory.search"].params["properties"]["kinds"]
    assert spec["maxItems"] == len(MEMORY_KINDS) and "other" in spec["items"]["enum"]
