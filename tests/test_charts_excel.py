"""Spreadsheet analysis (excel-analyst): profiling of a generated xlsx / csv -> several charts + facts + AI summary
from facts only, LLM fallback, chat grants, uploads (magic bytes, extension), path safety, the skill handler."""

from __future__ import annotations

import asyncio
import io
import uuid
from datetime import date, timedelta

import numpy as np
import pytest

from tests.conftest import api_headers, drain_jobs


def make_xlsx() -> bytes:
    from openpyxl import Workbook

    rng = np.random.default_rng(4)
    wb = Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Monthly sales export"])  # a title row above the real header
    ws.append([])
    ws.append(["Order ID", "Date", "Region", "Product", "Units", "Revenue", "Notes"])
    regions = ["North", "South", "East", "West"]
    start = date(2025, 1, 1)
    for i in range(240):
        units = int(rng.integers(1, 20)) + i // 12
        revenue = round(units * 25.0 + float(rng.normal(0, 10)), 2)
        if i == 101:
            revenue = 99999.0  # outlier
        ws.append(
            [
                1000 + i,
                start + timedelta(days=i * 2),
                regions[i % 4],
                f"P{i % 3}",
                units,
                None if i % 25 == 0 else revenue,
                "rush order" if i % 7 == 0 else None,
            ]
        )
    other = wb.create_sheet("Notes")
    other.append(["just", "text"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def add_workspace_file(name: str, data: bytes) -> int:
    """Store a file exactly like an upload (files pipeline: journaled write + version), so the workspace stays
    consistent for the startup integrity check of later tests."""
    from app.db.session import get_sessionmaker
    from app.services.insights import files_io

    async def run():
        async with get_sessionmaker()() as db:
            purpose = "sheet" if files_io.ext_of(name) in files_io.SHEET_EXT else "drawing"
            wf = await files_io.save_upload(db, name, data, purpose)
            return wf.id

    return asyncio.run(run())


def test_profile_frame_finds_types_trends_and_outliers():
    import pandas as pd

    from app.services.insights.excel import build_charts, fix_frame, profile_frame, read_frames

    path_like = io.BytesIO(make_xlsx())
    frames = {k: fix_frame(v) for k, v in pd.read_excel(path_like, sheet_name=None).items()}
    df = frames["Sales"]
    assert list(df.columns)[:3] == ["Order ID", "Date", "Region"]  # header row found below the title
    facts = profile_frame(df, file_name="sales.xlsx", sheet="Sales", sheets=["Sales", "Notes"])
    types = {c["name"]: c["type"] for c in facts["column_profiles"]}
    assert types == {
        "Order ID": "id",
        "Date": "datetime",
        "Region": "category",
        "Product": "category",
        "Units": "numeric",
        "Revenue": "numeric",
        "Notes": "category",
    }
    revenue = next(c for c in facts["column_profiles"] if c["name"] == "Revenue")
    assert revenue["missing"] == 10 and revenue["outliers"] >= 1 and 99999.0 in revenue["outlier_examples"]
    assert facts["main_measure"] == "Revenue"
    trend = next(t for t in facts["trends"] if t["measure"] == "Revenue")
    assert trend["agg"] == "sum" and trend["by"] == "month" and trend["periods"] >= 12
    units_trend = next(t for t in facts["trends"] if t["measure"] == "Units")
    assert units_trend["direction"] == "rising"
    region = next(b for b in facts["breakdowns"] if b["category"] == "Region")
    assert region["agg"] == "sum" and len(region["top"]) == 4
    assert revenue["missing_pct"] == pytest.approx(10 / 240 * 100, rel=1e-3)
    charts = build_charts(facts)
    kinds = [c["type"] for c in charts]
    assert len(charts) >= 4 and "line" in kinds and "histogram" in kinds and "bar" in kinds
    assert any(c["id"] == "missing" and c["format"] == "percent" for c in charts)

    # correlations: a clean linear relation is found (and reported with its r)
    clean = pd.DataFrame({"hours": [h * 0.5 for h in range(1, 41)], "score": [h * 2.5 + (h % 3) for h in range(1, 41)]})
    corr = profile_frame(clean, file_name="study.csv", sheet="Sheet1", sheets=["Sheet1"])["correlations"]
    assert corr and {corr[0]["a"], corr[0]["b"]} == {"hours", "score"} and corr[0]["r"] > 0.95
    assert callable(read_frames)


def test_analyze_sheet_job_with_ai_summary(auth_client, fake_llm):
    fid = add_workspace_file(f"sales-{uuid.uuid4().hex[:6]}.xlsx", make_xlsx())
    fake_llm.json_reply = {
        "about": "Order-level sales for four regions in 2025-2026.",
        "findings": ["Revenue rises month over month.", "North and East lead."],
        "suggestions": ["Fill the missing revenue cells.", "Focus marketing on the West."],
        "data_quality": ["One extreme revenue value (99,999)."],
        "done": True,
    }
    h = api_headers(auth_client)
    r = auth_client.post("/api/data/analyze", json={"file_id": fid}, headers=h)
    assert r.status_code == 200, r.text
    drain_jobs()
    job = auth_client.get(f"/api/jobs/{r.json()['job_id']}", headers=h).json()
    assert job["status"] == "succeeded", job
    res = job["result"]
    assert res["ai_summary"] is True and res["charts"] >= 4 and res["rows"] == 240 and res["sheet"] == "Sales"
    viz = auth_client.get(f"/api/viz/{res['viz_id']}", headers=h).json()
    assert viz["source_kind"] == "excel" and viz["source_ref"] == f"file:{fid}"
    assert "Order-level sales" in viz["insight"] and "Focus marketing on the West." in viz["insight"]
    # the model saw computed facts, never raw rows
    prompt = fake_llm.calls[-1][1]["content"]
    assert "column_profiles" in prompt and "rush order" in prompt  # facts include top category values
    assert "2025-01-03" not in prompt and len(prompt) < 7000  # ... but never raw rows


def test_analyze_sheet_fallback_without_llm_and_csv(client, monkeypatch):
    from app.services import llm_router
    from app.services.insights.common import Reporter
    from app.services.insights.excel import analyze_sheet

    async def down(self, *a, **kw):
        raise llm_router.LLMUnavailable("offline")

    monkeypatch.setattr(llm_router.LLMRouter, "json", down)
    csv = "month,visitors,signups,channel\n" + "\n".join(
        f"2026-{m:02d}-01,{1000 + m * 120},{40 + m * 5},{['ads', 'seo', 'social'][m % 3]}" for m in range(1, 13)
    )
    fid = add_workspace_file(f"traffic-{uuid.uuid4().hex[:6]}.csv", csv.encode())
    res = asyncio.run(analyze_sheet(Reporter.quiet(), fid))
    assert res["ok"] and res["ai_summary"] is False and res["rows"] == 12
    assert res["about"].startswith("A table of 12 rows")
    assert any("rising" in f for f in res["findings"])


def test_chat_grants_and_path_safety(client):
    from app.db.session import get_sessionmaker
    from app.models.chat import Chat
    from app.models.files import WorkspaceFile
    from app.services.insights import files_io

    fid = add_workspace_file(f"granted-{uuid.uuid4().hex[:6]}.xlsx", make_xlsx())

    async def run():
        async with get_sessionmaker()() as db:
            chat = Chat(title="grants", granted_file_ids=[])
            evil = WorkspaceFile(
                path=f"../outside-{uuid.uuid4().hex[:6]}.xlsx",
                name="outside.xlsx",
                category="spreadsheets",
                size=1,
                sha256="0" * 64,
                scan_status="clean",
            )
            quarantined = WorkspaceFile(
                path=f"spreadsheets/q-{uuid.uuid4().hex[:6]}.xlsx",
                name="q.xlsx",
                category="spreadsheets",
                size=1,
                sha256="1" * 64,
                scan_status="quarantined",
            )
            db.add_all([chat, evil, quarantined])
            await db.commit()
            out = {}
            try:
                with pytest.raises(files_io.FileAccessError):
                    await files_io.get_file(db, fid, chat_id=chat.id)  # not granted to this chat
                chat.granted_file_ids = [fid]
                await db.commit()
                _wf, path = await files_io.get_file(db, fid, chat_id=chat.id, purpose="sheet")
                out["ok"] = path.is_file()
                with pytest.raises(files_io.FileAccessError):
                    await files_io.get_file(db, evil.id)  # path escapes the workspace
                with pytest.raises(files_io.FileAccessError):
                    await files_io.get_file(db, quarantined.id)
                with pytest.raises(ValueError):
                    await files_io.get_file(db, fid, purpose="image")
                granted = await files_io.granted_files(db, chat.id, "sheet")
                out["granted"] = [g.id for g in granted]
                out["chat_id"] = chat.id
            finally:  # rows without files on disk would trip the startup integrity check of later tests
                await db.delete(evil)
                await db.delete(quarantined)
                await db.commit()
            return out

    out = asyncio.run(run())
    assert out["ok"] and out["granted"] == [fid]

    # the excel-analyst skill picks the spreadsheet granted to the chat
    from app.skills.handlers.excel_analyst import run_excel_analyst
    from app.skills.registry import get_handler
    from app.skills.tools import ToolContext

    assert get_handler("excel-analyst") is run_excel_analyst
    none = asyncio.run(run_excel_analyst(ToolContext(chat_id=None), {}))
    assert none["ok"] is False and none["needs"] == "file"


def test_upload_rules(auth_client, monkeypatch):
    h = api_headers(auth_client)
    good = auth_client.post(
        "/api/data/upload",
        files={"file": ("q3 report.xlsx", make_xlsx(), "application/octet-stream")},
        data={"purpose": "sheet"},
        headers=h,
    )
    assert good.status_code == 200, good.text
    f = good.json()
    assert f["path"].startswith("spreadsheets/") and f["name"].endswith(".xlsx") and f["scan_status"] == "unscanned"
    listed = auth_client.get("/api/data/files?purpose=sheet&q=report&limit=50", headers=h).json()
    assert any(x["id"] == f["id"] for x in listed["items"])
    dl = auth_client.get(f["download_url"], headers=h)
    assert dl.status_code == 200 and dl.headers["content-disposition"].startswith("attachment")
    fake = auth_client.post(
        "/api/data/upload",
        files={"file": ("evil.xlsx", b"MZ\x90\x00 not a zip", "x/y")},
        data={"purpose": "sheet"},
        headers=api_headers(auth_client),
    )
    assert fake.status_code == 400 and "does not look like" in fake.json()["detail"]
    wrong = auth_client.post(
        "/api/data/upload",
        files={"file": ("run.exe", b"MZ", "x/y")},
        data={"purpose": "sheet"},
        headers=api_headers(auth_client),
    )
    assert wrong.status_code == 400
    # ClamAV enabled but unreachable -> refused (fail closed)
    from app.core.config import get_settings
    from app.services import clamav

    monkeypatch.setattr(get_settings(), "CLAMAV_ENABLED", True)
    monkeypatch.setattr(get_settings(), "CLAMAV_FAIL_OPEN", False)

    class Down:
        async def scan_bytes(self, data):
            raise clamav.ClamAVUnavailable("down")

    monkeypatch.setattr(clamav, "get_clamav", lambda: Down())
    from app.services import file_ops

    if hasattr(file_ops, "get_clamav"):
        monkeypatch.setattr(file_ops, "get_clamav", lambda: Down())
    refused = auth_client.post(
        "/api/data/upload",
        files={"file": ("ok.xlsx", make_xlsx(), "x/y")},
        data={"purpose": "sheet"},
        headers=api_headers(auth_client),
    )
    assert refused.status_code == 503
    analyze_missing = auth_client.post(
        "/api/data/analyze", json={"file_id": 99999999}, headers=api_headers(auth_client)
    )
    assert analyze_missing.status_code == 404
