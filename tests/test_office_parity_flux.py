"""FLUX candidates (NEURONYX: "up to 4 candidates, painted one after another and shown as they arrive; pick one"):
POST /api/office/background with ``count`` paints them through the media images service's public render_images (one
picture per call), pushes each to the editor as it is stored (``office.flux.candidate``), keeps going when one fails
and refuses cleanly when FLUX is unavailable. The single-picture path without ``count`` is unchanged."""

from __future__ import annotations

import io

import pytest

from app.services.office import flux
from tests.conftest import api_headers, drain_jobs


@pytest.fixture
def office(auth_client):
    from app.core.access import INTEGRITY

    INTEGRITY["blocked"] = False
    yield auth_client
    INTEGRITY["blocked"] = False


def png_bytes(size=(64, 36), color=(200, 60, 30)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def job(client, job_id: str) -> dict:
    return client.get(f"/api/jobs/{job_id}", headers=api_headers(client)).json()


@pytest.fixture
def media_flux(monkeypatch):
    """FLUX on, the media service's render_images replaced by a painter that stores a real PNG; events recorded."""
    from app.services import realtime
    from app.services.media import common as media_common
    from app.services.media import images as media_images

    calls: list[dict] = []
    events: list[tuple[str, dict]] = []
    fail_on: set[int] = set()

    async def render_images(prompt, *, reporter, count=1, aspect=None, purpose=None, title=None, **kwargs):
        from app.db.session import get_sessionmaker
        from app.services.office import store

        n = len(calls)
        calls.append({"prompt": prompt, "count": count, "aspect": aspect, "purpose": purpose, "title": title,
                      "negative": kwargs.get("negative_prompt"), "tags": kwargs.get("tags")})
        reporter.check_cancel()
        await reporter.progress(0.5, "painting")
        if n in fail_on:
            raise media_common.MediaError("the runtime hiccuped")
        size = (32, 18) if aspect == "slide" else (24, 32)
        async with get_sessionmaker()() as db:
            wf = await store.store_binary(db, folder="images", name=f"cand-{n}.png",
                                          data=png_bytes(size, (n * 40, 90, 120)), mime="image/png",
                                          origin="generated", dedupe=False)
            fid = wf.id
        return {"ok": True, "file_ids": [fid], "size": list(size), "items": [], "errors": []}

    async def emit_user(user_id, event, data):
        events.append((event, data))

    monkeypatch.setattr(flux, "status", lambda: {"available": True, "reason": "", "state": "running"})
    monkeypatch.setattr(media_images, "render_images", render_images)
    monkeypatch.setattr(realtime, "emit_user", emit_user)
    from app.services import queue

    monkeypatch.setattr(queue, "emit_user", emit_user)
    return {"calls": calls, "events": events, "fail_on": fail_on}


def test_four_candidates_are_painted_one_after_another_and_pushed_as_they_arrive(office, media_flux):
    h = api_headers(office)
    r = office.post("/api/office/background", json={"prompt": "misty forest at dawn", "aspect": "16:9",
                                                     "purpose": "background", "count": 4}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 4
    drain_jobs()
    j = job(office, r.json()["job_id"])
    assert j["status"] == "succeeded", j
    cands = j["result"]["candidates"]
    assert [c["index"] for c in cands] == [0, 1, 2, 3] and len({c["file_id"] for c in cands}) == 4
    assert all(c["url"] == f"/api/office/media/{c['file_id']}" and (c["width"], c["height"]) == (32, 18) for c in cands)
    assert j["result"]["file_id"] == cands[0]["file_id"]  # the first one for callers that expect one picture
    calls = media_flux["calls"]
    assert len(calls) == 4 and all(c["count"] == 1 for c in calls)  # one picture per call: shown as it arrives
    assert {c["purpose"] for c in calls} == {"slide"} and {c["aspect"] for c in calls} == {"slide"}
    assert calls[0]["negative"] == flux.NEGATIVE and "office" in calls[0]["tags"]
    pushed = [d for e, d in media_flux["events"] if e == "office.flux.candidate"]
    assert [d["index"] for d in pushed] == [0, 1, 2, 3] and all(d["job_id"] == r.json()["job_id"] for d in pushed)
    assert all(d["count"] == 4 for d in pushed)
    got = office.get(cands[2]["url"], headers=h)
    assert got.status_code == 200 and got.content.startswith(b"\x89PNG")


def test_page_backgrounds_and_pictures_use_fitting_shapes(office, media_flux):
    h = api_headers(office)
    for body in ({"prompt": "paper texture", "aspect": "a4", "purpose": "background", "count": 2},
                 {"prompt": "a robot reading", "aspect": "1:1", "purpose": "image", "count": 1}):
        r = office.post("/api/office/background", json=body, headers=h)
        assert r.status_code == 200, r.text
    drain_jobs()
    calls = media_flux["calls"][-3:]
    assert [(c["purpose"], c["aspect"]) for c in calls] == [("background", "portrait"), ("background", "portrait"),
                                                            ("document", "square")]


def test_a_failed_candidate_does_not_lose_the_others(office, media_flux):
    media_flux["fail_on"].add(1)
    r = office.post("/api/office/background", json={"prompt": "ocean waves", "count": 4}, headers=api_headers(office))
    drain_jobs()
    j = job(office, r.json()["job_id"])
    assert j["status"] == "succeeded"
    assert [c["index"] for c in j["result"]["candidates"]] == [0, 2, 3]
    assert j["result"]["errors"] == ["the runtime hiccuped"]


def test_candidates_refused_cleanly_when_flux_is_unavailable(office, monkeypatch):
    h = api_headers(office)
    r = office.post("/api/office/background", json={"prompt": "soft blue waves", "count": 4}, headers=h)
    assert r.status_code == 503 and "unavailable" in r.json()["detail"]  # the real FLUX is off in tests

    from app.services.media import common as media_common
    from app.services.media import images as media_images

    async def unavailable(*_a, **_k):
        raise media_common.MediaUnavailable("image", "the GPU runtime is stopped")

    monkeypatch.setattr(flux, "status", lambda: {"available": True, "reason": "", "state": "stopped"})
    monkeypatch.setattr(media_images, "render_images", unavailable)
    r = office.post("/api/office/background", json={"prompt": "soft blue waves", "count": 2}, headers=h)
    assert r.status_code == 200
    drain_jobs()
    j = job(office, r.json()["job_id"])
    assert j["status"] == "failed" and "FLUX" in j["error"] and "unavailable" in j["error"]


def test_candidate_count_is_validated(office, media_flux):
    h = api_headers(office)
    for bad in (0, 5, "four"):
        r = office.post("/api/office/background", json={"prompt": "soft blue waves", "count": bad}, headers=h)
        assert r.status_code == 422, (bad, r.text)
