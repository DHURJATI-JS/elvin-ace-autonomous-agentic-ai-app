"""``math.calculate``, ``math.convert``, ``math.count``, ``math.facts``: exact answers to sums, unit conversions,
counting and questions about whole numbers and weekdays (app/services/exact.py). Which messages they answer is in the
skill skills/builtin/quick-math.md."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.services import exact
from app.skills.tools import FLOWS, PUBLIC, READ, Flow, ToolContext, tool


def _exact(work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return {"ok": True, **work()}
    except exact.NotExact as exc:
        return {"ok": False, "retryable": False, "error": str(exc)}


@tool("math.calculate", "Work out a sum exactly: + - * / ^ brackets, percent ('15% of 240', '240 + 19%'), roots, "
                        "factorials, 'round 3.14159 to two decimals'. Use it for every calculation, never do it in "
                        "your head.", category="math", params={
          "type": "object", "additionalProperties": False, "required": ["expression"],
          "properties": {"expression": {"type": "string", "minLength": 1, "maxLength": 300}}})
async def math_calculate(ctx: ToolContext, expression: str) -> dict[str, Any]:
    return _exact(lambda: exact.calculate(expression))


@tool("math.convert", "Convert an amount from one unit to another: length, weight, volume, area, time, speed, data, "
                      "energy, temperature ('miles' to 'km', 'F' to 'C'). Not for currencies.", category="math",
      params={
          "type": "object", "additionalProperties": False, "required": ["value", "unit", "to"],
          "properties": {"value": {"type": ["number", "string"], "maxLength": 40},
                         "unit": {"type": "string", "minLength": 1, "maxLength": 40},
                         "to": {"type": "string", "minLength": 1, "maxLength": 40}}})
async def math_convert(ctx: ToolContext, value: Any, unit: str, to: str) -> dict[str, Any]:
    return _exact(lambda: exact.convert(value, unit, to))


@tool("math.count", "Count in a text: how often a letter or word is in it (what), or without `what` its words, letters "
                    "and characters.", category="math", params={
          "type": "object", "additionalProperties": False, "required": ["text"],
          "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 200000},
                         "what": {"type": "string", "maxLength": 60}}})
async def math_count(ctx: ToolContext, text: str, what: str = "") -> dict[str, Any]:
    return _exact(lambda: exact.count(text, what))


@tool("math.facts", "Answer a question about whole numbers or weekdays exactly: is it prime, even, odd, divisible by, "
                    "a perfect square; (prime) factors; greatest common divisor, least common multiple; primes up "
                    "to; the weekday some days after or before another.", category="math", params={
          "type": "object", "additionalProperties": False, "required": ["question"],
          "properties": {"question": {"type": "string", "minLength": 3, "maxLength": 300}}})
async def math_facts(ctx: ToolContext, question: str) -> dict[str, Any]:
    return _exact(lambda: exact.facts(question))


for _name in ("math.calculate", "math.convert", "math.count", "math.facts"):
    FLOWS.setdefault(_name, Flow(PUBLIC, READ))  # they only see what is in the message
