"""CSS selectors for "Hide element": building stable ones for a clicked element and making any selector safe to inject.

:func:`sanitize` is the gate every rule passes before it is stored and again before it is injected. It does not filter
text: it *parses* the selector with a small strict grammar (types, ``#id``, ``.class``, ``[attr op "value"]``, a few
structural pseudo-classes, combinators) and writes it out again from what it understood, with every unusual character
escaped. Anything else - braces, ``;``, ``@``, ``<``, comments, unknown functions, unbalanced brackets - is refused,
so a selector can never close its style rule or start another one.

:func:`build` turns what the page said about the clicked element and its ancestors into candidates, best first: ids and
test ids, then classes that look hand-written (generated ones like ``css-1q2w3e`` and state or utility classes are
skipped), then the same below the nearest named ancestor. ``:nth-of-type`` is only ever added to a selector that also
has a name in it - never a position alone. The browser then counts the matches of each (element_blocker.py).
"""

from __future__ import annotations

from typing import Any

import regex

__all__ = ["SelectorRefused", "build", "normal_site", "sanitize", "stable_class", "stable_id"]

MAX_SELECTOR = 600
MAX_PARTS = 12  # compound selectors in one selector


class SelectorRefused(ValueError):
    """Not a selector a rule may use; the message is safe to show."""


# ------------------------------------------------------------------------------------------------ sanitising
_NAME = regex.compile(r"-?(?:[A-Za-z_\u00a0-\U0010ffff]|\\[0-9A-Fa-f]{1,6} ?|\\[^\n0-9A-Fa-f])"
                      r"(?:[\w\-\u00a0-\U0010ffff]|\\[0-9A-Fa-f]{1,6} ?|\\[^\n0-9A-Fa-f])*|--[\w\-]+", regex.ASCII)
_ESCAPE = regex.compile(r"\\(?:([0-9A-Fa-f]{1,6}) ?|([^\n]))")
_STRING = regex.compile(r"\"((?:[^\"\\\n]|\\[^\n])*)\"|'((?:[^'\\\n]|\\[^\n])*)'")
_WS = regex.compile(r"[ \t]+")
_NTH = regex.compile(r"\s*(?:(\d{1,4})|(odd|even)|(\d{0,3})n(?:\s*\+\s*(\d{1,4}))?)\s*\)", regex.I)
_SIMPLE_PSEUDO = {"first-child", "last-child", "only-child", "first-of-type", "last-of-type", "only-of-type", "empty"}
_NTH_PSEUDO = {"nth-child", "nth-last-child", "nth-of-type", "nth-last-of-type"}
_NESTED_PSEUDO = {"not", "has"}
_OPERATORS = ("~=", "|=", "^=", "$=", "*=", "=")
#: Hiding one of these hides the whole page.
_WHOLE_PAGE = {"html", "body", "head", "*", ":root"}


def _unescape(raw: str) -> str:
    def one(m: regex.Match[str]) -> str:
        if m.group(1):
            code = int(m.group(1), 16)
            return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else "\ufffd"
        return m.group(2)

    return _ESCAPE.sub(one, raw)


def _ident(value: str) -> str:
    """``value`` written as a CSS identifier; everything but letters, digits, ``-`` and ``_`` is hex-escaped."""
    out = []
    for i, ch in enumerate(value):
        plain = ch.isascii() and (ch.isalnum() or ch in "-_")
        starts_bad = ch.isdigit() and (i == 0 or (i == 1 and value[0] == "-"))
        out.append(ch if plain and not starts_bad and value != "-" else f"\\{ord(ch):x} ")
    return "".join(out)


def _string(value: str) -> str:
    """``value`` as a double-quoted CSS string that holds nothing but plain characters and hex escapes."""
    return '"' + "".join(ch if ch.isprintable() and ch not in "\"\\<>{};" else f"\\{ord(ch):x} "
                         for ch in value) + '"'


