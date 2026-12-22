r"""Export what Elvin Ace learned - non-personal material only - into training/ (portable JSON, ready to commit).

    .venv\Scripts\python.exe scripts\export_training_data.py                       # the database in .env
    .venv\Scripts\python.exe scripts\export_training_data.py --database-url sqlite+aiosqlite:///copy.db
    .venv\Scripts\python.exe scripts\export_training_data.py --include-corrections # + the user's corrections

It reads the database through the app's own models and session (encrypted columns are decrypted with
DATA_ENCRYPTION_KEY from .env), in a read-only transaction: nothing is ever written to the database. The output is
deterministic - sorted items, stable ids, no timestamps, UTF-8 and LF - and a file is only rewritten when its
content changes, so running it twice changes nothing.

Written (details and schemas: training/README.md):
  training/knowledge.json   reviewed knowledge items (trusted feeds, curated); only our own descriptions + source URLs
  training/skills.json      custom skills that passed the pipeline, with training/skills/<name>.md
  training/soak_cases.json  the soak-test prompt catalogue (from scripts/stress/soak_cases.py)
  training/lessons.json     corrections made in the AI training runs (scripts/stress/ai_soak.py), never the user's own
  training/playbook.json    rules the training runs concluded about failing tools (app/services/playbook.py)
  training/corrections.json only with --include-corrections: the USER's corrections, after PII scrubbing
training/recipes/ is never touched (recipes are written by hand). lessons.json and playbook.json are only written when
there is something to publish.

Every item is checked first, like scripts/check_publish_safe.py checks training/: one with a secret, a name of a contact
or device, an address, a number, a path or profanity is dropped, and the report says how many and why - not what.

NOT exported, ever: personal memories (likes, health, emotions, people, facts about you ...), chats, mail,
contacts, notes, the vault, files, devices, task patterns and system error lessons.

The review list (every exported item, plus counts of what was left out) is printed and saved to
data/training-export-report.md (data/ is not committed). Read it before you commit training/. The exported ids are
also remembered in data/training-origin.json: this install's startup importer then skips its own items instead of
loading scrubbed copies of them back. Digests of your contact and device names go to data/private-names.json, so the
safety check finds such a name in training/ later on.
Exit codes: 0 = done, 2 = the database could not be read.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export Elvin Ace's non-personal training data into training/.")
    parser.add_argument("--database-url", default=os.environ.get("TRAINING_EXPORT_DATABASE_URL") or None,
                        help="database to read (default: DATABASE_URL from .env; or TRAINING_EXPORT_DATABASE_URL)")
    parser.add_argument("--out", type=Path, default=ROOT / "training", help="output folder (default: training/)")
    parser.add_argument("--include-corrections", action="store_true",
                        help="also export YOUR corrections of wrong answers to corrections.json (PII-scrubbed; review "
                             "them!)")
    parser.add_argument("--no-soak-cases", action="store_true", help="do not regenerate training/soak_cases.json")
    parser.add_argument("--report", type=Path, default=ROOT / "data" / "training-export-report.md",
                        help="where the review list is saved (default: data/training-export-report.md)")
    parser.add_argument("--quiet", action="store_true", help="print only the summary, not the review list")
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(ROOT))
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.db.init_db import load_models
    from app.db.session import build_engine, get_engine
    from app.services.training_data import export_training

    load_models()
    engine = build_engine(args.database_url, pool_size=2, max_overflow=0) if args.database_url else get_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        result = await export_training(args.out, include_corrections=args.include_corrections,
                                       session_factory=factory, include_soak_cases=not args.no_soak_cases)
    except Exception as exc:  # noqa: BLE001 - a readable message instead of a traceback with connection details
        print(f"export failed: {type(exc).__name__}: {str(exc).splitlines()[0][:300]}", file=sys.stderr)
        return 2
    finally:
        await engine.dispose()
    report = result.report()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(report, encoding="utf-8", newline="\n")
    if not args.quiet:
        print(report)
    print(f"Training data: {len(result.written)} file(s) changed, {len(result.unchanged)} unchanged, "
          f"{len(result.removed)} removed, {len(result.items)} item(s) exported.")
    for name, reasons in sorted(result.dropped.items()):
        print(f"Dropped from {name}: " + ", ".join(f"{n} with {why}" for why, n in sorted(reasons.items())))
    try:
        shown = args.report.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        shown = args.report.name
    print(f"Review list saved to {shown}. Next: scripts/check_publish_safe.py, then commit training/.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    for stream in (sys.stdout, sys.stderr):  # a redirected Windows console defaults to cp1252
        if (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8" and hasattr(stream,
                                                                                                "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if args.database_url:
        # Before any app module is imported: the app's settings then point at this database too.
        os.environ["DATABASE_URL"] = args.database_url
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
