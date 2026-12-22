"""A chart of the figures in a message: "make a bar chart of these sales: Jan 10, Feb 15, Mar 8".

The model was asked to plan it and answered "I lack the ability to generate charts" (training, 2026-12-20). The figures
are all there, so the chart needs no model. :func:`chart_steps` is a quick step of the skill excel-analyst."""

from __future__ import annotations

from typing import Any

import regex as re

from app.services import table_values as tv

__all__ = ["chart_steps"]

_ASK = re.compile(r"\b(?:(?P<kind>bar|column|line|pie|doughnut|donut|area)[\s-]+)?"
                  r"(?:charts?|graphs?|plots?|diagrams?)\b(?P<of>[^:\n]{0,140}?)(?::|\s-\s)\s*(?P<data>.{3,3000})$",
                  re.I | re.S)
#: "plot my weight: 80, 79, 78": the verb is the only word for it
_VERB = re.compile(r"^\W*(?:please\s+)?(?:plot|graph|chart)\s+", re.I)
_ONLY_VERB = re.compile(r"^(?P<of>[^:\n]{1,140}?):\s*(?P<data>.{3,3000})$", re.I | re.S)
_KINDS = {"column": "bar", "donut": "doughnut"}
_SMALL = re.compile(r"^(?:of|for|with|showing|about|from|on|comparing|these|those|this|that|my|our|the|following|here|"
                    r"data|numbers?|figures?|values?|is|are|per|please)\b[\s,]*", re.I)
_PLAIN = re.compile(r"-?\d+(?:[.,]\d+)?")


def _title(words: str) -> str:
    name = " ".join(words.split()).strip(" ,.")
    while (shorter := _SMALL.sub("", name)) != name:
        name = shorter
    return (name[0].upper() + name[1:])[:80] if name else "Chart"


def _figures(data: str) -> tuple[list[str], list[float], bool] | None:
    """(labels, values, "with labels of their own")"""
    items = tv.parse_items(data)
    if items and len(items) > 1:
        values = [tv.read_money(i.amount)[0] for i in items]
        return ([i.label[:60] for i in items], [float(v) for v in values], True) if None not in values else None
    plain = [p.strip() for p in re.split(r"[,;\s]+(?:and\s+)?", data.strip(" .")) if p.strip()]
    if len(plain) > 1 and all(_PLAIN.fullmatch(p) for p in plain):  # "80, 79, 78"
        return [str(n) for n in range(1, len(plain) + 1)], [float(p.replace(",", ".")) for p in plain], False
    return None


def _number(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def chart_steps(text: str) -> list[tuple[str, dict[str, Any], str]]:
    """``[("viz.create", arguments, why)]``, or nothing when the message does not hold the figures."""
    rest = _VERB.sub("", text or "")
    m = _ASK.search(rest) or (_ONLY_VERB.match(rest) if rest != (text or "") else None)
    found = _figures(m.group("data").strip().rstrip(".")) if m is not None else None
    if m is None or found is None:
        return []
    labels, values, named = found
    kind = (m.groupdict().get("kind") or ("bar" if named else "line")).lower()
    title = _title(m.group("of"))
    top, low = max(range(len(values)), key=values.__getitem__), min(range(len(values)), key=values.__getitem__)
    chart = {"type": _KINDS.get(kind, kind), "title": title, "labels": labels,
             "datasets": [{"label": title, "data": values}], "begin_at_zero": True}
    insight = (f"Highest: {labels[top]} ({_number(values[top])}). Lowest: {labels[low]} ({_number(values[low])}). "
               f"Total: {_number(sum(values))}.") if named else \
        f"From {_number(values[0])} to {_number(values[-1])}. Highest {_number(values[top])}, lowest " \
        f"{_number(values[low])}."
    return [("viz.create", {"title": title, "chart": chart, "insight": insight}, "draw the chart")]
