"""``docs.search``: the AI searches Elvin Ace's own documentation (the in-app Docs page, /help) by meaning.

Read-only and a public source in the planner's data-flow table (app/skills/tools.py FLOWS): the docs are the app's
README and guides, never the user's data, so reading them does not taint later steps. Hits come back with deep
links (``/help/<doc>#<anchor>``) that the chat shows under the reply.
"""

from __future__ import annotations

from typing import Any

from app.services import docs_index
from app.skills.tools import ToolContext, tool

SNIPPET_CHARS = 480


@tool("docs.search", "Search the Elvin Ace documentation (README, developer guide, tool catalogue, writing skills, "
      "model runtimes, device agent, browser extension) by meaning; returns matching sections with links to the "
      "in-app Docs page.", category="system", params={
          "type": "object", "additionalProperties": False, "required": ["query"],
          "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 500},
                         "limit": {"type": "integer", "minimum": 1, "maximum": 10}}})
async def docs_search(ctx: ToolContext, query: str, limit: int = 5) -> dict[str, Any]:
    found = await docs_index.search(query, limit=limit, snippet_chars=SNIPPET_CHARS)
    results = [{"title": f"{it['doc_label']} › {it['heading']}", "url": it["url"], "doc": it["doc"],
                "section": it["heading"], "text": it["snippet"], "score": it["score"]} for it in found["items"]]
    out: dict[str, Any] = {"ok": True, "query": found["query"], "count": len(results), "results": results,
                           "mode": found["mode"]}
    if not results:
        status = await docs_index.index_status()
        out["message"] = ("The documentation index is still being built - try again in a minute."
                          if status["chunks"] == 0 else "No documentation section matched this question.")
    else:
        out["artifacts"] = [{"type": "link", "url": r["url"], "title": r["title"][:200]} for r in results[:3]]
    return out
