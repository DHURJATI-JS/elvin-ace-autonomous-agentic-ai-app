"""Fuse the three views of a page - regex source items, live-DOM boxes and OCR text boxes - to find a target.

``fuse(target, elements, ocr_boxes)`` scores every candidate:

* text similarity of the target with the element's text / aria-label / placeholder / name (exact, containment,
  token overlap, sequence ratio);
* OCR evidence: OCR words/lines whose boxes lie inside the element box (overlap) and read like the target -
  when the DOM text and the OCR text both match, the sources AGREE and the confidence rises;
* visibility (on screen, not covered), the kind of element (buttons/links/fields for clicks, fields for typing)
  and whether the element was also found in the page source (regex);
* OCR-only candidates (text drawn on a canvas/image with no DOM element) and source-only candidates (hidden
  menu items, script navigation targets) are kept with lower scores.

``is_ambiguous`` decides when to ask Gemma vision; ``irreversible_reason`` flags clicks that need approval.
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

Box = list[int] | list[float] | tuple[float, float, float, float]

CLICK_KINDS = {"button", "submit", "link", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option",
               "checkbox", "radio", "switch", "summary", "onclick", "pointer", "treeitem", "label", "select", "file"}
TYPE_KINDS = {"field", "select"}
_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)
_WS = re.compile(r"\s+")


def norm_text(text: str | None) -> str:
    text = html_lib.unescape(text or "").lower()
    text = _PUNCT.sub(" ", text)
    return _WS.sub(" ", text).strip()


# Words that describe WHAT KIND of control the user means, not its label ("the History section link").
_DESCRIPTORS = {"the", "a", "an", "click", "press", "tap", "hit", "select", "choose", "open", "on", "to", "go",
                "link", "links", "button", "buttons", "btn", "section", "tab", "tabs", "menu", "item", "icon", "field",
                "box", "input", "option", "entry", "heading", "label", "area", "page"}
_KIND_HINTS = {"link": {"link"}, "links": {"link"}, "button": {"button", "submit"}, "buttons": {"button", "submit"},
               "btn": {"button", "submit"}, "field": {"field", "select"}, "input": {"field"}, "box": {"field"},
               "tab": {"tab", "link", "button"}, "menu": {"menuitem", "button", "link"},
               "option": {"option", "menuitem", "select"}}


def clean_target(target: str | None) -> tuple[str, set[str]]:
    """("Click the History section link") -> ("history", {"link"}): label words + kind hints."""
    words = norm_text(target).split()
    hints: set[str] = set()
    for w in words:
        hints |= _KIND_HINTS.get(w, set())
    core = [w for w in words if w not in _DESCRIPTORS]
    return (" ".join(core) if core else norm_text(target)), hints


def text_similarity(target: str | None, text: str | None) -> float:
    """0..1 similarity tuned for UI labels ("Create repository" vs "Create repository →")."""
    a, b = norm_text(target), norm_text(text)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    seq = SequenceMatcher(None, a, b).ratio()
    ta, tb = a.split(), b.split()
    # Character overlap alone is weak evidence ("history" vs "jstor" share "stor"): without a shared word or
    # containment it can never reach the 0.4 candidate floor.
    related = bool(set(ta) & set(tb)) or a in b or b in a
    score = seq * (0.9 if related else 0.45)
    if len(b) >= 3 and f" {a} " in f" {b} ":
        score = max(score, 0.78 + 0.2 * (len(a) / len(b)))
    elif len(a) >= 3 and f" {b} " in f" {a} " and len(tb) >= 1:
        score = max(score, 0.55 + 0.35 * (len(b) / len(a)))
    if ta and tb:
        common = len(set(ta) & set(tb))
        recall = common / len(set(ta))
        precision = common / len(set(tb))
        if common:
            score = max(score, 0.85 * (2 * recall * precision / (recall + precision)))
    return round(min(1.0, score), 4)


# ------------------------------------------------------------------------------------------ geometry
def area(box: Box | None) -> float:
    if not box:
        return 0.0
    return max(0.0, float(box[2])) * max(0.0, float(box[3]))


def intersection(a: Box, b: Box) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def iou(a: Box | None, b: Box | None) -> float:
    if not a or not b:
        return 0.0
    inter = intersection(a, b)
    union = area(a) + area(b) - inter
    return inter / union if union > 0 else 0.0


def inside_ratio(inner: Box | None, outer: Box | None) -> float:
    """Share of ``inner`` that lies inside ``outer`` (1.0 = completely inside)."""
    if not inner or not outer or area(inner) <= 0:
        return 0.0
    return intersection(inner, outer) / area(inner)


def center(box: Box) -> tuple[int, int]:
    return round(box[0] + box[2] / 2), round(box[1] + box[3] / 2)


def quad_to_box(quad: Any) -> list[int]:
    xs = [float(p[0]) for p in quad]
    ys = [float(p[1]) for p in quad]
    return [int(min(xs)), int(min(ys)), int(max(xs) - min(xs)), int(max(ys) - min(ys))]


# ------------------------------------------------------------------------------------------ grid
GRID_CELL = 40


def col_name(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def cell_of(x: float, y: float, cell: int = GRID_CELL) -> str:
    return f"{col_name(int(max(0, x) // cell))}{int(max(0, y) // cell) + 1}"


def cell_center(name: str, cell: int = GRID_CELL) -> tuple[int, int]:
    m = re.fullmatch(r"([A-Za-z]{1,3})(\d{1,4})", (name or "").strip())
    if not m:
        raise ValueError(f"bad grid cell {name!r} (use e.g. 'F12')")
    col = 0
    for ch in m.group(1).upper():
        col = col * 26 + (ord(ch) - 64)
    row = int(m.group(2))
    return (col - 1) * cell + cell // 2, (row - 1) * cell + cell // 2


# ------------------------------------------------------------------------------------------ fusion
@dataclass
class Candidate:
    element_id: int | None
    kind: str
    text: str
    box: list[int] | None
    point: tuple[int, int] | None
    score: float
    sources: list[str] = field(default_factory=list)
    href: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def agree(self) -> bool:
        return "dom" in self.sources and "ocr" in self.sources

    def public(self) -> dict[str, Any]:
        return {"element_id": self.element_id, "kind": self.kind, "text": self.text[:120], "box": self.box,
                "point": list(self.point) if self.point else None, "score": round(min(1.0, self.score), 3),
                "sources": self.sources, "href": self.href,
                "grid_cell": cell_of(*self.point) if self.point else None, "evidence": self.evidence}


def _element_texts(e: dict[str, Any]) -> list[str]:
    return [t for t in (e.get("text"), e.get("label"), e.get("placeholder"), e.get("name"), e.get("id_attr"))
            if t]


def _ocr_inside(box: Box, ocr_boxes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OCR words/lines that lie (mostly) inside an element box, in reading order."""
    hits = [o for o in ocr_boxes if inside_ratio(o["box"], box) >= 0.6]
    hits.sort(key=lambda o: (round(o["box"][1] / 8), o["box"][0]))
    return hits


