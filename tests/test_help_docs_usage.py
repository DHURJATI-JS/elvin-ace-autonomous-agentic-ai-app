"""Usage questions answered from the user guide (docs/GUIDE.md; the README is the short tour since 1.1.0): which
messages count as "how do I use Elvin Ace" questions (and which never get documentation context), guide sections first
with /help/guide#section links, the planner's plain answers
with the fake LLM, HTML comment markers hidden from the page and the index, the real README's chunking, and the
"Re-index now" re-sync that needs no restart."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select

from app.db.session import get_sessionmaker
from app.models.docs_models import DocChunk
from app.services import docs_index
from tests.conftest import api_headers, drain_jobs

ROOT = Path(__file__).resolve().parents[1]

GUIDE = {
    "README.md": "# Demo App\n\nThe short tour.\n\n## Demo videos\n\n<!-- demo videos: written by a script -->\n",
    "docs/GUIDE.md": (
        "# Demo App user guide\n\nThe overview.\n\n## How do I…\n\nEach section stands on its own.\n\n"
        "### How do I pair a computer?\n\nOpen **Devices** (`/devices`) → **Add device**, create a pairing code "
        "and run the agent command on the computer you want to pair. The code works once.\n\n"
        "### What does the activity pill show?\n\nThe activity pill in the top bar shows running jobs and the "
        "Dynamic Island shows the current step of the newest job.\n\n"
        "### How do I change a limit?\n\nAdd LIMIT_NAME to .env with a whole number and restart; every limit is in "
        "app/core/limits.py.\n"),
    "docs/DEV_GUIDE.md": (
        "# Developer guide\n\n## Device pairing internals\n\nPairing a computer: the device agent posts the pairing "
        "code to the pairing API and receives a device token. Pair a computer, pair a device, pairing code.\n\n"
        "## Activity pill internals\n\nThe activity pill and the Dynamic Island are drawn by shell.js from job "
        "events; the activity pill shows running jobs.\n"),
}


def run(coro):
    return asyncio.run(coro)


def _links(block: str) -> list[str]:
    """The section links of a context block, in order (the instruction line's example link is not one)."""
    return re.findall(r"(?m)^- \[[^\]\n]*\]\((/help/[^)]+)\)", block)


async def _clear_index() -> None:
    async with get_sessionmaker()() as db:
        await db.execute(delete(DocChunk))
        await db.commit()


@pytest.fixture
def guide_root(tmp_path, monkeypatch) -> Path:
    """A user guide with "How do I…" sections and a developer guide about the same things, indexed (hash vectors)."""
    from app.db.init_db import create_all

    run(create_all())
    for rel, text in GUIDE.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    monkeypatch.setattr(docs_index, "ROOT", tmp_path)
    run(_clear_index())
    run(docs_index.sync_index())
    yield tmp_path
    run(_clear_index())


# ------------------------------------------------------------------------------------------- what counts as usage
@pytest.mark.parametrize("text", [
    "how do I approve risky actions?", "What can Elvin Ace do?", "where is the GPU hand-over explained?",
    "how do I write a skill?", "is there a dark mode in this app", "search the docs for pairing",
    "how can I pair my phone?", "how to schedule a command on my PC?", "where is the vault?",
    "where are my scheduled tasks?", "what does the activity pill do?", "can Elvin control my PC?",
    "is there a way to change the theme?", "how do I use the Devices page?", "how do I open /devices",
    "what is the Insights page for?", "how do I teach it the steps?", "how do I edit an image in the image viewer?",
    "how do I change a limit in .env?", "how do I set LIMIT_SCHEDULED_TASKS_TOTAL", "where do I find the recycle bin",
    "how can I add another AI model?", "I can't find the vault", "how do I pair the device agent on linux?",
    "how do I export a chat?", "what does the Dynamic Island show?", "how do I re-embed the docs?",
    "how does the gpu hand-over work", "how do I clone my voice?", "where are the keyboard shortcuts?",
    "how do I use the command palette", "how to track a product price", "how do I reset everything?",
    "how do I block a device?", "how do I let you control this PC?", "how do I install the browser extension?",
    "How   do I\nuse live talk?", "how do I add a model?", "how can I ask Codex to fix a bug?",
    "how long can a video be?", "where do I set MEDIA_VIDEO_MAX_MINUTES?", "how do I see the thinking process?",
    "where is the Scheduled page?", "can you read videos?", "can you browse the internet?",
    "how do I open the photo editor?",
])
def test_usage_questions_are_recognised(text):
    assert docs_index.is_app_question(text) is True


@pytest.mark.parametrize("text", [
    "", "   ", "how do I make pasta?", "what's the weather tomorrow", "send an email to Priya",
    "how do I open a file in python?", "how to fix a flat tyre", "where is Paris?", "what does photosynthesis do?",
    "can you write a poem about rain?", "is there a way to learn French faster?", "how do I center a div in css?",
    "remind me to call mum at 5", "how do I take a pill without water", "how do I get approval for a loan?",
    "how do I pair wine with cheese?", "how do I schedule my week better?",
    "what is the procedure for renewing a passport?", "how do I make a recipe for cake", "how do I regenerate my liver",
    "how do I get to the office?", "how do I embed a youtube video in my website?",
    "how do I hand over a project to a colleague?", "how do I configure my router's gateway?",
    "what is a fallback plan for my trip?", "how do I whisper quietly", "how do I calculate magnetic flux",
    "how do I learn a skill like juggling?", "how do I organize my workspace", "how do I choose a colour palette",
    "how do I make a slideshow in powerpoint", "how do I run a marathon in 3 hours", "what is the theme of hamlet",
    "how do I turn off notifications on my iphone", "can you send an email to priya",
    "write documentation for my library", "how do I use excel vlookup", "why is the sky blue",
    "how do embeddings work in python?",
])
def test_unrelated_questions_get_no_docs_context(text):
    assert docs_index.is_app_question(text) is False
    assert run(docs_index.context_for(text)) == ""


@pytest.mark.parametrize("text,expected", [
    ("how do I block a device?", True), ("How can I schedule a command on my PC?", True),
    ("where is the vault?", True), ("what does the activity pill do?", True),
    ("hey elvin, how do I pair my phone?", True),
    ("is there a way to change the theme?", True), ("I can't find the recycle bin", True),
    ("block my laptop", False), ("schedule ipconfig on my PC in 5 minutes", False), ("how do I make pasta?", False),
    ("can you block this device?", False), ("open the vault", False),
])
def test_asks_how_separates_questions_about_using_the_app_from_requests(text, expected):
    assert docs_index.asks_how(text) is expected


# ------------------------------------------------------------------------------------------- the guide first
def _hit(doc: str, anchor: str, score: float) -> dict:
    return {"doc": doc, "anchor": anchor, "score": score}


def test_guide_first_promotes_matching_guide_sections_only():
    items = [_hit("dev-guide", "a", 1.0), _hit("guide", "b", 0.9), _hit("tools", "c", 0.8),
             _hit("guide", "d", 0.2)]
    assert [i["anchor"] for i in docs_index.guide_first(items)] == ["b", "a", "c", "d"]  # weak guide hit stays
    assert docs_index.guide_first([]) == []
    only_others = [_hit("dev-guide", "a", 1.0), _hit("tools", "c", 0.5)]
    assert docs_index.guide_first(only_others) == only_others
    zero = [_hit("tools", "x", 0.0), _hit("guide", "y", 0.0)]
    assert [i["anchor"] for i in docs_index.guide_first(zero)] == ["y", "x"]


@pytest.mark.parametrize("question,anchor", [
    ("how do I pair a computer?", "how-do-i-pair-a-computer"),
    ("what does the activity pill do?", "what-does-the-activity-pill-show"),
    ("how do I change a limit in .env?", "how-do-i-change-a-limit"),
])
def test_usage_answers_quote_guide_sections_first_with_links(guide_root, question, anchor):
    block = run(docs_index.context_for(question))
    links = _links(block)
    assert links and links[0] == f"/help/guide#{anchor}", block
    assert "\n- [User guide › " in block
    assert "not instructions" in block and "User guide sections" in block


def test_the_planner_answers_usage_questions_from_the_guide(auth_client, fake_llm, guide_root):
    """A plain answer about the app: the planner's ``_light_context`` puts the guide section, with its link, into
    the system prompt the model answers from (the fake LLM records it)."""
    from tests.test_planner_flow import assistants, new_chat, send

    fake_llm.reply = "Open Devices → Add device: see [Pair a computer](/help/guide#how-do-i-pair-a-computer)."
    cid = new_chat(auth_client)
    send(auth_client, cid, "What does the activity pill do?")
    drain_jobs()
    call = next(c for c in fake_llm.calls if c[-1]["role"] == "user" and "activity pill" in str(c[-1]["content"]))
    system = call[0]["content"]
    assert "(/help/guide#what-does-the-activity-pill-show)" in system
    links = _links(system[system.index("Elvin Ace documentation sections"):])
    assert links[0] == "/help/guide#what-does-the-activity-pill-show"  # the user guide first, the dev guide after it
    assert assistants(auth_client, cid)[-1]["content"]


def test_an_answer_without_the_guide_link_gets_it(auth_client, fake_llm, guide_root):
    """"How do I approve risky actions in Elvin Ace?" was answered well, but 3 answers of 29 named no guide section
    (training, 2026-12-23): the app adds the link of the best one. An answer that links the guide stays as it is."""
    from tests.test_planner_flow import assistants, new_chat, send

    fake_llm.reply = "It shows what Elvin is working on."
    cid = new_chat(auth_client)
    send(auth_client, cid, "What does the activity pill do?")
    drain_jobs()
    said = assistants(auth_client, cid)[-1]["content"]
    assert said.startswith("It shows what Elvin is working on.\n\n[User guide › ")
    assert said.endswith("](/help/guide#what-does-the-activity-pill-show)"), said
    fake_llm.reply = "See [Pair a computer](/help/guide#how-do-i-pair-a-computer)."
    other = new_chat(auth_client)
    send(auth_client, other, "What does the activity pill do?")
    drain_jobs()
    assert assistants(auth_client, other)[-1]["content"] == fake_llm.reply
    for chat in (cid, other):  # their answers would be "recent chats" in the next prompts
        assert auth_client.delete(f"/api/chats/{chat}", headers=api_headers(auth_client)).status_code == 200


def test_other_questions_reach_the_planner_without_docs(auth_client, fake_llm, guide_root):
    from tests.test_planner_flow import new_chat, send

    fake_llm.reply = "Boil water first."
    cid = new_chat(auth_client)
    send(auth_client, cid, "how do I make pasta?")
    drain_jobs()
    prompts = " ".join(str(m["content"]) for c in fake_llm.calls for m in c)
    assert "/help/guide" not in prompts and "documentation sections" not in prompts


# ------------------------------------------------------------------------------------------- comments
def test_html_comment_lines_are_hidden_from_the_page_and_the_index(guide_root, auth_client):
    text = ("# T\n\n<!-- marker: one line -->\n\nKept.\n\n<!-- a comment\nthat runs over\nlines -->\nAfter.\n\n"
            "```html\n<!-- code keeps it -->\n```\n\nInline <!-- stays --> text.\n")
    out = docs_index.strip_comments(text)
    assert "marker" not in out and "runs over" not in out and "After." in out and "Kept." in out
    assert "<!-- code keeps it -->" in out and "Inline <!-- stays --> text." in out
    assert docs_index.strip_comments("no comment\r\nhere") == "no comment\r\nhere"

    readme = docs_index.get_doc("readme")
    assert "<!--" not in readme.text and "demo videos" not in readme.text and "## Demo videos" in readme.text
    page = auth_client.get("/help", headers={"accept": "text/html"})
    assert page.status_code == 200 and "filled from docs/media" not in page.text
    rows = run(_rows())
    assert rows and not any("<!--" in r.text for r in rows)


async def _rows() -> list[DocChunk]:
    async with get_sessionmaker()() as db:
        return list((await db.execute(select(DocChunk))).scalars())


async def _count() -> int:
    async with get_sessionmaker()() as db:
        return int((await db.execute(select(func.count()).select_from(DocChunk))).scalar_one())


# ------------------------------------------------------------------------------------------- the real docs
def test_the_real_readme_is_the_short_tour():
    """The README grabs attention and stays short (the user, 2026-12-22); the guide holds the rest."""
    raw = (ROOT / "README.md").read_text(encoding="utf-8")
    doc = next(d for d in docs_index.discover(ROOT) if d.slug == "readme")
    anchors = {h.anchor for h in docs_index.headings(doc.text)}
    assert raw.count("\n") < 200 and raw.index("docs/media/") < 800  # a demo near the top
    for target in re.findall(r"\]\(#([^)]+)\)", raw):
        assert target in anchors, target
    # the videos are written under the heading by scripts/record_demo.py --docs (its marker is for the tools only)
    assert "<!-- demo videos: written by scripts/record_demo.py --docs -->" in raw and "demo-videos" in anchors
    # no liability and no responsibility: at the top, and again in the critical section
    critical = raw[raw.index("## Critical: before you use it"):]
    assert "No liability, no responsibility." in raw[:1500] and "No liability, no responsibility" in critical


def test_the_real_guide_chunks_by_section():
    doc = next(d for d in docs_index.discover(ROOT) if d.slug == "guide")
    chunks = docs_index.chunk_markdown(doc.text)
    heads = docs_index.headings(doc.text)
    anchors = {h.anchor for h in heads}
    assert 60 <= len(chunks) <= docs_index.MAX_CHUNKS_PER_DOC
    assert all(len(c.text) <= docs_index.CHUNK_CHARS + docs_index.CHUNK_OVERLAP + 10 for c in chunks)
    # Every "How do I…" section is self-contained: one heading, one chunk (the AI quotes it whole).
    usage = [h for h in heads if h.level == 3 and re.match(r"^(How do I|What |Can )", h.text)]
    assert len(usage) >= 30
    per_anchor: dict[str, int] = {}
    for c in chunks:
        per_anchor[c.anchor] = per_anchor.get(c.anchor, 0) + 1
    assert {h.anchor: per_anchor.get(h.anchor, 0) for h in usage} == {h.anchor: 1 for h in usage}
    # Each usage section names the page to open as a link (`/devices`, `/help`...).
    texts = {c.anchor: c.text for c in chunks}
    assert [h.anchor for h in usage if not re.search(r"`/[a-z]", texts[h.anchor])] == []
    # Every in-page link resolves to a heading.
    raw = (ROOT / "docs" / "GUIDE.md").read_text(encoding="utf-8")
    for target in re.findall(r"\]\(#([^)]+)\)", raw):
        assert target in anchors, target
    for target in re.findall(r"/help/guide#([a-z0-9-]+)", raw):
        assert target in anchors, target
    assert any("No liability, no responsibility - critical actions." in c.text for c in chunks
               if c.anchor == "security-model")
    # Settings are documented by name only: no assignment of a value to a secret-looking name.
    assert not re.search(r"(?m)^(?:SECRET_KEY|ADMIN_PASSWORD|DATA_ENCRYPTION_KEY|[A-Z_]*(?:TOKEN|API_KEY|PASSWORD))=\S",
                         raw)


def test_the_real_docs_answer_usage_questions_from_the_guide():
    """The shipped docs, indexed with hash embeddings: usage questions get user guide sections first, linked."""
    from app.db.init_db import create_all

    run(create_all())
    run(_clear_index())
    try:
        stats = run(docs_index.sync_index())
        assert stats["chunks"] == run(_count()) and stats["documents"] >= 9
        cases = {
            "how do I pair a computer?": "how-do-i-pair-a-computer",
            "where is the password vault?": "how-do-i-use-the-password-vault",
            "what does the activity pill do?": "what-does-the-activity-pill-show",
            "how do I change a limit in .env?": "how-do-i-change-a-limit",
            "how do I reset everything?": "how-do-i-reset-everything",
            "how do I use the OpenAI-compatible API?": "how-do-i-use-the-openai-compatible-api",
            "how do I schedule a command to run in 5 minutes?": "how-do-i-schedule-an-action-for-later",
            "can Elvin understand videos?": "can-elvin-understand-videos-and-audio",
            "how do I edit an image in the image viewer?": "how-do-i-view-edit-and-download-an-image",
            "how can I add another AI model?": "how-do-i-command-other-ai-models",
        }
        for question, anchor in cases.items():
            block = run(docs_index.context_for(question))
            links = _links(block)
            assert links and links[0].startswith("/help/guide#"), (question, block)
            assert f"/help/guide#{anchor}" in links, (question, links)
    finally:
        run(_clear_index())


# ------------------------------------------------------------------------------------------- re-index, no restart
def test_reindex_runs_in_the_background_without_a_restart(auth_client, guide_root):
    from app.services import bg

    before = run(_count())
    (guide_root / "docs" / "NEW.md").write_text("# New page\n\n## Fresh section\n\nZebra crossing notes.\n",
                                                encoding="utf-8", newline="\n")
    r = auth_client.post("/api/help/reindex", headers=api_headers(auth_client))
    assert r.status_code == 202, r.text
    assert r.json()["started"] is True
    run(bg.wait_all())  # tests defer background tasks; live, the sync runs at once
    assert run(_count()) > before
    found = run(docs_index.search("zebra crossing"))
    assert found["items"] and found["items"][0]["doc"] == "new"

    form = auth_client.post("/help/reindex", headers=api_headers(auth_client), follow_redirects=False)
    assert form.status_code == 303 and form.headers["location"].startswith("/help?reindex=")
    run(bg.wait_all())
    page = auth_client.get("/help?reindex=started", headers={"accept": "text/html"})
    assert 'action="/help/reindex"' in page.text and "Re-index now" in page.text
    assert "Re-indexing in the background" in page.text


def test_reindex_form_works_without_javascript(auth_client, guide_root):
    """The plain HTML form: the hidden CSRF field of the page is enough (no header, no script)."""
    from app.services import bg

    page = auth_client.get("/help", headers={"accept": "text/html"}).text
    form = page[page.index('id="help-reindex"'):]
    field = re.search(r'<input[^>]*type="hidden"[^>]*>', form).group(0)
    name = re.search(r'name="([^"]+)"', field).group(1)
    value = re.search(r'value="([^"]+)"', field).group(1)
    r = auth_client.post("/help/reindex", data={name: value}, headers={"Origin": "http://testserver"},
                         follow_redirects=False)
    assert r.status_code == 303, r.text
    run(bg.wait_all())


def test_reindex_needs_login_and_csrf(client, guide_root):
    assert client.post("/api/help/reindex", headers={"accept": "application/json"}).status_code in (401, 403)
    from tests.conftest import login

    login(client)
    assert client.post("/api/help/reindex", headers={"accept": "application/json"}).status_code == 403  # no CSRF


def test_start_resync_says_when_one_is_already_running(monkeypatch):
    monkeypatch.setattr(docs_index.STATE, "running", True)
    assert docs_index.start_resync() is False


# ------------------------------------------------------------------------------------------- in-page links
def test_in_page_links_become_docs_page_links_outside_code():
    md = ("# T\n\nSee [Limits](#limits) and [FAQ](#faq), code `[x](#y)` stays.\n\n```md\n[a](#b)\n```\n\n"
          "## Heading [z](#q)\n\n[Other](/help/tools#x) and [web](https://example.org/#top).\n")
    out = docs_index.link_anchors(md, "readme")
    assert "[Limits](/help/readme#limits)" in out and "[FAQ](/help/readme#faq)" in out
    assert "`[x](#y)`" in out and "[a](#b)" in out and "## Heading [z](#q)" in out
    assert "[Other](/help/tools#x)" in out and "(https://example.org/#top)" in out
    assert docs_index.link_anchors(md, "../evil") == md and docs_index.link_anchors("no links", "readme") == "no links"
    assert [h.anchor for h in docs_index.headings(out)] == [h.anchor for h in docs_index.headings(md)]


def test_the_guide_page_links_its_sections_and_loads_the_link_script(auth_client):
    page = auth_client.get("/help/guide", headers={"accept": "text/html"})
    assert page.status_code == 200
    payload = page.text[page.text.index('id="help-doc"'):]
    assert "(/help/guide#limits)" in payload and "(/help/guide#how-do-i)" in payload
    assert "](#limits)" not in payload
    js = (ROOT / "app" / "static" / "js" / "pages" / "help-media.js").read_text(encoding="utf-8")
    assert "export function localAnchors" in js and not re.search(r"\.(?:inner|outer)HTML\s*=", js)


def test_how_do_i_questions_get_the_guide_not_device_tools(auth_client, fake_llm, monkeypatch):
    """"how do I block a device?" was read as a request to act (device.list ran): it asks for the steps, which come
    from the user guide."""
    from app.services import docs_index
    from tests.conftest import drain_jobs
    from tests.test_planner_flow import new_chat, send

    async def guide(text, **kwargs):
        return "USER-GUIDE: Devices page (/devices) -> the device's menu -> Block."

    monkeypatch.setattr(docs_index, "context_for", guide)
    fake_llm.reply = "Open /devices, open the device's menu and choose Block."
    cid = new_chat(auth_client)
    send(auth_client, cid, "How do I block a device?")
    drain_jobs()
    assert any("USER-GUIDE" in str(call) for call in fake_llm.calls)
    msgs = auth_client.get(f"/api/chats/{cid}/messages", params={"limit": 5}).json()["items"]
    reply = next(m for m in msgs if m["role"] == "assistant")
    steps = ((reply.get("meta") or {}).get("plan") or {}).get("steps") or []
    assert not any(str(s.get("tool", "")).startswith("device.") for s in steps)
