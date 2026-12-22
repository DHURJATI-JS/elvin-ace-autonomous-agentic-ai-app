"""Semantic search over file contents (hash embeddings in tests) fused with name matching; text extraction of
office documents and PDFs; re-indexing after a change; chunking; the metadata-only search tool."""
# ruff: noqa: F811  (pytest fixtures imported from tests/test_files_support.py are injected by name)

from __future__ import annotations

from app.db.session import get_sessionmaker
from app.services import file_index, file_ops
from app.skills.tools import ToolContext, call
from tests.conftest import api_headers, drain_jobs
from tests.test_files_support import (  # noqa: F401 - pytest fixtures, injected by name
    _integrity_safety_net,
    clam,
    docx_bytes,
    get_row,
    pdf_bytes,
    pptx_bytes,
    run,
    uid,
    upload,
    xlsx_bytes,
)


def _search(client, q: str, **params) -> list[dict]:
    r = client.get("/api/files/search", params={"q": q, **params}, headers=api_headers(client))
    assert r.status_code == 200, r.text
    return r.json()["items"]


def test_semantic_search_finds_the_right_file(auth_client, clam):
    tag = uid()
    body = upload(auth_client, [
        (f"q3-{tag}.txt", b"The quarterly revenue forecast shows EBITDA margins improving across all regions."),
        (f"pie-{tag}.txt", b"Grandmother's apple pie recipe: cinnamon, butter, flour and sliced apples."),
        (f"trip-{tag}.md", b"# Kyoto itinerary\nTemples, a bamboo forest and a tea ceremony on day two."),
    ]).json()
    ids = {f["name"]: f["id"] for f in body["files"]}
    drain_jobs()
    assert all(run(get_row(i)).indexed for i in ids.values())
    top = _search(auth_client, "revenue forecast margins")[0]
    assert top["id"] == ids[f"q3-{tag}.txt"] and "revenue" in top["snippet"].lower() and "content" in top["match"]
    assert _search(auth_client, "cinnamon apple pie recipe")[0]["id"] == ids[f"pie-{tag}.txt"]
    by_name = _search(auth_client, f"trip-{tag}")[0]
    assert by_name["id"] == ids[f"trip-{tag}.md"] and "name" in by_name["match"]
    assert _search(auth_client, "cinnamon", category="spreadsheets") == []


def test_office_documents_and_pdfs_are_extracted_and_indexed(auth_client, clam):
    tag = uid()
    files = [(f"memo-{tag}.docx", docx_bytes("Confidential memo about the zeppelin acquisition.")),
             (f"budget-{tag}.xlsx", xlsx_bytes([["item", "cost"], ["flamingo feed", 42]])),
             (f"deck-{tag}.pptx", pptx_bytes("Quokka strategy", "Expand the quokka sanctuary")),
             (f"scan-{tag}.pdf", pdf_bytes("Narwhal tusk inventory"))]
    body = upload(auth_client, files).json()
    assert body["rejected"] == [], body["rejected"]
    drain_jobs()
    for word, name in [("zeppelin acquisition", f"memo-{tag}.docx"), ("flamingo feed", f"budget-{tag}.xlsx"),
                       ("quokka sanctuary", f"deck-{tag}.pptx"), ("narwhal tusk", f"scan-{tag}.pdf")]:
        assert _search(auth_client, word)[0]["name"] == name, word
    ids = {f["name"]: f["id"] for f in body["files"]}
    preview = auth_client.get(f"/api/files/{ids[f'memo-{tag}.docx']}/text", headers=api_headers(auth_client)).json()
    assert preview["extracted"] is True and "zeppelin" in preview["text"] and preview["editable"] is False


def test_changed_file_is_reindexed(auth_client, clam):
    tag = uid()
    old_word, new_word = f"bravo{tag}", f"delta{tag}"
    f = upload(auth_client, [(f"words-{tag}.txt", f"alpha {old_word} gamma".encode())]).json()["files"][0]
    drain_jobs()
    assert _search(auth_client, old_word)[0]["id"] == f["id"]

    async def change():
        async with get_sessionmaker()() as db:
            row = await db.get(file_ops.WorkspaceFile, f["id"])
            await file_ops.save_file(db, row, f"charlie {new_word}".encode(), done=True, author="ai")

    run(change())
    assert run(get_row(f["id"])).indexed is False
    drain_jobs()
    assert _search(auth_client, new_word)[0]["id"] == f["id"]
    assert all(i["id"] != f["id"] for i in _search(auth_client, old_word))


def test_chunking_overlaps_and_respects_boundaries():
    text = " ".join(f"Sentence number {n} talks about topic {n % 7}." for n in range(400))
    chunks = file_index.chunk_text(text)
    assert len(chunks) > 5
    assert all(len(c) <= file_index.CHUNK_CHARS for c in chunks)
    assert all(c.endswith(".") for c in chunks[:-1])  # cut at sentence ends
    assert chunks[0][-60:].split(".")[-2] in chunks[1]  # consecutive chunks overlap
    assert file_index.chunk_text("") == []
    assert len(file_index.chunk_text("x" * 50_000)) <= file_index.MAX_CHUNKS_PER_FILE


def test_search_tool_returns_metadata_only(auth_client, clam):
    tag = uid()
    upload(auth_client, [(f"diary-{tag}.txt", f"secret{tag} thoughts about life".encode())])
    drain_jobs()
    res = run(call("files.search", ToolContext(), {"query": f"secret{tag}"}))
    assert res["ok"] and res["files"][0]["name"] == f"diary-{tag}.txt"
    assert "snippet" not in res["files"][0] and "content" not in res["files"][0]


def test_the_indexer_locks_the_file_row_before_its_chunks():
    """Stress run: trash (row, then chunks) and the indexer (chunks, then row) deadlocked on Postgres -> HTTP 500."""
    from sqlalchemy.dialects import postgresql

    from app.services.file_index import lock_file_row

    sql = str(lock_file_row(7).compile(dialect=postgresql.dialect()))
    assert "FROM workspace_files" in sql and sql.rstrip().endswith("FOR UPDATE")