def fuse(target: str, elements: list[dict[str, Any]], ocr_boxes: list[dict[str, Any]] | None = None, *,
         purpose: str = "click", limit: int = 12) -> list[Candidate]:
    """Rank candidates for ``target``. ``purpose`` is "click" or "type" (prefers fields)."""
    ocr_boxes = ocr_boxes or []
    want = TYPE_KINDS if purpose == "type" else CLICK_KINDS
    core, hints = clean_target(target)

    def sim(t: str | None) -> float:  # the raw description or just its label words, whichever matches better
        return max(text_similarity(target, t), text_similarity(core, t) if core else 0.0)

    cands: list[Candidate] = []
    used_ocr: set[int] = set()
    for e in elements:
        texts = _element_texts(e)
        dom_score = max((sim(t) for t in texts), default=0.0)
        box = e.get("box")
        on_screen = bool(e.get("visible") and e.get("in_viewport") and box)
        ocr_score, ocr_text, ocr_conf = 0.0, "", 0.0
        if box and on_screen and ocr_boxes:
            inside = _ocr_inside(box, ocr_boxes)
            if inside:
                lines = [o for o in inside if o.get("level") == "line"]
                ocr_text = " ".join(o["text"] for o in (lines or inside))[:200]
                # Whole recognised text of the element; single word boxes only when the element IS one word box.
                ocr_score = sim(ocr_text) if len(inside) > 1 else max(sim(ocr_text), sim(inside[0]["text"]))
                ocr_conf = max(float(o.get("conf", 0.0)) for o in inside)
                if ocr_score >= 0.6:
                    used_ocr.update(id(o) for o in inside)
        best = max(dom_score, ocr_score)
        if best < 0.4:
            continue
        score = 0.62 * dom_score + 0.30 * ocr_score
        if dom_score < 0.4 <= ocr_score:  # icon/odd DOM text but the pixels say it
            score = 0.25 + 0.45 * ocr_score
        if dom_score >= 0.7 and ocr_score >= 0.7:
            score += 0.08  # DOM and OCR agree
        kind = e.get("kind") or ""
        score += 0.04 if kind in want else -0.08
        if hints:  # "...link" / "...button" in the request
            score += 0.05 if kind in hints else -0.03
        if "source" in (e.get("sources") or []):
            score += 0.02
        if on_screen:
            score += 0.04
            if e.get("covered"):
                score -= 0.10
        elif e.get("visible"):
            score -= 0.04  # scrolled out of view: clickable after scrolling
        else:
            score -= 0.22  # hidden / only in the page source
        if e.get("disabled"):
            score -= 0.15
        sources = list(e.get("sources") or [])
        if ocr_score >= 0.6:
            sources.append("ocr")
        evidence: dict[str, Any] = {"dom": {"score": round(dom_score, 3), "text": (texts[0] if texts else "")[:120]}}
        if e.get("line"):
            evidence["source"] = {"line": e["line"]}
        if ocr_text:
            evidence["ocr"] = {"score": round(ocr_score, 3), "text": ocr_text[:120], "conf": round(ocr_conf, 3)}
        cands.append(Candidate(element_id=e.get("id"), kind=kind, text=(texts[0] if texts else ocr_text)[:160],
                               box=list(box) if box else None, point=center(box) if (box and on_screen) else None,
                               score=max(0.0, score), sources=sources,  # uncapped for ranking
                               href=e.get("href") or e.get("action_url"), evidence=evidence))
    # OCR-only text (canvas/image UIs, or DOM text the scanner could not read)
    for o in ocr_boxes:
        if id(o) in used_ocr:
            continue
        osim = sim(o["text"])
        if osim < 0.6:
            continue
        box = list(o["box"])
        if any(c.box and iou(c.box, box) > 0.3 for c in cands):
            continue
        score = 0.15 + 0.55 * osim + 0.1 * min(1.0, float(o.get("conf", 0.5)))
        cands.append(Candidate(element_id=None, kind="text", text=o["text"][:160], box=box, point=center(box),
                               score=min(1.0, score), sources=["ocr"],
                               evidence={"ocr": {"score": round(osim, 3), "text": o["text"][:120],
                                                 "conf": round(float(o.get("conf", 0)), 3),
                                                 "engines": o.get("engines") or [o.get("engine")]}}))
    # Rank on the uncapped score; exact label matches win ties ("History" beats "View history").
    cands.sort(key=lambda c: (round(c.score, 4), text_score(c)), reverse=True)
    return cands[:limit]


