"""Media limits in minutes from this device's capabilities: the safe formula evaluator (an ast whitelist, never eval),
the MediaLimits singleton (formulas from the environment, a broken one falls back to the default with a warning),
and where the limits are shown (API, Settings, the chat's attach hint)."""

from __future__ import annotations

import logging
import math

import pytest

from app.services.device_profile import MEDIA_FORMULAS, DeviceProfile, MediaLimits, media_limits, probe
from app.services.safe_formula import FormulaError, evaluate, evaluate_or
from tests.conftest import api_headers

PROFILE = DeviceProfile(ram_gb=32, vram_gb=8, cpu_cores=8, cpu_threads=16, disk_free_gb=100, gpu=1, vram_source="test")
VARS = PROFILE.variables()


@pytest.fixture
def fixed_limits(monkeypatch):
    """The media limits of a fixed device (32 GB RAM, 8 GB VRAM, 8 cores) with no MEDIA_* settings in the
    environment; the process-wide values are restored afterwards."""
    for name in MEDIA_FORMULAS:
        monkeypatch.delenv(name, raising=False)
    limits = media_limits()
    saved = (limits.profile, limits.values, limits.details)
    limits.compute(PROFILE)
    yield limits
    limits.profile, limits.values, limits.details = saved


# ------------------------------------------------------------------------------------------------ evaluator
@pytest.mark.parametrize(("formula", "expected"), [
    ("clamp(vram_gb * 2 + ram_gb * 0.25, 2, 60)", 24.0),
    ("clamp(ram_gb * 2 + cpu_cores, 5, 180)", 72.0),
    ("min(ram_gb, vram_gb, 4)", 4.0),
    ("max(1, 2.5)", 2.5),
    ("round(10 / 3, 2)", 3.33),
    ("round(2.6)", 3.0),
    ("floor(7.9) + ceil(0.1)", 8.0),
    ("2 ** 10", 1024.0),
    ("7 // 2 + 7 % 4", 6.0),
    ("-(cpu_threads - 20)", 4.0),
    ("gpu * 30 + (1 - gpu) * 5", 30.0),
    ("disk_free_gb / 10", 10.0),
    ("20", 20.0),
    ('"clamp(vram_gb, 1, 4)"', 4.0),  # quotes from .env are stripped
    ("  12.5 ", 12.5),
])
def test_valid_formulas(formula, expected):
    assert math.isclose(evaluate(formula, VARS), expected)


def test_a_plain_number_is_a_formula_too():
    assert evaluate(15, VARS) == 15.0 and evaluate(2.5) == 2.5


@pytest.mark.parametrize("formula", [
    "__import__('os').system('echo hi')",  # unknown function / call
    "__import__",  # unknown name
    "open('x')",
    "eval('1')",
    "ram_gb.real",  # attribute access
    "(1).__class__",
    "().__class__.__bases__",
    "lambda: 1",
    "(lambda: 1)()",
    "[1, 2][0]",  # subscript / list
    "{1: 2}",
    "[x for x in (1, 2)]",
    "2 ** 1000",  # huge exponent
    "9 ** 9 ** 9",
    "10 ** 64",  # too large a value
    "1e300 * 1e300",
    "1000000000000000",
    "'text'",  # strings, booleans, complex numbers
    "True + 1",
    "1j",
    "1 / 0",
    "5 % 0",
    "min(1)",  # wrong argument counts / forms
    "clamp(1, 2)",
    "clamp(5, 10, 1)",
    "round(1.5, 9)",
    "min(*(1, 2))",
    "max(a=1, b=2)",
    "ram_gb if gpu else 1",  # conditional expressions
    "ram_gb > 4",  # comparisons
    "ram_gb and 4",
    "x = 1",  # statements
    "import os",
    "unknown_var * 2",
    "",
    "   ",
    "1 +",
    "1" + " + 1" * 200,  # too long
])
def test_formulas_outside_the_whitelist_are_refused(formula):
    with pytest.raises(FormulaError):
        evaluate(formula, VARS)