class _Parser:
    def __init__(self, text: str) -> None:
        self.s, self.i, self.parts = text, 0, 0

    def fail(self, why: str = "") -> SelectorRefused:
        return SelectorRefused(why or f"This is not a plain CSS selector (problem at character {self.i + 1}).")

    def name(self) -> str:
        m = _NAME.match(self.s, self.i)
        if not m:
            raise self.fail()
        self.i = m.end()
        return _unescape(m.group(0))

    def space(self) -> bool:
        m = _WS.match(self.s, self.i)
        if m:
            self.i = m.end()
        return bool(m)

    def attribute(self) -> tuple[str, bool]:
        """``[name op "value"]`` and whether it names something (``[class]`` alone matches nearly everything)."""
        self.i += 1  # [
        self.space()
        name = self.name()
        if not regex.fullmatch(r"[A-Za-z][\w.-]*", name, regex.ASCII):
            raise self.fail("Attribute names may only hold letters, digits, dots and dashes.")
        self.space()
        out = f"[{name.lower() if name.isascii() else name}"
        op = next((o for o in _OPERATORS if self.s.startswith(o, self.i)), None)
        if op:
            self.i += len(op)
            self.space()
            m = _STRING.match(self.s, self.i)
            if m:
                self.i = m.end()
                value = _unescape(m.group(1) if m.group(1) is not None else m.group(2))
            else:
                value = self.name()
            least = 3 if op in ("^=", "$=", "*=") else 1
            if not least <= len(value) <= 200:
                raise self.fail(f"The attribute value must have {least} to 200 characters.")
            out += f"{op}{_string(value)}"
            if self.space() and self.s[self.i:self.i + 1] in ("i", "I"):
                self.i += 1
                out += " i"
                self.space()
        if self.s[self.i:self.i + 1] != "]":
            raise self.fail()
        self.i += 1
        return out + "]", bool(op)

    def pseudo(self, depth: int) -> str:
        self.i += 1  # :
        m = regex.compile(r"[a-z-]+", regex.I).match(self.s, self.i)
        name = m.group(0).lower() if m else ""
        if name in _SIMPLE_PSEUDO:
            self.i = m.end()
            if self.s[self.i:self.i + 1] == "(":
                raise self.fail()
            return f":{name}"
        if name not in _NTH_PSEUDO | _NESTED_PSEUDO or self.s[m.end():m.end() + 1] != "(":
            raise self.fail(f"“:{name or '?'}” cannot be used here.")
        self.i = m.end() + 1
        if name in _NTH_PSEUDO:
            n = _NTH.match(self.s, self.i)
            if not n:
                raise self.fail()
            self.i = n.end()
            number, word, step, offset = n.groups()
            return f":{name}({number or (word or '').lower() or f'{step}n' + (f'+{offset}' if offset else '')})"
        if depth >= 2:
            raise self.fail("Too many nested brackets.")
        self.space()
        relative = ""
        if name == "has" and self.s[self.i:self.i + 1] in (">", "+", "~"):
            relative = f"{self.s[self.i]} "
            self.i += 1
        inner = self.selector(depth + 1)[0]
        if self.s[self.i:self.i + 1] != ")":
            raise self.fail()
        self.i += 1
        return f":{name}({relative}{inner})"

    def compound(self, depth: int) -> tuple[str, bool]:
        """One element's part, and whether it names the element (a type, a position, ``:not()`` or ``:has()`` alone
        does not: those match wrappers around the whole page)."""
        self.parts += 1
        if self.parts > MAX_PARTS:
            raise self.fail(f"At most {MAX_PARTS} parts are allowed.")
        out, named = "", False
        start = self.s[self.i:self.i + 1]
        if start == "*":
            self.i += 1
            out = "*"
        elif start and start not in "#.[:":
            out = self.name().lower()
            if not regex.fullmatch(r"[a-z][a-z0-9-]*", out):
                raise self.fail()
        while (ch := self.s[self.i:self.i + 1]) and ch in "#.[:":
            if ch in "#.":
                self.i += 1
                out += ch + _ident(self.name())
                named = True
            elif ch == "[":
                piece, says = self.attribute()
                out += piece
                named = named or says
            else:
                out += self.pseudo(depth)
        if not out:
            raise self.fail()
        return out, named

    def selector(self, depth: int = 0) -> tuple[str, str, bool]:
        """(text, the last compound, whether any part is named)."""
        self.space()
        last, named = self.compound(depth)
        out = last
        while True:
            spaced = self.space()
            ch = self.s[self.i:self.i + 1]
            if not ch or ch == ")":
                return out, last, named
            if ch in ">+~":
                self.i += 1
                self.space()
                joint = f" {ch} "
            elif spaced:
                joint = " "
            else:
                raise self.fail()
            last, more = self.compound(depth)
            named = named or more
            out += joint + last


