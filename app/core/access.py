"""Global access gates (run for every request after the user is loaded):

1. blocked browser devices get a 403 (client-id cookie or IP blocked on the Devices page / by the AI on approval);
2. logged-in users must accept the legal notice once (/legal): pages redirect there and nothing can be changed
   (POST/PUT/PATCH/DELETE answer 428) before it was accepted;
3. when the startup file-integrity check found moved/missing files, every page is redirected to /integrity,
   which shows the problem in a dialog until the user confirms the repair (the app cannot be used before).
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from app.core.config import get_settings
from app.core.guards import client_blocked

OPEN_PREFIXES = ("/auth", "/static", "/socket.io", "/healthz", "/readyz", "/legal", "/integrity",
                 "/favicon", "/api/integrity", "/v1/", "/stress")  # /stress: public summary (routers/public_pages.py)

#: Set by the workspace integrity check (app/services/workspace.py): {"blocked": bool, "report": {...}}
INTEGRITY: dict[str, Any] = {"blocked": False, "report": None}


class Redirect(HTTPException):
    def __init__(self, url: str) -> None:
        super().__init__(status_code=307, detail="redirect", headers={"Location": url})


async def access_gate(request: Request) -> None:
    path = request.url.path
    if client_blocked(request) and not path.startswith(("/static", "/healthz")):
        raise HTTPException(403, "This device has been blocked from using Elvin Ace.")
    if path.startswith(OPEN_PREFIXES):
        return
    user = request.scope.get("state", {}).get("user")
    if user is None:
        return
    is_page = request.method == "GET" and "text/html" in request.headers.get("accept", "")
    if INTEGRITY["blocked"] and not path.startswith("/api/files"):
        if is_page:
            raise Redirect("/integrity")
        if path.startswith("/api/") and request.method != "GET":
            raise HTTPException(423, "Workspace files need your attention first (open /integrity).")
    if user.legal_accepted != get_settings().LEGAL_VERSION:
        if is_page:
            raise Redirect("/legal")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            # Nothing can be changed or sent (chat, files, devices...) before the notice was accepted; reads stay
            # open so the page shell around /legal keeps working.
            raise HTTPException(428, "Accept the legal notice first (open /legal).")


def redirect_handler(request: Request, exc: Redirect) -> RedirectResponse:
    return RedirectResponse(exc.headers["Location"], status_code=303)