def test_a_broken_formula_falls_back_to_the_default():
    assert evaluate_or("ram_gb.real", "clamp(ram_gb, 1, 10)", VARS)[:2] == (10.0, "clamp(ram_gb, 1, 10)")
    assert "Attribute" in evaluate_or("ram_gb.real", "1", VARS)[2]
    assert evaluate_or(None, "2 + 2", VARS) == (4.0, "2 + 2", "")
    assert evaluate_or("vram_gb", "1", VARS) == (8.0, "vram_gb", "")


# ------------------------------------------------------------------------------------------------ device limits
def test_the_device_probe_reads_real_numbers():
    profile = probe()
    assert profile.ram_gb > 0 and profile.cpu_threads >= profile.cpu_cores >= 1 and profile.disk_free_gb >= 0
    assert profile.gpu == (1 if profile.vram_gb > 0 else 0) and profile.vram_source
    assert set(profile.variables()) == {"ram_gb", "vram_gb", "cpu_cores", "cpu_threads", "disk_free_gb", "gpu"}


def test_media_limits_is_one_instance_with_the_default_formulas(fixed_limits):
    assert MediaLimits() is MediaLimits() is fixed_limits
    assert fixed_limits.values == {"MEDIA_VIDEO_MAX_MINUTES": 24.0, "MEDIA_AUDIO_MAX_MINUTES": 72.0,
                                   "MEDIA_VIDEO_MAX_FRAMES": 16.0, "MEDIA_FRAME_EVERY_S": 10.0,
                                   "MEDIA_VISION_BATCH": 2.0}
    video = fixed_limits.details["MEDIA_VIDEO_MAX_MINUTES"]
    assert video["formula"] == MEDIA_FORMULAS["MEDIA_VIDEO_MAX_MINUTES"][0] and video["configured"] is None
    assert video["unit"] == "minutes" and video["error"] is None


def test_formulas_and_numbers_from_the_environment(fixed_limits, monkeypatch, caplog):
    monkeypatch.setenv("MEDIA_VIDEO_MAX_MINUTES", '"clamp(vram_gb * 3, 1, 20)"')
    monkeypatch.setenv("MEDIA_AUDIO_MAX_MINUTES", "45")
    monkeypatch.setenv("MEDIA_VIDEO_MAX_FRAMES", "__import__('os').getcwd()")
    monkeypatch.setenv("MEDIA_VISION_BATCH", "-3")
    with caplog.at_level(logging.WARNING, logger="app.services.device_profile"):
        values = fixed_limits.compute(PROFILE)
    assert values["MEDIA_VIDEO_MAX_MINUTES"] == 20.0 and values["MEDIA_AUDIO_MAX_MINUTES"] == 45.0
    assert values["MEDIA_VIDEO_MAX_FRAMES"] == 16.0  # the broken formula: the default, with a warning
    assert "MEDIA_VIDEO_MAX_FRAMES" in caplog.text and "using the default" in caplog.text
    assert fixed_limits.details["MEDIA_VIDEO_MAX_FRAMES"]["error"]
    assert values["MEDIA_VISION_BATCH"] == 1.0  # never below the minimum


def test_the_limits_api_and_settings_show_the_device_limits(auth_client, fixed_limits):
    r = auth_client.get("/api/media-understanding/limits", headers=api_headers(auth_client))
    assert r.status_code == 200
    data = r.json()
    assert data["video_max_minutes"] == 24.0 and data["audio_max_minutes"] == 72.0
    assert data["device"]["vram_gb"] == 8 and data["limits"]["MEDIA_VIDEO_MAX_MINUTES"]["formula"].startswith("clamp(")
    assert data["decoder"]["available"] is True and "available" in data["speech_to_text"]
    limits = auth_client.get("/api/settings", headers=api_headers(auth_client)).json()["limits"]
    assert limits["media_video_max_minutes"] == 24.0 and limits["media_audio_max_minutes"] == 72.0
    assert limits["chats_total"] > 0
    page = auth_client.get("/chat", headers={"accept": "text/html"}).text
    assert "videos up to 24 min" in page and "audio up to 72 min" in page


def test_the_limits_api_needs_a_login(client):
    r = client.get("/api/media-understanding/limits", headers={"accept": "application/json"})
    assert r.status_code == 401
