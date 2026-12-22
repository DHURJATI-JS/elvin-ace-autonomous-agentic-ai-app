"""Live talk (/live) and immersive mode (/live/immersive): auth, strict-CSP-compatible markup, disclaimers, nav entry,
the page config (speech availability + the 5-second approval window), the Permissions-Policy that camera snapshots /
screenshots / the microphone need, and the same-origin static modules (VAD AudioWorklet, vendored three.js)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.core.config import get_settings
from tests.test_security_headers import LOGGED_IN_MARKER, assert_strict_csp_compatible

PAGES = ["/live", "/live/immersive"]
CONFIG_RE = re.compile(r"""data-config='([^']*)'""")
STATIC = get_settings().STATIC_DIR
LIVE_JS = [STATIC / "js" / "capture.js", STATIC / "js" / "pages" / "live.js", STATIC / "js" / "pages" / "immersive.js",
           *sorted((STATIC / "js" / "live").glob("*.js"))]


def page_config(html: str) -> dict:
    match = CONFIG_RE.search(html)
    assert match, "the page has no data-config"
    return json.loads(match.group(1).replace("&#39;", "'").replace("&amp;", "&"))


# ------------------------------------------------------------------------------ auth
@pytest.mark.parametrize("path", PAGES)
def test_anonymous_browsers_are_sent_to_the_login(client, path):
    response = client.get(path, headers={"accept": "text/html"}, follow_redirects=False)
    assert response.status_code in (302, 303, 307)
    assert "/auth/login" in response.headers["location"]


@pytest.mark.parametrize("path", PAGES)
def test_anonymous_api_clients_get_401(client, path):
    assert client.get(path, headers={"accept": "application/json"}, follow_redirects=False).status_code == 401


# ------------------------------------------------------------------------------ pages
@pytest.mark.parametrize("path", PAGES)
def test_pages_render_strict_csp_compatible(auth_client, path):
    response = auth_client.get(path)
    assert response.status_code == 200
    assert_strict_csp_compatible(response)  # every script nonce'd, no inline handlers / style attributes / js: URLs
    assert LOGGED_IN_MARKER in response.text


@pytest.mark.parametrize("path", PAGES)
def test_permissions_policy_allows_mic_camera_and_screen_capture_for_this_site_only(auth_client, path):
    policy = auth_client.get(path).headers["permissions-policy"]
    for feature in ("microphone=(self)", "camera=(self)", "display-capture=(self)"):
        assert feature in policy
    assert "geolocation=()" in policy and "payment=()" in policy


def test_live_page_has_its_disclaimer_controls_and_page_script(auth_client):
    html = auth_client.get("/live").text
    assert "Disclaimer: speech recognition and AI answers can be wrong" in html
    assert "never approve" in html  # the voice layer can only decline
    for element_id in ("live-start", "live-mute", "live-stop", "live-ptt", "live-mode", "live-duplex", "live-log",
                       "live-camera", "live-screenshot", "live-approval", "live-approval-accept",
                       "live-approval-decline"):
        assert f'id="{element_id}"' in html, element_id
    assert re.search(r'<script type="module" src="/static/js/pages/live\.js\?v=\w+" nonce="', html)


@pytest.mark.parametrize("path", PAGES)
def test_the_approval_claim_module_loads_in_head_before_the_shell(auth_client, path):
    """js/live/approvals.js must run before core/boot.js (its listener precedes the shell's) and be unversioned, so
    the page module's relative import is the very same module instance."""
    html = auth_client.get(path).text
    head, body = html.split("</head>", 1)
    assert '<script type="module" src="/static/js/live/approvals.js" nonce="' in head
    assert "/static/js/core/boot.js" in body


def test_immersive_page_has_its_disclaimer_and_xr_controls(auth_client):
    html = auth_client.get("/live/immersive").text
    assert "Disclaimer: in VR stay inside a clear, safe play area" in html
    for element_id in ("xr-host", "xr-enter-vr", "xr-enter-ar", "xr-voice", "xr-talk", "xr-ambient"):
        assert f'id="{element_id}"' in html, element_id
    # the XR buttons stay hidden until navigator.xr reports support (js/pages/immersive.js)
    for element_id in ("xr-enter-vr", "xr-enter-ar"):
        assert re.search(rf'class="[^"]*\bhidden\b[^"]*" id="{element_id}"', html), element_id


