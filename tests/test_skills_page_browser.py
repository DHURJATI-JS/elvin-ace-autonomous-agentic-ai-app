"""The Skills page in a real browser (headless Chromium) against the test app on a free local port: a skill's README is
shown, regenerated and refreshed live; a skill is uploaded alone, as a package zip and as a folder; a second skill of
the same kind is refused and updates the first one instead; the export downloads a working zip. 0 console errors and 0
CSP violations. Skipped when Playwright's Chromium is not installed."""
# ruff: noqa: F811 - pytest fixtures are imported from tests/test_skills_support.py

from __future__ import annotations

import asyncio
import io
import shutil
import socket
import threading
import time
import zipfile
from collections.abc import Iterator
from typing import Any

import pytest

from app.skills.readme import ROUTING, SECTIONS
from tests.conftest import ADMIN_PASS, ADMIN_USER
from tests.test_skill_duplicates import REWORDED
from tests.test_skill_readmes import PROSE
from tests.test_skills_support import (  # noqa: F401  (fixtures)
    BUILTIN_SRC,
    clamav,
    copy_builtin,
    manifest,
    skill_bytes,
    skills_dir,
)

CSP_PROBE = ("window.__csp = []; document.addEventListener('securitypolicyviolation', "
             "(e) => window.__csp.push(`${e.violatedDirective} ${e.blockedURI}`));")


class AppServer(threading.Thread):
    """The test app served by uvicorn in a thread, with its own event loop."""

    def __init__(self, app: Any) -> None:
        super().__init__(daemon=True)
        import uvicorn

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.loop = asyncio.new_event_loop()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.server.serve())

    def call(self, coro: Any, timeout: float = 60) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def run_jobs(self) -> int:
        """Run the queued jobs on the server's own loop, so their live events reach the page."""
        from sqlalchemy import select

        from app.db.session import get_sessionmaker
        from app.models.jobs import Job
        from app.services import queue

        async def drain() -> int:
            done = 0
            while True:
                async with get_sessionmaker()() as db:
                    job_id = (await db.execute(select(Job.id).where(Job.status == "queued").limit(1))).scalar()
                job = await queue._claim(job_id, "test-worker") if job_id else None
                if job is None:
                    return done
                await queue.run_job(job, "test-worker")
                done += 1

        return self.call(drain())


async def no_pending_approvals() -> None:
    """Approvals other test files left behind: every page opens their dialogs, on top of what is tested here."""
    from sqlalchemy import update

    from app.db.session import get_sessionmaker
    from app.models.approvals import Approval

    async with get_sessionmaker()() as db:
        await db.execute(update(Approval).where(Approval.status == "pending").values(status="expired"))
        await db.commit()


@pytest.fixture
def server(app, skills_dir, clamav, fake_llm) -> Iterator[AppServer]:
    copy_builtin(skills_dir, "memory-keeper")
    shutil.copytree(BUILTIN_SRC / "memory-keeper", skills_dir / "builtin" / "memory-keeper")
    from app.services.realtime import asgi_app
    from app.skills import loader

    srv = AppServer(asgi_app(app))  # with Socket.IO, as in production: the page gets live events
    srv.start()
    deadline = time.time() + 90
    while not srv.server.started and time.time() < deadline:
        time.sleep(0.05)
    assert srv.server.started, "the test server did not start"
    srv.call(loader.startup_sync())
    srv.call(no_pending_approvals())
    yield srv
    srv.server.should_exit = True
    srv.join(20)


@pytest.fixture
def page(server) -> Iterator[Any]:
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except sync_api.Error as exc:
            pytest.skip(f"Chromium is not installed: {str(exc)[:80]}")
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script(CSP_PROBE)
        problems: list[str] = []
        page.on("pageerror", lambda exc: problems.append(str(exc)[:300]))
        # the browser logs the refused upload (HTTP 422) itself: that one is expected
        page.on("console", lambda m: m.type == "error" and "422" not in m.text and problems.append(m.text[:300]))
        page.goto(f"{server.base}/auth/login", wait_until="domcontentloaded")
        page.fill("input[name=username]", ADMIN_USER)
        page.fill("input[name=password]", ADMIN_PASS)
        page.press("input[name=password]", "Enter")
        page.wait_for_url(lambda url: "/auth/login" not in url, wait_until="domcontentloaded")
        if "/legal" in page.url:
            page.get_by_text("I understand and accept").click()
            page.wait_for_url(lambda url: "/legal" not in url, wait_until="domcontentloaded")
        page.goto(f"{server.base}/skills", wait_until="domcontentloaded")
        try:
            page.wait_for_selector("#skills-list article", timeout=15000)
        except sync_api.TimeoutError:
            pytest.fail(f"no skill on {page.url}: {page.inner_text('body')[:600]} | {problems}")
        yield page
        csp = page.evaluate("window.__csp || []")
        browser.close()
        assert not csp, csp
        assert not problems, problems