def sanitize(selector: Any) -> str:
    """The selector in its safe, canonical form; :class:`SelectorRefused` for anything that is not a plain selector,
    that would hide the whole page, or that only says where an element stands (``div > p:nth-child(3)``)."""
    text = str(selector or "").strip()
    if not text:
        raise SelectorRefused("The selector is empty.")
    if len(text) > MAX_SELECTOR:
        raise SelectorRefused(f"The selector is too long (at most {MAX_SELECTOR} characters).")
    parser = _Parser(text)
    out, last, named = parser.selector()
    if parser.i != len(text):
        raise parser.fail("Only one plain CSS selector is allowed.")
    if len(out) > MAX_SELECTOR:
        raise SelectorRefused("The selector is too long.")
    if last in _WHOLE_PAGE or regex.match(r"(?:html|body|head)(?![\w-])", last):
        raise SelectorRefused("This would hide the whole page.")
    if not named:
        raise SelectorRefused("The selector needs a name (an id, a class or an attribute), not only tags or positions.")
    return out


def normal_site(host: Any) -> str:
    """The site a rule belongs to: the host name without ``www.`` ("" when it is not a host name)."""
    site = str(host or "").strip().rstrip(".").lower()
    if not site.isascii():
        try:
            site = site.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
    site = site.removeprefix("www.")
    return site if regex.fullmatch(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", site) and ".." not in site else ""


# ------------------------------------------------------------------------------------------------ what is stable?
_STATE = regex.compile(r"^(?:(?:is|has|js|ng|v|x)-.*|active|current|selected|open(?:ed)?|closed|show(?:n)?|hide|hidden|"
                       r"visible|invisible|loading|loaded|lazy(?:load(?:ed)?)?|focus(?:ed)?|hover|pressed|disabled|"
                       r"enabled|expanded|collapsed|animat\w*|fade\w*|in|out|on|off|first|last|odd|even|clearfix)$",
                       regex.I)
_UTILITY = regex.compile(
    r"^(?:-?(?:[mp][trblxyse]?|gap|space|inset|top|left|right|bottom|z|w|h|min|max|size|basis|order|col|row|cols|rows|"
    r"text|font|leading|tracking|bg|border|rounded|shadow|opacity|flex|grid|items|justify|self|content|place|"
    r"overflow|d|float|align|position|cursor|transition|duration|ease|scale|rotate|translate|ring|divide|from|to|via|"
    r"fill|stroke|object|aspect|line-clamp|whitespace|break|select|pointer-events|sr|container|fw|fs|lh|g|gx|gy|"
    r"offset|rounded)-[\w./%\[\]#()-]+|flex|grid|block|inline|inline-block|inline-flex|hidden|table|contents|relative|"
    r"absolute|fixed|sticky|static|truncate|uppercase|lowercase|capitalize|italic|underline|antialiased|container|row|"
    r"col|group|peer|border|rounded|shadow|ring|transition|grow|shrink|w-full|h-full)$", regex.I)
_TEST_ATTRS = ("data-testid", "data-test-id", "data-test", "data-qa", "data-cy", "data-component", "data-ad-slot",
               "data-ad-name", "data-widget", "data-module")
_TEXT_ATTRS = ("itemprop", "name", "aria-label", "role")


def _random_looking(token: str) -> bool:
    """Generated names: hashes (``css-1q2w3e``, ``sc-bdVaJa``, ``_3xK9z``), counters (``ember123``), UUID parts."""
    if regex.search(r"\d{3,}|[0-9a-f]{8,}", token, regex.I):
        return True
    for part in regex.split(r"[-_]+", token):
        digits = sum(c.isdigit() for c in part)
        letters = sum(c.isalpha() for c in part)
        if digits and letters and len(part) >= 5 and not regex.fullmatch(r"[A-Za-z]{3,}\d{1,2}(?:[a-z]{3,})?", part):
            return True
        if len(part) >= 5 and regex.search(r"[a-z][A-Z]", part):
            words = regex.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", part)  # camelCase has real words in it
            if len(words) > 2 and sum(map(len, words)) / len(words) < 2.6:
                return True
        if len(part) >= 5 and letters >= 5 and not regex.search(r"[aeiouy]", part, regex.I):
            return True
    return bool(regex.match(r"^(?:css|sc|jsx|jss|emotion|styled|svelte)-", token, regex.I)) or token.startswith("_")


def stable_class(name: str) -> bool:
    return bool(2 <= len(name) <= 60 and ":" not in name and not _STATE.match(name) and not _UTILITY.match(name)
                and not _random_looking(name))


def stable_id(name: str) -> bool:
    return bool(name and len(name) <= 80 and not regex.match(r"^(?::|radix-|react-|headlessui-|mui-|yui_)", name)
                and not regex.search(r"\s", name) and not _random_looking(name))


def _stable_text(value: str) -> bool:
    return bool(value and len(value) <= 60 and not regex.search(r"\d", value))


# ------------------------------------------------------------------------------------------------ building
def _classes(node: dict[str, Any]) -> list[str]:
    good = [c for c in node.get("classes") or [] if isinstance(c, str) and stable_class(c)]
    return sorted(dict.fromkeys(good), key=lambda c: (-min(len(c), 24), good.index(c)))


def _names(node: dict[str, Any]) -> list[str]:
    """Selectors that name this element by itself, best first (without any position)."""
    tag = str(node.get("tag") or "").lower()
    tag = tag if regex.fullmatch(r"[a-z][a-z0-9-]*", tag) else "*"
    attrs = {k: v for k, v in (node.get("attrs") or {}).items() if isinstance(v, str) and v}
    ident = str(node.get("id") or "")
    out = []
    if stable_id(ident):
        out.append(f"#{_ident(ident)}")
    for key in _TEST_ATTRS:
        value = attrs.get(key, "")
        if value and len(value) <= 80 and not _random_looking(value):
            out.append(f"{tag}[{key}={_string(value)}]")
    prefix = regex.match(r"^([A-Za-z][A-Za-z]*(?:[-_][A-Za-z]+)*[-_]?)(?=[-_./]?\d)", ident)
    if prefix and not stable_id(ident) and len(prefix.group(1)) >= 5 and not _random_looking(prefix.group(1)):
        out.append(f"{tag}[id^={_string(prefix.group(1))}]")  # "google_ads_iframe_12" keeps its meaning without 12
    classes = _classes(node)
    if classes:
        out.append(tag + "".join(f".{_ident(c)}" for c in classes[:3]))
        if len(classes) > 1:
            out.append(f"{tag}.{_ident(classes[0])}")
    for key in _TEXT_ATTRS:
        value = attrs.get(key, "")
        if _stable_text(value) and not (key == "role" and value in ("button", "link", "presentation", "none")):
            out.append(f"{tag}[{key}={_string(value)}]")
    return out


def build(chain: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Candidate selectors for ``chain`` (the clicked element first, then its ancestors: ``{tag, id, classes, attrs,
    nth, same}``): ``{"this": [...], "similar": [...]}``, best first, every one already sanitised. The caller keeps
    the first that matches the element and - for "this" - nothing else."""
    if not chain:
        return {"this": [], "similar": []}
    target, above = chain[0], chain[1:10]
    tag = str(target.get("tag") or "").lower()
    own = _names(target)
    anchors = [(depth, name) for depth, node in enumerate(above, 1) for name in _names(node)[:2]][:8]
    this = list(own)
    for _, anchor in anchors:
        this += [f"{anchor} {name}" for name in own]

    def step(node: dict[str, Any]) -> str:
        """The element as a child: its best class (or tag), with its position when it has look-alike siblings."""
        name = next((n for n in _names(node) if not n.startswith("#")), None) or str(node.get("tag") or "*").lower()
        position = int(node.get("nth") or 0)
        return f"{name}:nth-of-type({position})" if position and int(node.get("same") or 1) > 1 else name

    for depth, anchor in anchors:  # named ancestor > ... > element: positions only below a name
        path = " > ".join(step(node) for node in reversed(chain[:depth]))
        this.append(f"{anchor} > {path}")
    if own and not own[0].startswith("#") and int(target.get("same") or 1) > 1:
        this.append(f"{own[0]}:nth-of-type({int(target.get('nth') or 1)})")

    similar: list[str] = []
    for depth, node in enumerate(chain[:5]):  # the element itself, else the repeated item (card, row) around it
        names = [n for n in _names(node) if not n.startswith("#")]
        if int(node.get("same") or 1) < 2 and (depth or not names):
            continue  # an ancestor counts only when it is one of several look-alikes, never a page's layout box
        near = [a for d, a in anchors if d > depth][:2]
        similar += [f"{a} {n}" for a in near for n in names[:2]] + names[:2]
        if not names and int(node.get("same") or 1) >= 2 and depth + 1 < len(chain):
            similar += [f"{a} > {str(node.get('tag') or '').lower()}" for d, a in anchors if d == depth + 1]
    return {"this": _clean(this), "similar": _clean(similar, skip={tag})}


def _clean(candidates: list[str], *, skip: set[str] | None = None, keep: int = 24) -> list[str]:
    out: list[str] = []
    for text in candidates:
        try:
            safe = sanitize(text)
        except SelectorRefused:
            continue
        if safe not in out and safe not in (skip or set()):
            out.append(safe)
        if len(out) >= keep:
            break
    return out