def text_score(c: Candidate) -> float:
    """How well the candidate's own text (DOM or OCR) matched the request."""
    ev = c.evidence or {}
    return max(float((ev.get("dom") or {}).get("score", 0.0)), float((ev.get("ocr") or {}).get("score", 0.0)))


def is_ambiguous(cands: list[Candidate], *, margin: float = 0.08, floor: float = 0.62) -> bool:
    if not cands:
        return False
    # A near-exact label match is not ambiguous unless another ON-SCREEN control carries the same label (hidden /
    # source-only duplicates such as a numbered heading "2 History" cannot be clicked anyway).
    if text_score(cands[0]) >= 0.9 and not any(text_score(c) >= 0.9 and c.point is not None for c in cands[1:]):
        return False
    top = cands[0].score
    if top < floor:
        return True
    return len(cands) > 1 and cands[1].score >= top - margin


def confidence(c: Candidate) -> float:
    conf = c.score
    if c.agree:
        conf = max(conf, min(0.99, 0.6 + 0.4 * c.score))
    return round(min(0.99, conf), 2)


def describe(c: Candidate, conf: float | None = None) -> str:
    """Terminal wording: "'New repository' (DOM+OCR agree, 0.93)"."""
    conf = confidence(c) if conf is None else conf
    if c.agree:
        how = "DOM+OCR agree"
    elif "vision" in c.sources:
        how = "Gemma vision pick"
    elif c.sources == ["ocr"]:
        how = "OCR only"
    elif "dom" in c.sources and "source" in c.sources:
        how = "DOM+source"
    else:
        how = "+".join(c.sources) or "?"
    return f"'{c.text[:60]}' ({how}, {conf:.2f})"


