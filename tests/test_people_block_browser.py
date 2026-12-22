"""The site's own Block in the real browser engine, on a local page laid out like WhatsApp Web (two "Menu" buttons,
"Report" next to "Block", a "Block <name>?" dialog). Loopback only: no real site is ever opened."""

# ruff: noqa: E501 - fixture HTML
from __future__ import annotations

import threading
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sqlalchemy import func, select

from app.db.session import get_sessionmaker
from app.models.approvals import Approval
from app.models.jobs import Job
from app.services.browser import netguard
from app.services.browser.runtime import get_runtime
from app.skills.handlers import social_block, social_guard
from app.skills.tools import ToolContext

PAGE = """<!doctype html><html><head><title>WhatsApp</title><style>
body{margin:0;font:16px Arial;display:flex;height:700px} #left{width:360px;border-right:1px solid #ccc;padding:8px}
#right{flex:1;padding:8px;position:relative} .row{display:block;width:100%;text-align:left;padding:10px;margin:4px 0;border:0;background:#eee}
#menu,#ask{display:none;position:absolute;background:#fff;border:1px solid #999;padding:8px}
#menu{right:8px;top:48px} #ask{left:160px;top:240px;width:320px} .item{display:block;margin:8px;padding:6px 12px}
</style></head><body>
<div id="left"><div>Chats <button aria-label="Menu" title="Menu" onclick="document.title='left menu'">&#8942;</button></div>
<input id="q" aria-label="Search or start a new chat" placeholder="Search or start a new chat" style="width:320px;height:32px">
<div id="rows"></div></div>
<div id="right" hidden><div style="display:flex;justify-content:space-between"><h3 id="who"></h3>
<button aria-label="Menu" title="Menu" onclick="show('menu')">&#8942;</button></div>
<div id="menu" role="menu"><button class="item" role="menuitem">Contact info</button>
<button class="item" role="menuitem" onclick="document.title='reported'">Report</button>
<button class="item" role="menuitem" onclick="ask()">Block</button></div>
<p>hello there</p><p id="foot">Type a message</p>
<div id="ask" role="dialog"><p id="question"></p><p>Blocked contacts cannot call you or send you messages.</p>
<button class="item" onclick="hide('ask')">Cancel</button><button class="item" onclick="block()">Block</button></div></div>
<script>
const chats = __CHATS__; let open = '';
const show = (id) => document.getElementById(id).style.display = 'block';
const hide = (id) => document.getElementById(id).style.display = 'none';
function rows(){ const q = document.getElementById('q').value.toLowerCase();
  document.getElementById('rows').replaceChildren(...chats.filter(c => c.toLowerCase().includes(q)).map(c => {
    const b = document.createElement('button'); b.className = 'row'; b.textContent = c + ' 10:42 hello there';
    b.onclick = () => { open = c; document.getElementById('who').textContent = c; document.getElementById('right').hidden = false; };
    return b; })); }
function ask(){ hide('menu'); document.getElementById('question').textContent = 'Block ' + (__ASKS__ || open) + '?'; show('ask'); }
function block(){ hide('ask'); document.getElementById('foot').textContent = 'You blocked this contact. Tap to unblock.'; document.title = 'blocked ' + open; }
document.getElementById('q').addEventListener('input', rows); rows();
</script></body></html>"""
PROFILE = """<!doctype html><html><head><title>Instagram</title></head><body style="font:16px Arial">
<h2>__HANDLE__</h2><button aria-label="Options" onclick="document.getElementById('m').style.display='block'">...</button>
<div id="m" style="display:none"><button style="display:block;margin:10px">Report</button>
<button style="display:block;margin:10px" onclick="document.getElementById('d').style.display='block';document.getElementById('m').style.display='none'">Block</button></div>
<div id="d" role="dialog" style="display:none"><p>Block __ASKS__?</p><p>They won't be able to find your profile.</p>
<button style="margin:10px">Cancel</button><button style="margin:10px" onclick="document.title='blocked';document.body.innerHTML='<h2>__HANDLE__</h2><button>Unblock</button>'">Block</button></div>
</body></html>"""
LOGIN = "<html><head><title>WhatsApp</title></head><body><h1>Use WhatsApp on your computer</h1><p>Scan the QR code to log in</p></body></html>"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        page = {"/": PAGE.replace("__CHATS__", '["Crypto Queen","Crypto King"]').replace("__ASKS__", "''"),
                "/other-person": PAGE.replace("__CHATS__", '["Crypto King"]').replace("__ASKS__", "'Grandma'"),
                "/login": LOGIN,
                "/ig/crypto_king/": PROFILE.replace("__HANDLE__", "crypto_king").replace("__ASKS__", "crypto_king"),
                "/ig/crypto_queen/": PROFILE.replace("__HANDLE__", "crypto_queen").replace("__ASKS__", "crypto_king"),
                "/ig/nobody/": "<html><body><h1>Instagram</h1><button>Log in</button><button>Sign up</button></body></html>",
                }.get(self.path, "")
        body = page.encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    with netguard.allow_loopback_for_tests(port):
        yield f"http://127.0.0.1:{port}"
    server.shutdown()


