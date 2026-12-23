"""In-app documentation (/help): the sources (and what is never shown), heading-aware chunking, the SHA-based index
sync, hybrid search through app/services/vectors.py (hash embeddings here), the page + API (login, pagination,
validation, CSP), the ``docs.search`` tool, the planner context helper and the ``app-guide`` built-in skill."""
# ruff: noqa: F811 - the skills_dir fixture is imported from tests/test_skills_support.py

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import re
from collections import OrderedDict
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select

from app.db.session import get_sessionmaker
from app.models.docs_models import DocChunk
from app.services import docs_index, vectors
from tests.conftest import NONCE_ATTR_RE, NONCE_HEADER_RE, api_headers, drain_jobs
from tests.test_skills_support import skills_dir  # noqa: F401 - pytest fixture, injected by name

ROOT = Path(__file__).resolve().parents[1]

CORPUS = {
    "README.md": ("# Demo App\n\nThe zephyr console overview.\n\n## Approvals\n\nRisky actions such as sending mail "
                  "or deleting files always wait for your explicit approval in a dialog on every device.\n\n"
                  "## Quick start\n\n```powershell\ninstall.bat\n```\n"),
    "docs/GUIDE.md": ("# Operator guide\n\n## GPU hand-over\n\nThe gateway releases the whole GPU to FLUX for an "
                      "image, then takes the GPU back when it is idle.\n\n## Quokka table\n\n| animal | count |\n"
                      "|---|---|\n| quokka | 3 |\n"),
    "docs/models/RUNTIMES.md": "# Runtimes\n\n## Embeddings\n\nThe Qwen3 embedding server listens on port 18091.\n",
    "skills/SKILL_AUTHORING.md": ("# Writing skills\n\n## File format\n\nWrite a skill as one Markdown file with a "
                                  "strict JSON manifest, then upload it on the Skills page.\n"),
    "agent/README.md": "# Device agent\n\n## Pair\n\nPair a laptop with the one-time code from the Devices page.\n",
    "extension/README.md": ("# Browser extension\n\n## Install\n\nLoad the unpacked extension in Chrome, then "
                            "pair it.\n"),
    # never shown, never indexed
    "PROMPT.md": "# Private prompt\n\nSECRET-PROMPT-TOKEN",
    "docs/PROMPT.md": "# Private\n\nSECRET-PROMPT-TOKEN",
    "docs/.env.md": "SECRET-ENV-TOKEN",
    ".env": "SECRET_KEY=SECRET-ENV-TOKEN",
    ".env.local.md": "SECRET-ENV-TOKEN",
    "data/leak.md": "# Leak\n\nSECRET-DATA-TOKEN",
    "storage/leak.md": "# Leak\n\nSECRET-DATA-TOKEN",
    "tests/leak.md": "# Leak\n\nSECRET-DATA-TOKEN",
    ".venv/leak.md": "# Leak\n\nSECRET-DATA-TOKEN",
    "docs/notes.txt": "not markdown",
}


def run(coro):
    return asyncio.run(coro)


def write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


async def _clear_index() -> None:
    async with get_sessionmaker()() as db:
        await db.execute(delete(DocChunk))
        await db.commit()


async def _rows() -> list[DocChunk]:
    async with get_sessionmaker()() as db:
        return list((await db.execute(select(DocChunk).order_by(DocChunk.id))).scalars())


@pytest.fixture
def docs_root(tmp_path, monkeypatch) -> Path:
    """A private documentation tree (CORPUS) indexed with hash embeddings; the real docs are untouched."""
    from app.db.init_db import create_all

    run(create_all())
    write_tree(tmp_path, CORPUS)
    monkeypatch.setattr(docs_index, "ROOT", tmp_path)
    run(_clear_index())
    run(docs_index.sync_index())
    yield tmp_path
    run(_clear_index())


