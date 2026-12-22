"""Folders attached in the chat as ONE unit: uploaded as one tree (several requests, one batch), virus-scanned file by
file, kept together outside the category folders, capped per folder, sent with the message as {batch, file_ids}
however many files they hold (no 20-attachment limit), and granted to the chat through that message."""
# ruff: noqa: F811  (pytest fixtures imported from tests/test_files_support.py are injected by name)

from __future__ import annotations

import uuid

from app.core.limits import LIMITS
from app.services import file_ops
from app.services import workspace as ws
from tests.conftest import api_headers, drain_jobs
from tests.test_files_support import MALWARE_MARK, _integrity_safety_net, clam, png_bytes, run  # noqa: F401


def nested_folder(name: str, count: int = 30) -> dict[str, bytes]:
    """A project-style folder of ``count`` files (at least 8): two README.md, sub-folders several levels deep, mixed
    types."""
    files = {
        f"{name}/README.md": b"# Demo\n",
        f"{name}/docs/README.md": b"# Docs\n",
        f"{name}/src/main.py": b"print('main')\n",
        f"{name}/src/utils/__init__.py": b"",
        f"{name}/src/utils/helpers.py": b"def helper():\n    return 1\n",
        f"{name}/assets/logo.png": png_bytes(),
        f"{name}/data/table.csv": b"a,b\n1,2\n",
        f"{name}/package.json": b'{"name": "demo"}\n',
    }
    n = 0
    while len(files) < count:
        files[f"{name}/src/pkg{n % 3}/mod_{n}.py"] = f"VALUE = {n}\n".encode()
        n += 1
    return files


def attach(client, files: dict[str, bytes], batch: str, **form):
    data = {"batch": batch, **{k: str(v) for k, v in form.items() if v is not None}}
    parts = [("files", (path, content, "application/octet-stream")) for path, content in files.items()]
    return client.post("/api/chats/attach-folder", files=parts, data=data, headers=api_headers(client))


def attach_in_parts(client, files: dict[str, bytes], batch: str, size: int = 16, **form) -> list[dict]:
    items = list(files.items())
    bodies = []
    for start in range(0, len(items), size):
        r = attach(client, dict(items[start:start + size]), batch, **form)
        assert r.status_code == 200, r.text
        bodies.append(r.json())
    return bodies


def new_chat(client, **body) -> int:
    return client.post("/api/chats", json={"title": "folder", **body}, headers=api_headers(client)).json()["id"]


def batch_id() -> str:
    return "b" + uuid.uuid4().hex[:20]


def test_folder_is_uploaded_as_one_tree_in_several_requests(auth_client, clam):
    name = f"tree-{uuid.uuid4().hex[:6]}"
    files = nested_folder(name)
    batch = batch_id()
    bodies = attach_in_parts(auth_client, files, batch)  # 16 + 14 files, the same batch
    saved = [f for b in bodies for f in b["files"]]
    assert len(saved) == 30 and all(b["rejected"] == [] for b in bodies)
    assert clam.scans == 30  # every file virus-scanned
    root = f"projects/{file_ops.CHAT_FOLDERS_SLUG}/{name}"
    assert {b["folders"][0]["path"] for b in bodies} == {root}  # the 2nd request found the 1st one's folder
    by_rel = {f["rel_path"]: f["path"] for f in saved}
    for rel in files:
        assert by_rel[rel] == f"{root}/{rel.split('/', 1)[1]}"  # never split into images/, code/, documents/...
        assert ws.resolve(by_rel[rel]).is_file()
    assert by_rel[f"{name}/README.md"] != by_rel[f"{name}/docs/README.md"]
    listed = auth_client.get("/api/projects?limit=100", headers=api_headers(auth_client)).json()["items"]
    project = next(p for p in listed if p["slug"] == file_ops.CHAT_FOLDERS_SLUG)
    assert project["name"] == file_ops.CHAT_FOLDERS_NAME
    # another upload of a folder with the same name gets its own folder
    other = attach(auth_client, {f"{name}/README.md": b"# other\n"}, batch_id()).json()
    assert other["files"][0]["path"] == f"{root} (2)/README.md"


def test_folder_in_a_project_chat_stays_in_the_project(auth_client):
    h = api_headers(auth_client)
    project = auth_client.post("/api/projects", json={"name": f"Repo {uuid.uuid4().hex[:6]}"}, headers=h).json()
    cid = new_chat(auth_client, project_id=project["id"])
    name = f"site-{uuid.uuid4().hex[:6]}"
    body = attach(auth_client, nested_folder(name, 10), batch_id(), chat_id=cid).json()
    assert {f["path"].split("/", 3)[2] for f in body["files"]} == {name}
    assert all(f["path"].startswith(f"projects/{project['slug']}/{name}/") for f in body["files"])


