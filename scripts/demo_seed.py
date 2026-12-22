# ruff: noqa: E501, S608 - demo texts: long lines (and a made-up SQL snippet inside a chat message) on purpose
"""Invented demo data for scripts/demo_instance.py (``up`` runs this with the demo's environment - never by hand).

Everything here is made up: names use example.com addresses and 555 phone numbers, and the texts are written to stress
the layout (very long words, long links, wide tables, code lines that do not wrap, many rows).
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import random
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parents[1]
for folder in (BASE_DIR, BASE_DIR / "scripts" / "stress"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

NOW = datetime.now(UTC)
RNG = random.Random(7)  # the same data on every run
LONG_WORD = "Donaudampfschifffahrtsgesellschaftskapitaensmuetzenfabrikverkaufsstelle"
LONG_URL = ("https://shop.example.com/catalogue/outdoor/tents/ultralight/4-season-expedition-tent-with-vestibule-and-"
            "footprint?colour=forest-green&size=3p&ref=demo_0123456789abcdef0123456789abcdef")


def ago(**kw: float) -> datetime:
    return NOW - timedelta(**kw)


def picture(text: str, size: tuple[int, int], color: tuple[int, int, int]) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    w, h = size
    for i in range(0, w, 40):
        draw.line([(i, 0), (w - i, h)], fill=tuple(min(255, c + 40) for c in color), width=3)
    draw.rectangle([w // 8, h // 3, w - w // 8, 2 * h // 3], fill=(20, 22, 32))
    draw.text((w // 8 + 16, h // 2 - 6), text, fill=(240, 240, 250))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


CHAT_MARKDOWN = f"""Here is the plan for the **garden sensor** project, with a short comparison first.

| Board | Price | Wi-Fi | Deep sleep | Notes about the module that make this column rather wide |
|---|---:|:---:|---:|---|
| ESP32-C3 | 4.20 EUR | yes | 5 µA | RISC-V, one core, enough pins for four soil sensors |
| ESP32-S3 | 8.90 EUR | yes | 7 µA | two cores and a camera interface that this project does not need |
| RP2040 | 4.00 EUR | no | 180 µA | needs a separate radio, so the battery life is worse |

The longest German word on the parts list is {LONG_WORD}, and the shop link is {LONG_URL}

```python
def moving_average(values: list[float], window: int = 5, *, weights: list[float] | None = None, fill: float = float("nan")) -> list[float]:
    \"\"\"A comment line that is much longer than a phone screen is wide, so the code block has to scroll sideways.\"\"\"
    return [sum(values[max(0, i - window + 1): i + 1]) / min(i + 1, window) for i in range(len(values))]
```

1. Solder the header pins, then flash the test program.
2. Put the sensors at 10 cm, 20 cm and 30 cm depth.
3. Send the readings every 15 minutes:
   - moisture in percent
   - temperature in °C
   - battery voltage

> Remember to calibrate in dry soil first, otherwise every reading is off by a constant.

