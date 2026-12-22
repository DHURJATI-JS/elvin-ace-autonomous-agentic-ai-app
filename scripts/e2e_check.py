"""Real-browser check of every page (Playwright Chromium): console errors, CSP violations, failed requests,
horizontal overflow, in dark and light mode at desktop and phone widths. Screenshots go to data/e2e/.

    python scripts/e2e_check.py [--base http://127.0.0.1:8777] [--pages /chat,/files] [--no-shots]

Login comes from .env (ADMIN_USERNAME / ADMIN_PASSWORD; never printed). Exit code 1 when any page has problems.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "e2e"


def read_env() -> dict[str, str]:
    env = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip()
    return env


async def main() -> int:
    from playwright.async_api import async_playwright

    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8777")
    parser.add_argument("--pages", default="")
    parser.add_argument("--no-shots", action="store_true")
    args = parser.parse_args()
    env = read_env()
    OUT.mkdir(parents=True, exist_ok=True)
    report: list[dict] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        for width, height, label in ((1440, 900, "desktop"), (390, 844, "phone")):
            ctx = await browser.new_context(viewport={"width": width, "height": height})
            page = await ctx.new_page()
            await page.goto(f"{args.base}/auth/login")
            await page.fill("input[name=username]", env["ADMIN_USERNAME"])
            await page.fill("input[name=password]", env["ADMIN_PASSWORD"])
            await page.click("button[type=submit]")
            await page.wait_for_load_state("networkidle")
            if "/legal" in page.url:
                await page.click("text=I understand and accept")
                await page.wait_for_load_state("networkidle")
            if args.pages:
                paths = [x.strip() for x in args.pages.split(",") if x.strip()]
            else:
                await page.goto(f"{args.base}/chat")
                hrefs = await page.eval_on_selector_all("a.nav-link", "els => els.map(e => e.getAttribute('href'))")
                paths = sorted(set(hrefs))
            for path in paths:
                problems: list[str] = []
                listeners = []

                def on_console(msg, _p=problems):
                    if msg.type == "error" or "Content Security Policy" in msg.text or "Refused to" in msg.text:
                        _p.append(f"console.{msg.type}: {msg.text[:300]}")

                def on_error(exc, _p=problems):
                    _p.append(f"pageerror: {str(exc)[:300]}")

                def on_response(resp, _p=problems):
                    if resp.status >= 500 or (resp.status >= 400 and "/static/" in resp.url):
                        _p.append(f"HTTP {resp.status} {resp.url[:160]}")

                for event, fn in (("console", on_console), ("pageerror", on_error), ("response", on_response)):
                    page.on(event, fn)
                    listeners.append((event, fn))
                try:
                    resp = await page.goto(f"{args.base}{path}", wait_until="networkidle", timeout=45000)
                    status = resp.status if resp else 0
                    await page.wait_for_timeout(1200)
                    overflow = await page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    if overflow > 4:
                        problems.append(f"horizontal overflow {overflow}px")
                    if status >= 400:
                        problems.append(f"status {status}")
                    for theme in ("dark", "light"):
                        # Set the theme directly (the top-bar button cycles light -> dark -> system).
                        await page.evaluate("(t) => { const r = document.documentElement; r.dataset.theme = t; "
                                            "r.classList.toggle('dark', t === 'dark'); }", theme)
                        await page.wait_for_timeout(250)
                        if not args.no_shots:
                            name = re.sub(r"[^a-z0-9]+", "-", path.strip("/").lower()) or "root"
                            await page.screenshot(path=str(OUT / f"{label}-{theme}-{name}.png"))
                except Exception as exc:  # timeouts, navigation errors  # noqa: BLE001 - failsafe: never break the caller
                    problems.append(f"error: {type(exc).__name__}: {str(exc)[:200]}")
                for event, fn in listeners:
                    page.remove_listener(event, fn)
                report.append({"viewport": label, "path": path, "problems": problems})
                mark = "OK " if not problems else "BAD"
                print(f"{mark} [{label}] {path}" + ("" if not problems else f"  -> {problems[:3]}"))
            await ctx.close()
        await browser.close()
    (OUT / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    bad = [r for r in report if r["problems"]]
    print(f"\n{len(report) - len(bad)}/{len(report)} page checks clean; report: data/e2e/report.json")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