def _card(page: Any, title: str) -> Any:
    return page.locator("#skills-list article", has=page.locator("h4", has_text=title))


def _dialog(page: Any) -> Any:
    return page.locator(".dialog").last


def _close(page: Any) -> None:
    _dialog(page).get_by_role("button", name="Close", exact=True).click()
    page.wait_for_selector(".dialog", state="detached")


def test_readme_upload_regenerate_export_and_duplicates(page, server, skills_dir, fake_llm, tmp_path):
    # the README of a built-in skill: rendered, and not offered for rewriting
    _card(page, "Memory keeper").get_by_role("button", name="README").click()
    tab = _dialog(page).locator("[role=tabpanel]:not(.hidden)")
    tab.locator("h1", has_text="Memory keeper").wait_for()
    assert tab.locator("h2").all_inner_texts() == [*SECTIONS, ROUTING]
    assert tab.locator("table td code").count() >= 1 and tab.get_by_text("written by its author").is_visible()
    assert tab.locator("p br, li br").count() == 0  # the file is hard-wrapped, the page is not
    assert _dialog(page).get_by_role("button", name="Regenerate README").count() == 0
    _close(page)

    # a skill uploaded without a README gets one, marked as generated
    skill = tmp_path / "topic-brief.md"
    skill.write_bytes(skill_bytes())
    page.set_input_files("#skill-file", [str(skill)])
    _dialog(page).get_by_text("Skill installed: Topic brief").wait_for(timeout=15000)
    _dialog(page).get_by_role("button", name="OK").click()
    card = _card(page, "Topic brief")
    card.wait_for()
    card.get_by_role("button", name="README").click()
    _dialog(page).get_by_text("generated from the skill file", exact=True).wait_for()

    # "Regenerate README": the open dialog refreshes itself when the job is done
    fake_llm.json_reply = PROSE
    _dialog(page).get_by_role("button", name="Regenerate README").click()
    page.get_by_text("Testing the skill and writing its README").wait_for()
    assert server.run_jobs() >= 1
    _dialog(page).get_by_text("generated · wording by the AI").wait_for(timeout=10000)
    assert PROSE["what_it_does"] in _dialog(page).inner_text()
    _close(page)

    # the same kind of skill again: refused, and offered as an update
    twin = tmp_path / "quick-overview.md"
    twin.write_bytes(skill_bytes(manifest(**REWORDED)))
    page.set_input_files("#skill-file", [str(twin)])
    _dialog(page).get_by_text("You already have a skill like this").wait_for(timeout=15000)
    _dialog(page).get_by_role("button", name="Update “Topic brief” instead").click()
    _dialog(page).get_by_text("Skill installed: Quick overview").wait_for(timeout=15000)
    _dialog(page).get_by_role("button", name="OK").click()
    assert sorted(p.name for p in (skills_dir / "custom").glob("*.md")) == ["topic-brief.md"]

    # export: what is in it, a link to the guide, and the download
    card = _card(page, "Quick overview")
    card.wait_for()
    card.get_by_role("button", name="Export…").click()
    _dialog(page).get_by_text("skill.json", exact=True).wait_for()
    assert _dialog(page).get_by_role("link", name="How to publish it").get_attribute("href").startswith("/help/")
    with page.expect_download() as got:
        _dialog(page).get_by_role("link", name="Download the zip").click()
    assert got.value.suggested_filename == "topic-brief-1.0.1.zip"
    package = tmp_path / got.value.suggested_filename
    got.value.save_as(package)
    _close(page)
    with zipfile.ZipFile(io.BytesIO(package.read_bytes())) as zf:
        zf.extractall(tmp_path / "folder")
    assert (tmp_path / "folder" / "topic-brief" / "skill.json").is_file()

    # ... which installs elsewhere, as a zip and as a folder
    from app.skills import loader

    for selector, chosen in (("#skill-file", package), ("#skill-folder", tmp_path / "folder" / "topic-brief")):
        server.call(loader.delete_custom("topic-brief"))
        page.wait_for_function("() => document.querySelectorAll('#skills-list article').length === 1", timeout=10000)
        page.set_input_files(selector, str(chosen))
        _dialog(page).get_by_text("Skill installed: Quick overview").wait_for(timeout=15000)
        assert _dialog(page).get_by_text("Files match the package manifest").is_visible()
        _dialog(page).get_by_role("button", name="OK").click()
        _card(page, "Quick overview").wait_for()