Inline code such as `SELECT avg(moisture) FROM readings WHERE taken_at > now() - interval '7 days' GROUP BY bed_number ORDER BY 1` must wrap or scroll too.
"""


async def seed_files(db: Any) -> dict[str, Any]:
    from app.models.chat import Project
    from app.services import file_ops
    from app.services.office import model as office

    project = Project(name="Garden sensors", slug="garden-sensors",
                      description="ESP32 soil moisture sensors for the raised beds", icon="code", color="#22c55e")
    db.add(project)
    await db.commit()
    made: dict[str, Any] = {"project": project}
    csv = "bed,week,moisture,temperature\n" + "\n".join(
        f"Bed {b},{w},{RNG.uniform(20, 60):.1f},{RNG.uniform(11, 24):.1f}" for b in range(1, 5) for w in range(1, 9))
    specs: list[tuple[str, str, bytes, dict[str, Any]]] = [
        ("photo", "Raised beds in April - view from the kitchen window (final version, colour corrected).png",
         picture("Raised beds", (1200, 800), (52, 110, 74)), {}),
        ("portrait", "tomato-plant.png", picture("Tomato", (700, 1100), (150, 60, 50)), {}),
        ("csv", "soil-moisture-readings.csv", csv.encode(), {}),
        ("note", "watering-plan.md", b"# Watering plan\n\n- Bed 1: every second day\n- Bed 2: daily in July\n", {}),
        ("text", "harvest-log.txt", "\n".join(f"2026-07-{d:02d}  picked {d % 5 + 1} kg of beans" for d in range(1, 29))
         .encode(), {}),
        ("code", "read_sensor.py", b"import time\n\n\ndef read(pin: int) -> float:\n    return pin * 0.5\n\n\n"
                                   b"if __name__ == \"__main__\":\n    print(read(4), time.time())\n",
         {"project_id": project.id}),
        ("readme", "README.md", b"# Garden sensors\n\nReads four soil sensors.\n", {"project_id": project.id}),
        ("reqs", "requirements.txt", b"requests==2.31.0\npyserial==3.5\n", {"project_id": project.id}),
    ]
    for key, name, data, extra in specs:
        made[key] = await file_ops.create_file(db, name=name, data=data, done=True, origin="upload", author="user",
                                               note="Demo data", **extra)
    for i in range(1, 19):
        await file_ops.create_file(db, name=f"meeting-notes-{i:02d}-with-a-descriptive-file-name.md", done=True,
                                   data=f"# Meeting {i}\n\nNotes of meeting {i}.\n".encode(), origin="ai", author="ai",
                                   note="Demo data")
    import json as _json

    doc = office.new_content("doc", "Community garden: season report")
    doc["blocks"] += [{"id": office.new_id("b"), "type": "paragraph", "runs": [{"t": "The beds produced 214 kg. " * 12}]},
                      {"id": office.new_id("b"), "type": "heading", "level": 2, "runs": [{"t": "Costs"}]},
                      {"id": office.new_id("b"), "type": "table", "header": True,
                       "rows": [[{"runs": [{"t": t}]} for t in row] for row in
                                (("Item", "Quantity", "Price"), ("Compost", "40 bags", "180 EUR"),
                                 ("Seeds", "25 packs", "62 EUR"))]}]
    sheet = office.new_content("sheet", "Garden budget")
    cells = sheet["sheets"][0]["cells"]
    for c, head in enumerate(("Month", "Plan", "Actual", "Difference")):
        cells["ABCD"[c] + "1"] = {"v": head, "b": True}
    for r in range(2, 14):
        cells[f"A{r}"] = {"v": date(2026, r - 1, 1).strftime("%B")}
        cells[f"B{r}"] = {"v": 120}
        cells[f"C{r}"] = {"v": RNG.randint(60, 190)}
        cells[f"D{r}"] = {"f": f"=C{r}-B{r}"}
    deck = office.new_content("slides", "Season review 2026")
    deck["slides"].append(office.new_slide("title-content", title="What worked", body="Beans\nTomatoes\nDrip irrigation"))
    for key, name, content in (("doc", "Community garden season report.edoc", doc),
                               ("sheet", "Garden budget.esheet", sheet), ("slides", "Season review.eslides", deck)):
        made[key] = await file_ops.create_file(db, name=name, data=_json.dumps(content).encode(), done=True,
                                               origin="ai", author="user", note="Demo data")
    return made


async def seed_chats(db: Any, files: dict[str, Any]) -> list[int]:
    from app.models.chat import Chat, Message

    photo, csv = files["photo"], files["csv"]
    talks: list[tuple[str, dict[str, Any], list[tuple[str, str, dict[str, Any]]]]] = [
        ("Garden sensor plan with a table, code and a very long link", {"pinned": True}, [
            ("user", "Compare three boards for my garden sensors and show me some code", {}),
            ("assistant", CHAT_MARKDOWN, {"model": "demo", "provider": "gateway", "route": "general"}),
            ("user", "Here is a photo of the beds, what should I plant on the left?",
             {"image_file_ids": [photo.id], "attachments": [photo.id, csv.id]}),
            ("assistant", "Beans on the left: they get the most sun there. I also put the photo next to the plan.",
             {"artifacts": [{"type": "image", "url": f"/api/files/{photo.id}/thumb?size=1024", "title": "Raised beds"},
                            {"type": "link", "url": "/planner", "title": "Open the watering plan"},
                            {"type": "file", "url": f"/files?open={csv.id}", "title": csv.name}]}),
            ("user", f"Can you explain {LONG_WORD * 2}?", {}),
            ("assistant", f"It is a made-up compound noun. Short version: a shop that sells captains' caps.\n\n{LONG_URL}",
             {}),
        ]),
        ("Trip to Porto", {}, [("user", "Plan three days in Porto", {}),
                               ("assistant", "Done - the plan is on the Planner page with a budget of 640 EUR.", {})]),
        ("Weekly budget", {"project_id": files["project"].id}, [("user", "How much did I spend on seeds?", {}),
                                                                ("assistant", "62 EUR so far this year.", {})]),
    ]
    talks += [(f"Older chat {i}: ideas about {t}", {"archived": i % 7 == 0},
               [("user", f"Tell me about {t}", {}), ("assistant", f"Short answer about {t}.", {})])
              for i, t in enumerate(("bread baking", "solar panels for the balcony", "learning Portuguese verbs",
                                     "a birthday party for twelve people", "choosing a used bicycle", "chess openings",
                                     "indoor climbing for beginners", "a home library catalogue") * 3, start=1)]
    ids = []
    for n, (title, extra, messages) in enumerate(talks):
        when = ago(hours=3 * n + 1)
        chat = Chat(title=title, message_count=len(messages), last_message_at=when, sort_order=n, **extra)
        db.add(chat)
        await db.flush()
        for i, (role, content, meta) in enumerate(messages):
            db.add(Message(chat_id=chat.id, role=role, content=content, meta=meta, status="done",
                           created_at=when - timedelta(minutes=len(messages) - i)))
        ids.append(chat.id)
    await db.commit()
    return ids


async def seed_life(db: Any) -> None:
    from app.models.insights import (
        MarketQuote,
        MarketSymbol,
        NewsItem,
        Plan,
        ProductPrice,
        TrackedProduct,
        Visualization,
    )
    from app.models.media import Character, MediaItem
    from app.models.memory import KnowledgeItem, Memory
    from app.models.productivity import Contact, EmailMessage, Note, Notification, Reminder, SenderBlock, Todo
    from app.services.insights.viz import normalize_spec

    for i in range(26):
        db.add(Note(title=f"Note {i + 1}: " + ("a long title about the irrigation timer and the rain barrel" if i % 3 == 0
                                               else "shopping"), tags=["garden", "ideas"] if i % 2 else ["home"],
                    body=f"# Heading\n\n- first point\n- second point with `code` and {LONG_WORD}\n\n{LONG_URL}\n" if i == 0
                    else "Buy seeds, compost and string.\n" * (i % 5 + 1), pinned=i < 2))
        db.add(Todo(title=f"To-do {i + 1}: " + ("call the garden centre about the delivery of forty bags of compost"
                                                if i % 4 == 0 else "water the beds"),
                    notes="Bring the trolley." if i % 3 == 0 else None, priority=i % 3 + 1,
                    due_at=NOW + timedelta(days=i - 6, hours=2), done=i > 20, done_at=NOW if i > 20 else None))
    for i in range(9):
        db.add(Reminder(text=f"Reminder {i + 1}: " + ("take the tomato seedlings inside before the frost" if i % 2
                                                      else "change the water filter"),
                        remind_at=NOW + timedelta(hours=7 * (i + 1)), repeat=("none", "daily", "weekly")[i % 3]))
    people = ("Alex Example", "Sam Placeholder", "Robin Testcase", "Kim Sample-Hyphenated-Surname", "Noa Demo")
    for i, name in enumerate(people * 3):
        slug = name.split()[0].lower()
        db.add(Contact(name=f"{name} {i + 1}", email=f"{slug}.{i + 1}@example.com", phone="+1 202 555 0100",
                       notes="Grows peppers and lends tools." if i % 2 else None, tags=["garden"], favorite=i < 3,
                       handles={"telegram": f"@{slug}_demo"} if i % 3 == 0 else {}))
    for i in range(18):
        kind = ("normal", "normal", "promotion", "phishing", "urgent", "scam")[i % 6]
        db.add(EmailMessage(
            folder="inbox" if i % 6 != 3 else "quarantine", from_addr=f"sender{i}@example.com",
            to_addrs="demo@example.com", received_at=ago(hours=5 * i + 1), read=i % 2 == 0, classification=kind,
            risk_score=0.9 if kind in ("phishing", "scam") else 0.1,
            reasons=["asks for a password", "look-alike domain"] if kind == "phishing" else [],
            subject=("Order confirmation for your raised bed kit with an unusually long subject line that keeps going"
                     if i % 4 == 0 else f"Demo message {i + 1}"),
            body="Hello,\n\nthis is an invented message.\n\n" + (LONG_URL + "\n\n" if i % 5 == 0 else "") + "Bye"))
    db.add(SenderBlock(channel="email", value_hash="0" * 64, display="spam@example.net", reason="Sent 12 adverts"))
    for i in range(14):
        db.add(Notification(title=("Backup finished" if i % 2 else "The price of the ultralight expedition tent dropped"),
                            body="Open the page for the details. " * (i % 3 + 1), link="/results" if i % 2 else "/products",
                            level=("info", "success", "warn", "urgent")[i % 4], read=i > 5, created_at=ago(hours=i)))
    kinds = ("like", "dislike", "goal", "fact", "preference", "routine", "relationship", "health", "event", "other",
             "emotion", "error", "summary")
    for i in range(39):
        kind = kinds[i % len(kinds)]
        meta: dict[str, Any] = {}
        if kind == "emotion":
            meta = {"label": ("joy", "calm", "stress")[i % 3], "valence": 0.4, "arousal": 0.4, "intensity": 0.5,
                    "trigger": "a sunny weekend"}
        if kind == "error":
            meta = {"where": "user_correction", "error": "Answered in miles instead of kilometres"}
        db.add(Memory(kind=kind, meta=meta, importance=0.4 + (i % 5) / 10, source="user",
                      content=("Prefers answers in kilometres and litres, with the calculation shown step by step and the "
                               "source of every number" if i % 4 == 0 else f"Demo memory {i + 1} about {kind}"),
                      created_at=ago(days=i)))
    for i, domain in enumerate(("scam", "manipulation", "phishing", "coding", "shopping", "general") * 3):
        db.add(KnowledgeItem(domain=domain, title=f"Demo technique {i + 1}: fake delivery message with a customs fee link",
                             description="A message claims a parcel waits for a small payment and links to a copy of the "
                             "carrier's page. " * 2, indicators={"phrases": ["pay the customs fee", "parcel on hold"]},
                             trust=0.8, status="active" if i % 4 else "pending", severity=("low", "medium", "high")[i % 3]))
    lines = {"type": "line", "title": "Soil moisture", "labels": [f"Week {w}" for w in range(1, 13)],
             "datasets": [{"label": f"Bed {b}", "data": [round(35 + 10 * math.sin(w / 2 + b) + b, 1) for w in range(12)]}
                          for b in range(1, 5)], "y_title": "percent"}
    bars = {"type": "bar", "title": "Costs by month", "labels": [date(2026, m, 1).strftime("%B") for m in range(1, 13)],
            "datasets": [{"label": "Garden", "data": [RNG.randint(20, 190) for _ in range(12)]},
                         {"label": "Kitchen", "data": [RNG.randint(20, 190) for _ in range(12)]}],
            "format": "currency", "currency": "EUR"}
    for i in range(7):
        db.add(Visualization(title=("Soil moisture and monthly costs of the community garden, compared per raised bed"
                                    if i % 2 == 0 else "Monthly costs"), source_kind="data",
                             chart=normalize_spec({"charts": [lines, bars]} if i % 2 == 0 else bars), data={},
                             insight="**Bed 3** dries out fastest. Water it on Fridays.", pinned=i == 0))
    days = [{"day": d - 2, "date": f"2027-05-0{d}", "weekday": "Monday", "title": f"Day {d}: old town and river", "cost": 70.0,
             "note": "", "items": [{"time": f"{h:02d}:00", "title": t, "description": "An invented stop with a longer "
                                    "description so that the line wraps on small screens.", "cost": 15, "location": "Centre",
                                    "duration_min": 90, "link": LONG_URL if h == 9 else None}
                                   for h, t in ((9, "Viewpoint and breakfast"), (12, "Market hall"), (16, "Boat tour"))]}
            for d in range(3, 6)]
    trip = {"title": "Three days in Porto", "destination": "Porto", "summary": "An **invented** plan for the demo.",
            "start_date": "2027-05-03", "currency": "EUR", "travelers": 2, "days": days, "missing_days": [],
            "budget": [{"category": "Lodging", "amount": 330, "note": "3 nights"}, {"category": "Food", "amount": 180,
                                                                                    "note": "markets"},
                       {"category": "Transport", "amount": 130, "note": "train and metro"}], "budget_total": 640,
            "user_budget": 600, "over_budget": True, "packing": [{"text": "Comfortable shoes", "done": False},
                                                                  {"text": "Light jacket", "done": True}],
            "locations": [{"name": "Riverside", "description": "Old houses by the water", "source": 1, "link": None}],
            "transport": ["Buy a day ticket"], "lodging": [{"name": "Guest house", "area": "Centre",
                                                            "price_per_night": 110}], "tips": ["Wear shoes with grip"]}
    for i in range(4):
        db.add(Plan(kind="trip", title="Three days in Porto" if i == 0 else f"Weekend trip {i} with a long descriptive "
                    "title", plan=trip, sources=[{"title": "Example travel guide", "url": "https://example.com/porto"}]))
    for i in range(6):
        product = TrackedProduct(url=LONG_URL, title="Ultralight 4-season expedition tent with vestibule and footprint, "
                                 "forest green" if i % 2 == 0 else f"Demo product {i + 1}", store="shop.example.com",
                                 currency="EUR", current_price=249.0 - i * 7, target_price=199.0, last_checked_at=ago(hours=i))
        db.add(product)
        await db.flush()
        for d in range(20):
            db.add(ProductPrice(product_id=product.id, price=249 + 12 * math.sin(d / 3) - i * 7, currency="EUR",
                                checked_at=ago(days=20 - d)))
    for i in range(24):
        cat = ("news", "scam", "market")[i % 3]
        db.add(NewsItem(category=cat, feed="Example Gazette", url=f"https://news.example.com/{cat}/{i}",
                        title=f"Invented headline {i + 1}: local garden wins a prize for the most patient tomato growers",
                        summary="A short invented summary of the article. " * 3, published_at=ago(hours=4 * i),
                        tags=["demo", cat]))
    for sym, name, kind, price in (("demo.idx", "Demo Index", "index", 5210.4), ("alfa.us", "Alfa Example Corp.", "stock",
                                                                                  187.2),
                                   ("beta.us", "Beta Placeholder Holdings International Group", "stock", 42.9),
                                   ("coin-usd", "Example Coin", "crypto", 61022.5)):
        db.add(MarketSymbol(symbol=sym, name=name, kind=kind, last_price=price, change_pct=RNG.uniform(-3, 3),
                            updated_at=NOW))
        for d in range(60):
            base = price * (1 + 0.05 * math.sin(d / 6))
            db.add(MarketQuote(symbol=sym, day=(NOW - timedelta(days=60 - d)).date(), open=base, high=base * 1.01,
                               low=base * 0.99, close=base * 1.002, volume=1_000_000))
    for i, name in enumerate(("Captain Marrow", "Professor Compost", "Aunt Trellis")):
        db.add(Character(name=name, persona="A cheerful invented gardener who explains everything with vegetables. " * 3,
                         greeting="Hello! Shall we look at the beds?", active=i == 0))
    for i in range(8):
        db.add(MediaItem(kind="link", title=f"Calm garden sounds, part {i + 1} (a long title that has to be cut somewhere)",
                         url=f"https://media.example.com/{i}", source="web", moods=["calm"], tags=["demo"]))
    await db.commit()


async def seed_devices(db: Any, chat_id: int) -> None:
    from app.models.devices import BlockedClient, Device, DeviceCommand
    from app.models.procedures_models import LearnedProcedure
    from app.models.scheduled_models import ScheduledRepeat, ScheduledTask

    for i, (name, osname) in enumerate((("Studio desktop", "Windows 11"), ("Kitchen laptop with a long descriptive name",
                                                                           "Windows 11"),
                                        ("Browser on the tablet", "Chrome extension"))):
        dev = Device(name=name, kind="extension" if "extension" in osname else "agent", os=osname,
                     hostname=f"demo-host-{i + 1}", token_hash=f"{i:064d}", online=False, last_seen_at=ago(minutes=7 * i),
                     capabilities=["screenshot", "type", "click", "run"], info={"cpu": "Demo CPU", "ram_gb": 32})
        db.add(dev)
        await db.flush()
        for c in range(6):
            db.add(DeviceCommand(device_id=dev.id, action="console.run" if c % 2 else "screen.capture",
                                 args={"command": "Get-ComputerInfo | Select-Object OsName, OsVersion"}, status="ok",
                                 result={"ok": True, "output": "demo output line " * 30}, requested_by="ai",
                                 finished_at=ago(minutes=c)))
    db.add(BlockedClient(client_id="demo-client", ip="203.0.113.7", label="Unknown browser", reason="Blocked in the demo"))
    states = ("scheduled", "done", "failed", "cancelled", "missed")
    for i in range(12):
        task = ScheduledTask(
            user_id=1, chat_id=chat_id, title=f"Scheduled task {i + 1}: " + ("run a disk check on the studio desktop and "
                                                                            "send me the summary" if i % 2 else "water alarm"),
            steps=[{"tool": "device.console", "args": {"command": "chkdsk /scan"}, "label": "Run chkdsk /scan on Studio "
                    "desktop", "reason": "asked by the user"}], device="Studio desktop",
            run_at=NOW + timedelta(hours=i - 4), status=states[i % 5] if i > 3 else "scheduled", risk="medium",
            error="The device was offline three times in a row, so the task was given up." if i % 5 == 2 else None,
            result={"ok": True, "summary": "No problems were found on the disk."} if i % 5 == 1 else None)
        db.add(task)
        await db.flush()
        if i % 4 == 0:
            db.add(ScheduledRepeat(task_id=task.id, rule="daily", base_at=task.run_at, runs=3))
    db.add(LearnedProcedure(app_key="paint", app_label="Paint", goal="Export the drawing as a small picture",
                            steps=["Open the File menu", "Choose Save as", "Pick PNG"], note="Shown once in the demo"))
    await db.commit()


def stress_run(name: str, *, failing: bool, covered: bool, users: int) -> dict[str, Any]:
    """A made-up Locust run: one row per endpoint of every feature, a history and (optionally) the coverage table."""
    from stress_coverage import FEATURES, build_coverage, coverage_marker

    endpoints = []
    for key, _label, _what in FEATURES:
        for i in range(8 if covered else 2):
            base = RNG.uniform(8, 900 if key in ("chat", "planner", "insights") else 120)
            requests = RNG.randint(3, 400)
            fails = RNG.randint(1, 6) if failing and (i == 1 or key == "files") else 0
            label = f"{('GET', 'POST', 'PATCH', 'DELETE')[i % 4]} /api/{key}/{'[id]/' * (i % 3)}items?offset=[n]&limit=20"
            errors = [{"error": "HTTPError('500 Server Error: Internal Server Error for url: "
                                f"http://127.0.0.1:8790/api/{key}/" + "x" * 90 + "')", "occurrences": fails}] if fails else []
            endpoints.append({"method": label.split()[0], "name": f"[{key}] {label}" if covered else label,
                              "requests": requests, "failures": fails,
                              "failure_pct": round(100 * fails / requests, 2), "median_ms": round(base),
                              "avg_ms": round(base * 1.2, 1), "min_ms": round(base / 3), "p50": round(base),
                              "p95": round(base * 2.4), "p99": round(base * 4), "max_ms": round(base * 9),
                              "rps": round(requests / 240, 3), "fps": round(fails / 240, 3), "errors": errors})
    total = sum(e["requests"] for e in endpoints)
    failures = sum(e["failures"] for e in endpoints)
    start = int((NOW - timedelta(hours=2)).timestamp())
    history = [{"t": start + t, "users": min(users, t), "rps": round(20 + 8 * math.sin(t / 9) + RNG.random(), 2),
                "fps": round(0.3 * RNG.random(), 2) if failing else 0.0, "p50": round(40 + 10 * math.sin(t / 15)),
                "p95": round(400 + 120 * math.sin(t / 11)), "p99": round(1500 + 500 * math.sin(t / 7)),
                "avg_ms": 90.0, "requests": t * 20, "failures": 0} for t in range(240)]
    notes = "host http://127.0.0.1:8790, wall time 251 s - invented numbers for the demo instance"
    run = {"name": name, "users": users, "duration_s": 240, "requests": total, "failures": failures, "rps": total / 240,
           "p50_ms": 46.0, "p95_ms": 412.0, "p99_ms": 1620.0, "max_ms": 8100.0, "endpoints": endpoints,
           "history": history, "notes": notes}
    if covered:
        side = {"features": {}, "skips": {"mail": {"send": "no SMTP account is configured on this instance"}}, "notes": {}}
        run["endpoints"] = [coverage_marker(build_coverage(endpoints, side)), *endpoints]
    return run


async def seed_stress(db: Any) -> None:
    from app.models.code_models import CodeLoadTest, CodeLoadTestPreset
    from app.services.stress_results import save_run

    for i in range(22):  # enough for a second page of the runs list
        await save_run(db, stress_run(f"Smoke test {i + 1}", failing=i % 5 == 0, covered=False, users=10))
    await save_run(db, stress_run("Final: full app including real AI, 30 users, 4 min (after the keep-alive change)",
                                  failing=True, covered=True, users=30))
    await save_run(db, stress_run("Full coverage, 20 users", failing=False, covered=True, users=20))
    await db.commit()
    for i, status in enumerate(("done", "failed", "stopped", "done")):
        history = [{"t": t, "users": min(10, t), "rps": round(30 + 5 * math.sin(t / 5), 1), "fps": 0.2 if i == 1 else 0,
                    "p50": 20 + t % 9, "p95": 90 + t % 40, "p99": 180, "avg_ms": 31} for t in range(60)]
        db.add(CodeLoadTest(project_id=1, name=f"API smoke test {i + 1}", target="http://127.0.0.1:8000/very/long/path",
                            config={"users": 10, "spawn_rate": 2, "duration_s": 60,
                                    "endpoints": [{"method": "GET", "path": "/", "weight": 1, "name": "home"}]},
                            status=status, stats={"requests": 1800, "failures": 12 if i == 1 else 0, "rps": 30.1,
                                                  "p50": 21, "p95": 97, "p99": 180, "max": 420, "avg": 31,
                                                  "users": 10, "duration_s": 60, "failure_pct": 0.7 if i == 1 else 0},
                            endpoints=[{"method": "GET", "name": f"/items/{'long-segment-' * 4}{n}", "requests": 300,
                                        "failures": 2 if i == 1 else 0, "median_ms": 21, "p95": 97, "p99": 180,
                                        "max_ms": 420, "avg_ms": 31, "rps": 5.1} for n in range(6)],
                            history=history, failures=[{"method": "GET", "name": "/items", "error": "HTTP 500 " + "x" * 120,
                                                        "occurrences": 12}] if i == 1 else [],
                            error="The target stopped answering" if status == "failed" else None,
                            finished_at=ago(minutes=5 * i)))
    db.add(CodeLoadTestPreset(project_id=1, name="Nightly smoke test", target="http://127.0.0.1:8000",
                              config={"users": 10, "spawn_rate": 2, "duration_s": 60, "endpoints": []}))
    await db.commit()


async def main() -> int:
    if "demo-instance" not in os.environ.get("DATA_DIR", "") or os.environ.get("MODELS_MANAGE") != "false":
        print("run this through scripts/demo_instance.py up (it sets the demo's own database and folders)", file=sys.stderr)
        return 2
    from app.db.init_db import create_all
    from app.db.session import dispose_engine, get_sessionmaker
    from app.services.admin_auth import ensure_admin
    from app.services.workspace import ensure_layout

    await create_all()
    ensure_layout()
    async with get_sessionmaker()() as db:
        user = await ensure_admin(db)
        if user is not None:
            user.legal_accepted = os.environ.get("LEGAL_VERSION") or "1"
            await db.commit()
        files = await seed_files(db)
        chats = await seed_chats(db, files)
        for step in (seed_life, seed_stress):
            await step(db)
        await seed_devices(db, chats[0])
    await dispose_engine()
    print("demo data created")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