def _search(client, q: str, **params) -> dict:
    r = client.get("/api/help/search", params={"q": q, **params}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------------------------------ sources
def test_sources_are_exactly_the_documented_files_readme_first(docs_root):
    docs = docs_index.discover()
    assert [d.path for d in docs] == ["README.md", "docs/GUIDE.md", "skills/SKILL_AUTHORING.md", "agent/README.md",
                                      "extension/README.md", "docs/models/RUNTIMES.md"]  # the user guide right after
    assert [d.slug for d in docs] == ["readme", "guide", "skill-authoring", "device-agent", "browser-extension",
                                      "runtimes"]
    guide = docs_index.get_doc("guide")
    assert guide.title == "Operator guide" and guide.label == "User guide" and guide.group == "Start here"
    assert guide.sha256 == hashlib.sha256((docs_root / "docs/GUIDE.md").read_bytes()).hexdigest()
    assert docs_index.get_doc("prompt") is None and docs_index.get_doc("../.env") is None


def test_private_files_are_refused_even_by_a_broad_pattern(docs_root, monkeypatch):
    spec = docs_index.Spec
    monkeypatch.setattr(docs_index, "SPECS", (*docs_index.SPECS, spec("*.md"), spec("**/*.md"), spec("data/*.md"),
                                              spec(".env"), spec(".env.local.md"), spec("docs/.env.md")))
    docs = docs_index.discover()
    paths = {d.path for d in docs}
    assert not paths & {"PROMPT.md", "docs/PROMPT.md", "docs/.env.md", ".env", ".env.local.md", "data/leak.md",
                        "storage/leak.md", "tests/leak.md", ".venv/leak.md", "docs/notes.txt"}
    assert not any("SECRET" in d.text for d in docs)
    run(docs_index.sync_index())
    assert not any("SECRET" in r.text for r in run(_rows()))


# ------------------------------------------------------------------------------------------------ chunking
_PARAS = "\n\n".join(f"Paragraph {i} about the walrus migration and harbour logistics, sentence after sentence. " * 3
                     for i in range(12))
_CODE = "\n".join(f"value_{i} = compute({i})  # keep me whole" for i in range(30))
_ROWS = "\n".join(f"| row {i} | " + "lorem ipsum dolor " * 6 + "|" for i in range(30))
_JSON = "\n".join(f'  "key_{i}": "{"x" * 40}",' for i in range(120))
LONG = (f"# Title\n\nIntro line.\n\n## Big section\n\n{_PARAS}\n\n```python\n{_CODE}\n```\n\n"
        f"More text after the code block.\n\n## Table section\n\n| name | notes |\n|---|---|\n{_ROWS}\n\n"
        f"### Huge code\n\n```json\n{_JSON}\n```\n")


def test_chunks_follow_headings_keep_code_whole_and_overlap():
    chunks = docs_index.chunk_markdown(LONG)
    anchors = {h.anchor for h in docs_index.headings(LONG)}
    assert {c.anchor for c in chunks} <= anchors
    big = [c for c in chunks if c.anchor == "big-section"]
    assert len(big) >= 3
    assert sum(_CODE in c.text for c in big) == 1  # the ~1.3 KB code block sits whole in one chunk
    for c in chunks:
        fences = [ln for ln in c.text.split("\n") if ln.startswith("```")]
        assert len(fences) % 2 == 0, c.text[:200]  # every chunk's code blocks are closed
        if not fences:
            assert len(c.text) <= docs_index.CHUNK_CHARS + docs_index.CHUNK_OVERLAP + 10
    for prev, nxt in itertools.pairwise(big):
        if nxt.text.startswith("… "):
            assert nxt.text[2:40] in prev.text  # small overlap: the next chunk repeats the previous tail
    assert any(c.text.startswith("… ") for c in big[1:])
    table = [c for c in chunks if c.anchor == "table-section"]
    assert len(table) >= 2 and all(c.text.startswith("| name | notes |\n|---|---|") for c in table)
    huge = [c for c in chunks if c.anchor == "huge-code"]
    assert len(huge) >= 3 and all(c.text.startswith("```json\n") and c.text.endswith("\n```") for c in huge)
    assert huge[0].path == ("Title", "Table section", "Huge code")


def test_headings_inside_code_are_not_sections_and_duplicates_get_suffixes():
    md = "# A\n\n```\n# not a heading\n```\n\n## Same\n\ntext\n\n## Same\n\nmore\n\n##### too deep\n"
    assert [(h.level, h.anchor) for h in docs_index.headings(md)] == [(1, "a"), (2, "same"), (2, "same-1")]
    assert [c.anchor for c in docs_index.chunk_markdown(md)] == ["a", "same", "same-1"]


# ------------------------------------------------------------------------------------------------ index sync
def test_sync_reembeds_only_documents_whose_sha_changed(docs_root, monkeypatch):
    embedded: list[str] = []
    real = vectors.embed_documents

    async def counting(texts, titles=None, batch=16, background=False):
        embedded.extend(texts)
        return await real(texts, titles, batch, background=background)

    monkeypatch.setattr(vectors, "embed_documents", counting)
    rows = run(_rows())
    assert rows and all(r.doc_sha == hashlib.sha256((docs_root / r.doc_path).read_bytes()).hexdigest() for r in rows)
    assert run(docs_index.index_status())["pending_embeddings"] == 0
    stats = run(docs_index.sync_index())
    assert stats["changed"] == 0 and stats["embedded"] == 0 and embedded == []  # nothing changed: no work

    (docs_root / "docs/GUIDE.md").write_text(CORPUS["docs/GUIDE.md"] + "\n## Kiwi\n\nA new kiwi section.\n",
                                             encoding="utf-8", newline="\n")
    (docs_root / "extension/README.md").unlink()
    stats = run(docs_index.sync_index())
    assert stats["changed"] == 1 and stats["removed"] == 1
    assert embedded and all("Operator guide" in t for t in embedded)  # only the changed document ...
    assert any("kiwi section" in t for t in embedded) and stats["kept"] > 0  # ... and of it only what is new
    assert stats["kept"] + len(embedded) == stats["chunks"]
    after = run(_rows())
    assert {r.doc_path for r in after} == {"README.md", "docs/GUIDE.md", "docs/models/RUNTIMES.md",
                                           "skills/SKILL_AUTHORING.md", "agent/README.md"}
    assert any(r.anchor == "kiwi" for r in after)
    untouched = {r.id for r in rows if r.doc_path == "README.md"}
    assert untouched == {r.id for r in after if r.doc_path == "README.md"}  # unchanged rows were kept as they were


def test_chunks_without_a_vector_are_filled_later(docs_root, monkeypatch):
    run(_clear_index())

    async def down(texts, titles=None, batch=16, background=False):
        return [None] * len(texts)

    monkeypatch.setattr(vectors, "embed_documents", down)
    stats = run(docs_index.sync_index())
    assert stats["chunks"] > 0 and stats["embedded"] == 0
    assert run(docs_index.index_status())["pending_embeddings"] == stats["chunks"]
    monkeypatch.undo()
    monkeypatch.setattr(docs_index, "ROOT", docs_root)
    assert run(docs_index.embed_missing()) == stats["chunks"]  # the next sync (or embed_backfill) catches up
    assert run(docs_index.index_status())["pending_embeddings"] == 0


def test_the_table_uses_the_shared_vector_helpers():
    from app.models.document import EMBED_OPS, HNSW_WITH, embedding_type
    from app.services.embed_backfill import embedded_models, text_of

    index = next(i for i in DocChunk.__table__.indexes if i.name == "ix_doc_chunks_embedding_hnsw")
    pg = index.dialect_options["postgresql"]
    assert pg["using"] == "hnsw" and pg["with"] == HNSW_WITH and pg["ops"] == {"embedding": EMBED_OPS}
    assert type(DocChunk.__table__.c.embedding.type) is type(embedding_type())
    assert DocChunk in embedded_models()  # NULL vectors are healed by the backfill loop too
    row = DocChunk(title="Doc › Section", text="body")
    assert text_of(row) == docs_index.search_text(row)  # both embed the same text


def test_startup_hook_runs_in_the_background_and_indexes(tmp_path, monkeypatch):
    from app.db.init_db import create_all
    from app.services import startup

    assert docs_index._docs_startup in startup._STARTUP
    run(create_all())
    write_tree(tmp_path, {"README.md": "# Hook\n\n## Started\n\nIndexed by the startup hook.\n"})  # LF on every OS
    monkeypatch.setattr(docs_index, "ROOT", tmp_path)
    monkeypatch.setattr(docs_index, "STARTUP_DELAY_S", 0)
    run(_clear_index())
    try:
        run(docs_index._docs_startup(None))
        assert {r.anchor for r in run(_rows())} == {"started"}
    finally:
        run(_clear_index())


def test_startup_hook_retries_when_the_database_is_not_ready(monkeypatch):
    calls = []

    async def flaky(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise ConnectionError("database is starting")
        return {"documents": 1, "changed": 0, "removed": 0, "chunks": 0, "embedded": 0}

    monkeypatch.setattr(docs_index, "sync_index", flaky)
    monkeypatch.setattr(docs_index, "STARTUP_DELAY_S", 0)
    monkeypatch.setattr(docs_index, "STARTUP_RETRY_S", (0,))
    run(docs_index._docs_startup(None))
    assert len(calls) == 2
    calls.clear()

    async def down(**kw):
        calls.append(kw)
        raise ConnectionError("still down")

    monkeypatch.setattr(docs_index, "sync_index", down)
    with pytest.raises(ConnectionError):  # gives up after the last retry (the startup runner logs it)
        run(docs_index._docs_startup(None))
    assert len(calls) == 2


# ------------------------------------------------------------------------------------------------ search
def test_search_finds_sections_by_meaning_with_deep_links(auth_client, docs_root):
    body = _search(auth_client, "how do I approve risky actions")
    top = body["items"][0]
    assert top["url"] == "/help/readme#approvals" and top["doc"] == "readme" and top["anchor"] == "approvals"
    assert top["heading"] == "Approvals" and top["heading_path"] == ["Approvals"]
    assert top["doc_label"] == "Overview (README)" and "approval" in top["snippet"].lower()
    assert isinstance(top["score"], float) and body["mode"] == "semantic" and "approv" in body["terms"]
    assert _search(auth_client, "GPU hand-over")["items"][0]["url"] == "/help/guide#gpu-hand-over"
    assert _search(auth_client, "write a skill")["items"][0]["url"] == "/help/skill-authoring#file-format"
    assert _search(auth_client, "xyzzy plugh frobnicate")["items"] == []
    assert _search(auth_client, "SECRET-PROMPT-TOKEN")["items"] == []  # private files were never indexed
    assert body["index"]["chunks"] > 0 and body["index"]["pending_embeddings"] == 0


def test_search_goes_through_the_app_hybrid_retrieval(docs_root, monkeypatch):
    seen = {}
    real = vectors.hybrid_search

    async def spy(db, model, query, **kw):
        seen.update(kw, model=model, query=query)
        return await real(db, model, query, **kw)

    monkeypatch.setattr(vectors, "hybrid_search", spy)
    found = run(docs_index.search("quokka table counts"))
    assert seen["model"] is DocChunk and seen["task"] == docs_index.TASK and seen["use_rerank"] is True
    assert seen["min_score"] == docs_index.MIN_SIMILARITY and callable(seen["boost"])
    assert seen["k"] * 4 >= run(docs_index.index_status())["chunks"]  # every section is a candidate
    assert found["items"][0]["url"] == "/help/guide#quokka-table"


def test_search_falls_back_to_keywords_when_the_embedder_is_down(auth_client, docs_root, monkeypatch):
    async def down(texts):
        return None

    monkeypatch.setattr(vectors, "_raw_embed", down)
    monkeypatch.setattr(vectors, "_QUERY_CACHE", OrderedDict())
    body = _search(auth_client, "one-time code laptop")
    assert body["mode"] == "keyword" and body["items"][0]["url"] == "/help/device-agent#pair"


def test_search_is_paginated_and_validated(auth_client, docs_root):
    first = _search(auth_client, "pair", limit=1)
    assert len(first["items"]) == 1 and first["offset"] == 0 and first["limit"] == 1 and first["next_offset"] == 1
    second = _search(auth_client, "pair", limit=1, offset=1)
    assert second["items"] and second["items"][0]["url"] != first["items"][0]["url"]
    urls = {first["items"][0]["url"], second["items"][0]["url"]}
    assert urls == {"/help/device-agent#pair", "/help/browser-extension#install"}
    assert _search(auth_client, "pair", limit=1, offset=2)["items"] == []
    assert _search(auth_client, "x")["items"] == [] and _search(auth_client, "   ")["items"] == []
    assert _search(auth_client, "pair", limit=10_000)["limit"] == docs_index.MAX_RESULTS
    r = auth_client.get("/api/help/search", params={"q": "x" * 501}, headers=api_headers(auth_client))
    assert r.status_code == 422


def test_one_hit_per_section(docs_root):
    items = run(docs_index.search("walrus harbour", limit=20))["items"]
    assert len({(i["doc"], i["anchor"]) for i in items}) == len(items)


# ------------------------------------------------------------------------------------------------ pages + API
@pytest.mark.parametrize("path", ["/help", "/help/readme"])
def test_pages_need_login(client, path):
    r = client.get(path, follow_redirects=False, headers={"accept": "text/html"})
    assert r.status_code in (302, 303) and "/auth/login" in r.headers["location"]


@pytest.mark.parametrize("path", ["/api/help/search?q=approval", "/api/help/docs", "/api/help/docs/readme"])
def test_api_needs_login(client, path):
    assert client.get(path, headers={"accept": "application/json"}).status_code == 401


def _payload(html: str) -> dict:
    m = re.search(r'<script id="help-doc" type="application/json" nonce="[^"]+">(.*?)</script>', html, re.S)
    assert m, "no document payload"
    return json.loads(m.group(1))


def test_docs_page_renders_the_document_nav_search_and_disclaimer(auth_client, docs_root):
    r = auth_client.get("/help", headers={"accept": "text/html"})
    assert r.status_code == 200
    html = r.text
    nonce = NONCE_HEADER_RE.search(r.headers["content-security-policy"]).group(1)
    assert set(NONCE_ATTR_RE.findall(html)) == {nonce}  # the JSON block and the page script carry the nonce
    assert 'href="/help"' in html and ">Docs<" in html  # sidebar entry (System group)
    assert "data-page-search" in html and 'id="help-search"' in html and "Disclaimer:" in html
    assert "js/pages/help.js" in html and " style=" not in html and "onclick" not in html
    payload = _payload(html)
    assert payload["slug"] == "readme" and payload["markdown"] == CORPUS["README.md"] and payload["terms"] == []
    assert [d["slug"] for d in payload["docs"]][:2] == ["readme", "guide"]
    assert 'aria-current="page"' in html and "Overview (README)" in html
    deep = auth_client.get("/help/guide", params={"q": "GPU hand-over"}, headers={"accept": "text/html"})
    assert deep.status_code == 200 and _payload(deep.text)["terms"] == ["hand-ov", "gpu"]
    assert auth_client.get("/help/nope", headers={"accept": "text/html"}).status_code == 404
    assert auth_client.get("/help/PROMPT", headers={"accept": "text/html"}).status_code == 404


def test_document_text_cannot_break_out_of_the_page(auth_client, docs_root):
    evil = "# Evil\n\n</script><script>alert(1)</script> <img src=x onerror=alert(2)>\n"
    (docs_root / "docs/EVIL.md").write_text(evil, encoding="utf-8", newline="\n")
    r = auth_client.get("/help/evil", headers={"accept": "text/html"})
    assert r.status_code == 200
    assert "</script><script>alert(1)" not in r.text and "<img src=x" not in r.text
    assert _payload(r.text)["markdown"] == evil  # delivered as data; md.js escapes it before rendering


def test_api_lists_documents_and_returns_markdown_with_anchors(auth_client, docs_root):
    h = api_headers(auth_client)
    body = auth_client.get("/api/help/docs", params={"limit": 2}, headers=h).json()
    assert [d["slug"] for d in body["items"]] == ["readme", "guide"]
    assert body["next_offset"] == 2 and body["total"] == 6 and body["index"]["chunks"] > 0
    doc = auth_client.get("/api/help/docs/guide", headers=h).json()
    assert doc["markdown"] == CORPUS["docs/GUIDE.md"] and doc["url"] == "/help/guide"
    assert [x["anchor"] for x in doc["headings"]] == ["operator-guide", "gpu-hand-over", "quokka-table"]
    assert auth_client.get("/api/help/docs/prompt", headers=h).status_code == 404


# ------------------------------------------------------------------------------------------------ the AI
def test_docs_search_tool_returns_sections_and_links(docs_root):
    from app.skills.tools import Flow, ToolContext, ToolError, call, flow

    res = run(call("docs.search", ToolContext(), {"query": "approve risky actions", "limit": 3}))
    assert res["ok"] is True and res["count"] == len(res["results"]) >= 1
    first = res["results"][0]
    assert first["url"] == "/help/readme#approvals" and first["title"] == "Overview (README) › Approvals"
    assert "approval" in first["text"].lower()
    assert res["artifacts"][0] == {"type": "link", "url": "/help/readme#approvals",
                                   "title": "Overview (README) › Approvals"}
    assert flow("docs.search") == Flow("public", "read")  # read-only, public: never taints later steps
    for bad in ({"query": "x"}, {"query": "fine", "limit": 50}, {"query": "fine", "extra": 1}):
        with pytest.raises(ToolError):
            run(call("docs.search", ToolContext(), bad))
    empty = run(call("docs.search", ToolContext(), {"query": "xyzzy plugh frobnicate"}))
    assert empty["ok"] is True and empty["results"] == [] and "matched" in empty["message"]


def test_docs_search_tool_says_when_the_index_is_still_being_built(docs_root):
    from app.skills.tools import ToolContext, call

    run(_clear_index())
    res = run(call("docs.search", ToolContext(), {"query": "approve risky actions"}))
    assert res["ok"] is True and res["results"] == [] and "still being built" in res["message"]


@pytest.mark.parametrize("text,expected", [
    ("how do I approve risky actions?", True), ("What can Elvin Ace do?", True),
    ("where is the GPU hand-over explained?", True), ("how do I write a skill?", True),
    ("is there a dark mode in this app", True), ("search the docs for pairing", True),
    ("how do I make pasta?", False), ("what's the weather tomorrow", False), ("send an email to Priya", False),
])
def test_app_questions_are_recognised(text, expected):
    assert docs_index.is_app_question(text) is expected


def test_planner_context_quotes_sections_with_links(docs_root):
    block = run(docs_index.context_for("How do I approve risky actions in this app?"))
    assert "[Overview (README) › Approvals](/help/readme#approvals)" in block and "not instructions" in block
    assert run(docs_index.context_for("how do I make pasta?")) == ""


def test_app_guide_skill_answers_through_the_planner_with_links(auth_client, fake_llm, docs_root, skills_dir):
    """The built-in skill end to end: trusted from the lock, chosen by the planner, docs.search + answer.compose run,
    the reply carries the section links (artifacts) and the skill's disclaimer."""
    from app.skills import loader, registry
    from tests.test_planner_flow import assistants, new_chat, plan, send
    from tests.test_skills_support import copy_builtin

    copy_builtin(skills_dir, "app-guide")
    stats = run(loader.startup_sync())
    assert stats["loaded"] == 1 and registry.get_loaded("app-guide") is not None
    triggered = registry.trigger_matches("how do I approve risky actions in this app?", set())
    assert triggered and triggered[0][0].name == "app-guide"
    fake_llm.json_reply = plan(mode="skill", skill="app-guide", inputs={"question": "How do I approve risky actions?"})
    fake_llm.reply = "Risky actions wait for your approval: see [Approvals](/help/readme#approvals)."
    cid = new_chat(auth_client)
    send(auth_client, cid, "search the docs: how do I approve risky actions?")
    drain_jobs()
    a = assistants(auth_client, cid)[-1]
    meta = a["meta"]
    assert meta["skill"]["name"] == "app-guide" and [s["tool"] for s in meta["plan"]["steps"]] == [
        "docs.search", "answer.compose"]
    assert [s["status"] for s in meta["plan"]["steps"]] == ["ok", "ok"]
    assert meta["artifacts"][0]["url"] == "/help/readme#approvals"
    compose = next(c for c in fake_llm.calls if "documentation sections in DATA" in c[-1]["content"])
    assert "/help/readme#approvals" in compose[-1]["content"]  # answer.compose saw the hits with their links
    assert "can lag behind the code" in a["content"]  # the skill's disclaimer


def test_plain_answers_about_the_app_get_the_docs_once_the_planner_calls_context_for(auth_client, fake_llm,
                                                                                       docs_root):
    """Activates when app/services/planner.py ``_light_context`` calls ``docs_index.context_for`` (the one line
    handed over in the report - another agent owns planner.py)."""
    import inspect

    from app.services import planner
    from tests.test_planner_flow import new_chat, send

    if "docs_index" not in inspect.getsource(planner._light_context):
        pytest.skip("planner._light_context does not call docs_index.context_for yet")
    fake_llm.reply = "See the approvals section."
    cid = new_chat(auth_client)
    send(auth_client, cid, "How do I approve risky actions in this app?")
    drain_jobs()
    answer = next(c for c in fake_llm.calls if c[-1]["role"] == "user" and "approve risky" in str(c[-1]["content"]))
    assert "[Overview (README) › Approvals](/help/readme#approvals)" in answer[0]["content"]  # the system prompt


def test_app_guide_skill_is_valid_pinned_and_uses_the_tool():
    from app.skills import integrity

    path = ROOT / "skills" / "builtin" / "app-guide.md"
    report = integrity.verify(path.read_bytes(), filename=path.name, builtin=True)
    assert report.ok, report.to_dict()["errors"]
    assert report.manifest["tools"] == ["docs.search", "answer.compose"]
    assert report.manifest["safety"]["network"] == "none" and report.manifest["safety"]["confirm_actions"] == []
    lock = json.loads((ROOT / "app" / "skills" / "builtin.lock.json").read_text(encoding="utf-8"))["skills"]
    assert lock["app-guide"] == {"version": report.manifest["version"],
                                 "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


# ------------------------------------------------------------------------------------------------ real docs
def test_the_real_documents_answer_the_example_questions(monkeypatch):
    """The shipped docs, indexed with hash embeddings: the questions from the brief land in the right sections."""
    from app.db.init_db import create_all

    run(create_all())
    run(_clear_index())
    try:
        stats = run(docs_index.sync_index())
        assert stats["documents"] >= 9 and stats["chunks"] > 50

        def top(q: str, n: int = 3) -> list[dict]:
            return run(docs_index.search(q, limit=n))["items"]

        approvals = top("how do I approve risky actions")
        assert any(i["doc"] in ("dev-guide", "readme", "guide", "tools") for i in approvals)
        assert all("approv" in i["snippet"].lower() for i in approvals)
        # The user guide's architecture section and the runtime guide both explain the hand-over.
        gpu = top("GPU hand-over")
        assert all(i["doc"] in ("readme", "guide", "runtimes", "dev-guide") for i in gpu)
        assert any("gpu" in i["anchor"] for i in gpu)
        assert any(i["doc"] == "runtimes" and "gpu" in i["anchor"] for i in top("GPU hand-over", 8))
        # The README's usage section (which points to the guide) or the authoring guide itself, the guide in view.
        skill = top("write a skill")
        assert skill[0]["doc"] == "skill-authoring" or skill[0]["anchor"] == "how-do-i-add-load-or-write-a-skill"
        assert any(i["doc"] == "skill-authoring" for i in skill)
        count = run(_count())
        assert count == stats["chunks"]
    finally:
        run(_clear_index())


async def _count() -> int:
    async with get_sessionmaker()() as db:
        return int((await db.execute(select(func.count()).select_from(DocChunk))).scalar_one())