@pytest.fixture
async def ctx(site, monkeypatch):
    """A social.block job whose approved dialog covers pressing Block (as queued by guard.block)."""
    from app.db.init_db import create_all

    await create_all()
    async with get_sessionmaker()() as db:
        appr = Approval(kind="guard.block", title="Block this sender?", status="executed", payload={"items": []})
        db.add(appr)
        await db.flush()
        job = Job(id=f"job-{uuid.uuid4().hex[:12]}", kind="social.block", payload={"approval_id": appr.id})
        db.add(job)
        await db.commit()
    runtime = get_runtime()
    monkeypatch.setattr(social_block, "WAIT_S", 0.3)
    yield ToolContext(job_id=job.id, skill="social-guard")
    for tab_id in list(runtime.tabs):
        await runtime.close_tab(tab_id)
    await runtime.drain_hooks()


async def _asked() -> int:
    async with get_sessionmaker()() as db:
        n = (await db.execute(select(func.count()).select_from(Approval).where(Approval.kind == "browser.click"))).scalar()
        await db.commit()
        return int(n or 0)


async def test_the_real_engine_blocks_exactly_the_right_chat(site, ctx, monkeypatch):
    monkeypatch.setitem(social_guard.PLATFORMS["whatsapp"], "url", f"{site}/")
    before = await _asked()
    out = await social_block.block_on_site("whatsapp", "Crypto King", ctx)
    assert out["ok"] is True and out["status"] == "blocked", out
    tab = get_runtime().get_tab(get_runtime().ai_tab_id)
    assert tab.title == "blocked Crypto King"  # not "Crypto Queen", not "reported", not the left menu
    assert await _asked() == before  # the approved dialog covered the click: no second question


async def test_the_real_engine_cancels_when_the_dialog_names_someone_else(site, ctx, monkeypatch):
    monkeypatch.setitem(social_guard.PLATFORMS["whatsapp"], "url", f"{site}/other-person")
    out = await social_block.block_on_site("whatsapp", "Crypto King", ctx)
    assert out["ok"] is False and out["status"] == "wrong_person" and "Grandma" in out["error"], out
    tab = get_runtime().get_tab(get_runtime().ai_tab_id)
    assert not tab.title.startswith("blocked")


async def test_a_profile_is_opened_by_its_address_and_the_dialog_must_name_it(site, ctx, monkeypatch):
    local = replace(social_block.SITES["instagram"], url=site + "/ig/{handle}/")
    monkeypatch.setitem(social_block.SITES, "instagram", local)
    out = await social_block.block_on_site("instagram", "@crypto_king", ctx)
    assert out["ok"] is True, out
    assert get_runtime().get_tab(get_runtime().ai_tab_id).title == "blocked"
    other = await social_block.block_on_site("instagram", "crypto_queen", ctx)  # its dialog names crypto_king
    assert other["status"] == "wrong_person", other
    logged_out = await social_block.block_on_site("instagram", "nobody", ctx)
    assert logged_out["status"] == "needs_login", logged_out


async def test_the_real_engine_says_when_you_are_not_logged_in(site, ctx, monkeypatch):
    monkeypatch.setitem(social_guard.PLATFORMS["whatsapp"], "url", f"{site}/login")
    out = await social_block.block_on_site("whatsapp", "Crypto King", ctx)
    assert out["status"] == "needs_login" and "Log in there yourself" in out["error"] and out["by_hand"]
