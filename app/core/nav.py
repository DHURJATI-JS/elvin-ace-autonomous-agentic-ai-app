"""Navigation registry: every router module may declare ``NAV = [{"label", "href", "icon", "order", "group"}]``.

The sidebar (base.html) is built from these entries, so feature modules add their pages without touching shared
templates. Groups: "Work", "Create", "Life", "Insights", "Control", "System".
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from typing import Any

from app.core.autoload import iter_module_names
from app.core.templating import context_processor

GROUP_ORDER = ["Work", "Create", "Life", "Insights", "Control", "System"]
_ITEMS: list[dict[str, Any]] = []


def collect(package: str = "app.routers", *, exclude: Sequence[str] = ()) -> list[dict[str, Any]]:
    """Gather the NAV entries of the router modules that ``include_routers`` mounts: modules excluded by
    ``AUTOLOAD_EXCLUDE`` (or switched off with ``AUTOLOAD = False``) add no links to pages that do not exist."""
    _ITEMS.clear()
    for name in iter_module_names(package, exclude=exclude):
        module = importlib.import_module(name)
        if getattr(module, "AUTOLOAD", True) is False:
            continue
        for item in getattr(module, "NAV", []) or []:
            entry = {"group": "Work", "order": 100, "icon": "circle", **item}
            _ITEMS.append(entry)
    _ITEMS.sort(key=lambda i: (GROUP_ORDER.index(i["group"]) if i["group"] in GROUP_ORDER else 99, i["order"],
                               i["label"]))
    return list(_ITEMS)


def grouped() -> list[tuple[str, list[dict[str, Any]]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for item in _ITEMS:
        out.setdefault(item["group"], []).append(item)
    return list(out.items())


@context_processor
def _nav_context(request: Any) -> dict[str, Any]:
    path = request.url.path
    return {"nav_groups": grouped(), "nav_active": path}