# ------------------------------------------------------------------------------------------ safety
_IRREVERSIBLE: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"\b(create|make)\b.{0,20}\b(repository|repo)\b"), "creates a repository", "medium"),
    (re.compile(r"\bcommit\b"), "commits changes", "medium"),
    (re.compile(r"\b(delete|remove|erase|destroy|deactivate|wipe|terminate|close account)\b"), "deletes something",
     "high"),
    (re.compile(r"\b(buy|purchase|place (your )?order|checkout|check out|pay|payment|confirm order|complete order|"
                r"subscribe|donate|add payment|proceed to pay)\b"), "spends money", "high"),
    (re.compile(r"\b(transfer|withdraw|wire|send money)\b"), "moves money", "high"),
    (re.compile(r"\b(send|post|publish|tweet|reply|comment|submit (order|payment|application|review))\b"),
     "sends or publishes something", "medium"),
    (re.compile(r"\b(merge|push|deploy|release|archive this|transfer ownership)\b"), "changes a project", "medium"),
    (re.compile(r"\b(create account|sign up|register)\b"), "creates an account", "medium"),
    (re.compile(r"\b(block|report|unfollow|leave group|uninstall|install)\b"), "changes an account", "medium"),
    (re.compile(r"\b(confirm|authorize|grant access|allow access)\b"), "confirms an action", "medium"),
]
_HARMLESS = re.compile(r"\b(cookie|cookies|search|cancel|close|dismiss|preview|learn more|read more|show more|"
                       r"sign in|log in|login|next|back|filter|sort)\b")


def irreversible_reason(text: str | None, *, kind: str = "", form_action: str | None = None,
                        form_method: str | None = None) -> tuple[str, str] | None:
    """(reason, risk) when clicking this element changes something that cannot be undone, else None."""
    t = norm_text(text)
    if not t:
        if form_method == "post" and form_action and re.search(r"(delete|destroy|checkout|order|payment|purchase)",
                                                                form_action.lower()):
            return "submits a destructive or paying form", "high"
        return None
    harmless = bool(_HARMLESS.search(t))
    for rx, reason, risk in _IRREVERSIBLE:
        if rx.search(t):
            if harmless and risk != "high":
                return None  # "Accept cookies", "Sign in to comment", "Cancel"...
            return reason, risk
    if kind == "submit" and form_method == "post" and form_action and re.search(
            r"(delete|destroy|checkout|order|payment|purchase)", form_action.lower()):
        return "submits a destructive or paying form", "high"
    return None
