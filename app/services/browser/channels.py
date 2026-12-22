"""Which Chromium build the built-in browser launches.

``BROWSER_CHANNEL`` (environment):

* ``auto`` (default) - Playwright's bundled Chromium in the new headless mode (the real browser, headless), with
  Playwright's headless shell as the fallback;
* ``msedge`` / ``chrome`` - the Microsoft Edge / Google Chrome installed on this PC (they play H.264/AAC media the
  bundled Chromium cannot; note that Edge also talks to Microsoft services such as SmartScreen);
* ``chromium`` / ``bundled`` - only that one (then the fallbacks).

The browser presents itself as what it is: nothing here (or anywhere in the built-in browser) changes its user
agent, client hints, ``navigator.webdriver``, automation switches or other fingerprint properties. Sites that refuse
automated browsers get the honest block banner (:mod:`app.services.browser.blockpage`).
"""

from __future__ import annotations

from app.core.config import env

CHANNELS = ("msedge", "chrome", "chromium", "bundled")


def channel_order() -> list[str]:
    """Browsers to try, in order; the bundled headless shell is always the last resort."""
    wanted = str(env("BROWSER_CHANNEL", "auto", str) or "auto").strip().lower()
    order = [wanted] if wanted in CHANNELS else ["chromium"]
    for fallback in ("chromium", "bundled"):
        if fallback not in order:
            order.append(fallback)
    return order


def playwright_channel(name: str) -> str | None:
    """The ``channel`` argument of Playwright's launch (None = its default headless shell)."""
    return None if name == "bundled" else name