def test_infected_file_inside_a_folder_is_refused_alone(auth_client, clam):
    name = f"virus-{uuid.uuid4().hex[:6]}"
    files = nested_folder(name, 8)
    files[f"{name}/src/evil.py"] = b"x = 1  # " + MALWARE_MARK
    body = attach(auth_client, files, batch_id()).json()
    assert len(body["files"]) == 8 and clam.scans == 9
    [refused] = body["rejected"]
    assert refused["name"].endswith("evil.py") and "Malware detected" in refused["reason"]


def test_folder_caps_apply_over_the_whole_batch(auth_client, monkeypatch):
    monkeypatch.setitem(LIMITS, "attached_folder_files", 5)
    name = f"capped-{uuid.uuid4().hex[:6]}"
    batch = batch_id()
    first = attach(auth_client, dict(list(nested_folder(name, 8).items())[:4]), batch).json()
    second = attach(auth_client, dict(list(nested_folder(name, 8).items())[4:]), batch).json()
    assert len(first["files"]) == 4 and len(second["files"]) == 1
    assert len(second["rejected"]) == 3 and "at most 5 files" in second["rejected"][0]["reason"]
    monkeypatch.setitem(LIMITS, "attached_folder_files", 1000)
    monkeypatch.setitem(LIMITS, "attached_folder_mb", 0)
    heavy = {path: data for path, data in nested_folder(f"heavy-{uuid.uuid4().hex[:6]}").items() if data}
    body = attach(auth_client, heavy, batch_id()).json()
    assert body["files"] == [] and len(body["rejected"]) == len(heavy) and "MB" in body["rejected"][0]["reason"]


def test_the_batch_id_is_required_and_checked(auth_client):
    r = attach(auth_client, {"x/a.txt": b"a"}, "no")
    assert r.status_code == 422


def test_a_30_file_folder_is_sent_as_one_unit(auth_client, fake_llm):
    name = f"unit-{uuid.uuid4().hex[:6]}"
    batch = batch_id()
    saved = [f for b in attach_in_parts(auth_client, nested_folder(name), batch) for f in b["files"]]
    ids = [f["id"] for f in saved]
    cid = new_chat(auth_client)
    h = api_headers(auth_client)
    # 30 loose attachments are refused (max 20 per message) ...
    loose = auth_client.post(f"/api/chats/{cid}/messages", json={"content": "loose", "attachments": ids}, headers=h)
    assert loose.status_code == 422
    # ... the folder as ONE unit is fine
    r = auth_client.post(f"/api/chats/{cid}/messages", headers=api_headers(auth_client),
                         json={"content": "upload this folder as a github repo",
                               "folders": [{"batch": batch, "file_ids": ids}]})
    assert r.status_code == 200, r.text
    meta = r.json()["user_message"]["meta"]
    [unit] = meta["folders"]
    assert unit["name"] == name and unit["files"] == 30 and unit["file_ids"] == ids
    assert unit["path"] == f"projects/{file_ops.CHAT_FOLDERS_SLUG}/{name}"
    assert unit["bytes"] == sum(f["size"] for f in saved)
    assert "attachments" not in meta  # the folder does not count against the per-message attachments

    async def granted(file_id: int) -> bool:
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as db:
            return await file_ops.is_granted(db, cid, file_id)

    assert run(granted(ids[-1]))  # the message that carries the folder is the grant
    drain_jobs()


def test_folder_refs_are_checked(auth_client):
    name = f"refs-{uuid.uuid4().hex[:6]}"
    batch = batch_id()
    ids = [f["id"] for f in attach(auth_client, nested_folder(name, 3), batch).json()["files"]]
    cid = new_chat(auth_client)

    def send(folders):
        return auth_client.post(f"/api/chats/{cid}/messages", headers=api_headers(auth_client),
                                json={"content": f"folder {uuid.uuid4().hex[:6]}", "folders": folders})

    assert send([{"batch": batch_id(), "file_ids": ids}]).status_code == 422  # not that upload's files
    assert send([{"batch": batch, "file_ids": [*ids, 99_999_999]}]).status_code == 422  # unknown file
    assert send([{"batch": batch, "file_ids": []}]).status_code == 422
    assert send([{"batch": "../x", "file_ids": ids}]).status_code == 422
    too_many = [{"batch": batch, "file_ids": ids}] * (LIMITS["attached_folders_per_message"] + 1)
    assert send(too_many).status_code == 422