def test_nav_lists_live_talk_and_highlights_it_on_the_immersive_page(auth_client):
    chat = auth_client.get("/chat").text
    assert re.search(r'<a href="/live" class="nav-link\s*"', chat)
    immersive = auth_client.get("/live/immersive").text
    assert re.search(r'<a href="/live" class="nav-link is-active"', immersive)


# ------------------------------------------------------------------------------ config
def test_config_reports_missing_speech_engines_with_a_clear_message(auth_client):
    """The suite runs without the voice runtime and without Kokoro: the page says what it falls back to."""
    html = auth_client.get("/live").text
    config = page_config(html)
    assert config["action_wait_s"] == 5
    assert config["stt"]["available"] is False and config["stt"]["reason"]
    assert config["kokoro"]["configured"] is False
    assert "browser&#39;s speech recognition" in html or "browser's speech recognition" in html
    assert "replies are spoken with your browser" in html


def test_config_when_whisper_and_kokoro_are_available(auth_client, monkeypatch):
    from app.routers import live

    monkeypatch.setattr(live.common, "feature", lambda name: {"available": True, "reason": "", "state": "running",
                                                              "runtime": "voice"})
    monkeypatch.setenv("KOKORO_BASE_URL", "http://kokoro.test/v1")
    html = auth_client.get("/live").text
    config = page_config(html)
    assert config["stt"]["available"] is True and config["kokoro"]["configured"] is True
    assert "Whisper turbo is offline" not in html and "No server voice" not in html


def test_images_per_turn_matches_the_chat_api_limit():
    """Snapshots / screenshots ride in the chat's own images field: the live page must not allow more."""
    from app.routers.chat import SendBody
    from app.routers.live import IMAGES_PER_TURN

    limits = [m.max_length for m in SendBody.model_fields["images"].metadata if hasattr(m, "max_length")]
    assert limits == [IMAGES_PER_TURN]


# ------------------------------------------------------------------------------ static modules
def test_vad_worklet_is_served_same_origin_as_javascript(auth_client):
    response = auth_client.get("/static/js/live/vad-worklet.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert 'registerProcessor("elvin-vad"' in response.text
    assert response.headers["cross-origin-resource-policy"] == "same-origin"


@pytest.mark.parametrize("name", ["three.module.min.js", "three.core.min.js"])
def test_vendored_three_is_served_untouched(auth_client, name):
    """*.min.js files bypass the on-the-fly minifier (three.core.js was renamed for that; the import follows)."""
    response = auth_client.get(f"/static/vendor/three/{name}")
    assert response.status_code == 200
    assert response.content == (STATIC / "vendor" / "three" / name).read_bytes()


def test_three_module_imports_the_renamed_core_and_ships_its_licence():
    module = (STATIC / "vendor" / "three" / "three.module.min.js").read_text(encoding="utf-8")
    assert module.count('"./three.core.min.js"') == 2 and '"./three.core.js"' not in module
    assert "MIT License" in (STATIC / "vendor" / "three" / "LICENSE").read_text(encoding="utf-8")


@pytest.mark.parametrize("path", LIVE_JS, ids=lambda p: Path(p).name)
def test_live_scripts_follow_the_ui_and_csp_rules(path):
    """No alert/confirm/prompt (ui.js dialogs instead), no eval / new Function / innerHTML, no inline style strings."""
    source = Path(path).read_text(encoding="utf-8")
    assert not re.search(r"\b(alert|confirm|prompt)\s*\(", source)
    assert not re.search(r"\beval\s*\(|new Function\s*\(|\.innerHTML\b|\.outerHTML\b|insertAdjacentHTML", source)
    assert "setAttribute(\"style\"" not in source and "style: " not in source
