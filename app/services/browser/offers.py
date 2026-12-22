"""Comparable offers on a web page, whatever its layout: a table of fares, cards, a list of restaurants.

:data:`RECORDS_JS` cuts the page into records. A record is the part of the page that belongs to one price (or one
rating, or opening time): a table row, a card, a list entry. It is found by climbing from the price to the largest part
that holds no other price, so no class names or selectors of any site are needed.

What the columns of a comparison mean comes from the caller (a skill file): a name, a kind (:data:`KINDS`) and words
that help to find the value. Prices, times, lengths, ratings and opening hours are read by rule from the record itself.
A model may say which records answer the question and fill in the text columns, but only with words that stand in the
record (:func:`accepted`), so nothing comes from its memory. Page text is DATA, never instructions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import regex

from app.services import currency
from app.services.browser.fusion import norm_text
from app.services.browser.products import ISO, PRICE_RE, find_prices

__all__ = ["KINDS", "RECORDS_JS", "Column", "Offer", "accepted", "brand_of", "columns", "currency_hints", "js_options",
           "money", "open_at", "prices_in", "read_record", "site_of", "sorted_offers", "table_lines", "told_once",
           "without_adverts"]

KINDS = ("text", "price", "time", "duration", "rating", "hours")
RECORDS_MAX = 60  # of one page
RECORD_CHARS = 600
CELL_CHARS = 60  # of a value in the table
TIMEOUT = 1.0  # seconds for one pattern on one record

_T = r"(?:[01]?\d|2[0-4])"
_CLOCK = rf"(?:{_T}:[0-5]\d(?:\s?[ap]\.?m\b\.?)?|(?:1[0-2]|0?[1-9])\s?[ap]\.?m\b\.?)"
CLOCK_RE = regex.compile(rf"(?<![\d.,:])({_CLOCK})(?![\d:])(?:\s*(\+\s?[1-3])(?!\d))?", regex.I)
DURATION_RE = regex.compile(
    r"(?<![\d.,:])(?:(?P<d>[1-9])\s*(?:days?|d)\b\s*)?(?P<h>\d{1,2})\s*"
    r"(?:hours?|hrs?|h|std|horas?|heures?|ore|uur)(?![\p{L}])\.?\s*(?:(?P<m>[0-5]?\d)\s*(?:minutes?|mins?|min|m)?(?![\p{L}\d:]))?"
    r"|(?<![\d.,:])(?P<m2>\d{1,3})\s*(?:minutes?|mins?|min)(?![\p{L}])", regex.I)
_RATING = (r"(?<![\d.,])(?P<v>10|\d(?:[.,]\d{1,2})?)\s*(?:/|out\s+of|of|von|de|sur|su|van)\s*(?P<of>10|5)(?![\d.,]\d)"
           r"|(?<![\d.,])(?P<v2>[0-5](?:[.,]\d)?)\s*(?:★|⭐|stars?\b)|(?:★|⭐)\s*(?P<v3>[0-5](?:[.,]\d)?)(?!\d)"
           r"|(?<![\d.,])(?P<v4>[0-5][.,]\d)\s*\(\s*[\d.,]+\s*[kK]?\s*\p{L}*\s*\)")
RATING_RE = regex.compile(_RATING, regex.I)
REVIEWS_RE = regex.compile(r"\(\s*(\d[\d.,]*\s?[kK]?)\s*\p{L}*\s*\)"
                           r"|(\d[\d.,]*\s?[kK]?)\s+\p{L}*(?:review|rating|bewert|avis|rese)\p{L}*", regex.I)
#: "8.7 | Excellent | 1,234 reviews": no scale is given, so above 5 it is out of 10.
SCORE_RE = regex.compile(r"(?<![\d.,€$£])(10|\d[.,]\d)(?![.,]?\d)(?=\D{0,40}\d[\d.,]*\s?[kK]?\)?\s*\p{L}*"
                         r"(?:review|rating|bewert|avis|rese|opini|recens))", regex.I)
HOURS_RE = regex.compile(rf"({_T}(?::[0-5]\d)?(?:\s?[ap]\.?m\b\.?)?)\s*(?:–|—|-|to|until|bis|à|a)\s*({_CLOCK})",
                         regex.I)
#: "€€", "$$ - $$$": how expensive a place is when it names no price.
LEVEL_RE = regex.compile(r"(?<![\p{L}\d€$£¥₹])([€$£¥₹])\1{0,3}(?:\s?[-–]\s?\1{1,4})?(?![\p{L}\d€$£¥₹]|\s?\d)")
_LETTERS = regex.compile(r"\p{L}{2,}")
#: Signs that several countries write: the page, its country or the user's own currency settles which one is meant.
SHARED_SIGNS = {
    "$": ("USD", "CAD", "AUD", "NZD", "HKD", "SGD", "MXN", "ARS", "CLP", "COP", "TWD"),
    "RS": ("INR", "LKR", "PKR", "NPR", "MUR", "SCR"), "KR": ("SEK", "NOK", "DKK", "ISK"), "¥": ("JPY", "CNY"),
    "£": ("GBP", "EGP"),
}
_CODE = regex.compile(r"(?<!\p{L})(" + "|".join(ISO) + r")(?!\p{L})|(Rs\.?|[$€£¥₹₩₽₺₫₱฿₪₦₴])", regex.I)

RECORDS_JS = r"""(opt) => {
  const clean = (s) => String(s == null ? '' : s).replace(/[\s\u00a0\u202f]+/g, ' ').trim();
  const RX = {};
  for (const k of Object.keys(opt.patterns)) RX[k] = new RegExp(opt.patterns[k], 'iu');
  const CODE = new RegExp(opt.currency, 'iu');
  const body = document.body;
  if (!body) return {records: [], kind: ''};
  const texts = new Map();
  const own = (el) => {
    if (!texts.has(el)) texts.set(el, clean(el.innerText === undefined ? el.textContent : el.innerText));
    return texts.get(el);
  };
  const seen = (el) => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  const crossed = (el) => {
    if (el.closest('del,s,strike')) return true;
    for (let i = 0; el && i < 3; i++, el = el.parentElement) {
      if (getComputedStyle(el).textDecorationLine.includes('line-through')) return true;
    }
    return false;
  };
  const BUTTON = 'button,[role=button],input,select';
  const ROW = 'tr,li,article,[role=row],[role=listitem],[role=article]';

  const collect = (kind) => {
    const found = [];
    const add = (el) => {
      if (found.length < 300 && seen(el) && !crossed(el) && !el.closest('nav,[role=navigation]')
          && !found.some((f) => f === el || f.contains(el) || el.contains(f))) found.push(el);
    };
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    for (let n, i = 0; (n = walker.nextNode()) && i < 20000; i++) {
      if (!clean(n.data) || (kind !== 'level' && !/\d/.test(n.data))) continue;
      for (let el = n.parentElement, up = 0; el && el !== body && up < 4; up++, el = el.parentElement) {
        const t = own(el);
        if (t.length > 90) break;
        if (RX[kind].test(t)) { add(el); break; }
      }
    }
    if (kind === 'rating') {  // stars drawn as a picture say it in their label
      for (const el of document.querySelectorAll('[aria-label],img[alt]')) {
        const t = clean(el.getAttribute('aria-label') || el.alt);
        if (t.length <= 120 && RX.rating.test(t)) add(el);
      }
    }
    if (kind === 'price') {  // "Fare (EUR)" over a column of plain numbers
      for (const table of document.querySelectorAll('table')) {
        const rows = [...table.rows];
        const head = rows[0] ? [...rows[0].cells] : [];
        head.forEach((th, i) => {
          if (!CODE.test(own(th)) || /\d/.test(own(th))) return;
          for (const tr of rows.slice(1, 200)) {
            if (tr.cells[i] && /^\D{0,4}\d[\d.,\s]*$/.test(own(tr.cells[i]))) add(tr.cells[i]);
          }
        });
      }
    }
    return found;
  };

  const entries = () => {  // a guide that only describes places: one entry for each heading of the commonest level
    const levels = ['h2', 'h3', 'h4'].map((h) => [...document.querySelectorAll(h)]
      .filter((x) => seen(x) && own(x) && own(x).length <= 100 && !x.closest('nav,footer,aside,header')));
    const most = levels.reduce((a, b) => (b.length > a.length ? b : a), []);
    return most.length >= 3 ? most.slice(0, 60) : [];
  };
  let kind = '', marks = [];
  for (const k of opt.anchors) {
    if (k === 'heading') {
      if (marks.length < 3) {
        marks = entries();
        kind = marks.length ? k : kind;
      }
      break;
    }
    const found = collect(k);
    if (found.length > marks.length && (!marks.length || (marks.length < 2 && found.length > 2))) {
      kind = k;
      marks = found;
    }
  }
  const counts = new Map();
  const count = (el) => {
    if (!counts.has(el)) counts.set(el, marks.filter((m) => el.contains(m)).length);
    return counts.get(el);
  };
  const up = (el) => {
    const p = el && el.parentElement;
    return p && p !== body && p.tagName !== 'MAIN' && own(p).length <= opt.chars ? p : null;
  };
  const says = (el) => {  // words besides the price and the buttons
    let t = ' ' + own(el) + ' ';
    for (const b of el.querySelectorAll(BUTTON)) t = t.replace(own(b) || '\u0000', ' ');
    if (kind !== 'heading') t = t.replace(new RegExp(opt.patterns[kind], 'giu'), ' ');
    return (t.match(/\p{L}{3,}/gu) || []).length;
  };
  const records = [];
  for (const m of marks) {
    let node = m;
    while (up(node) && !says(node)) node = up(node);
    const n = count(node);
    while (up(node) && count(up(node)) <= n) node = up(node);
    const around = (el) => up(el) && up(el).closest(ROW);
    for (let row = around(node); row && row !== body; row = around(row)) {
      const others = row.parentElement ? [...row.parentElement.children] : [];
      if (count(row) > 6 || own(row).length > opt.chars
          || !others.some((o) => o !== row && o.tagName === row.tagName && count(o))) break;
      node = row;
    }
    if (!records.includes(node)) records.push(node);
  }

  const headings = [...document.querySelectorAll('h1,h2,h3,h4,h5,[role=heading],caption')].filter(seen).slice(0, 300);
  const strong = (el) => [...el.querySelectorAll('strong,b,a')]
    .filter((h) => /\p{L}{2,}/u.test(own(h)) && own(h).length <= 120 && !RX.price.test(own(h)) && seen(h)
      && !h.closest(BUTTON));
  const often = new Map();  // "View deal" stands in every entry: a label, not a name
  for (const r of records) for (const t of new Set(strong(r).map(own))) often.set(t, (often.get(t) || 0) + 1);
  const label = (t) => (often.get(t) || 0) >= Math.max(3, records.length / 2);
  const after = (el) => {  // the text under a heading, up to the next one
    const out = [];
    for (let n = el.nextElementSibling, size = 0; n && size < opt.chars; n = n.nextElementSibling) {
      if (/^H[1-6]$/.test(n.tagName) || marks.some((m) => n.contains(m))) break;
      out.push(n);
      size += own(n).length;
    }
    return out;
  };
  const describe = (el) => {
    const struck = [...el.querySelectorAll('*')].filter((x) => own(x) && own(x).length < 60 && crossed(x)).map(own);
    const parts = kind === 'heading' && marks.includes(el) ? [el, ...after(el)] : [el];
    let lines = parts.flatMap((p) => String(p.innerText || '').split(/[\n\t]+/)).map(clean)
      .map((l) => struck.reduce((rest, old) => clean(rest.replace(old, '')), l)).filter(Boolean);
    for (const x of el.querySelectorAll('[aria-label],img[alt]')) {
      const t = clean(x.getAttribute('aria-label') || x.alt);
      if (t && t.length <= 120 && !own(x)) lines.push(t);
    }
    const links = new Set([...el.querySelectorAll('a')].map(own).filter(label));
    lines = [...lines.filter((l) => !links.has(l)), ...lines.filter((l) => links.has(l))];
    const buttons = [...el.querySelectorAll(BUTTON)].map(own).filter(Boolean);
    const named = /^H[1-6]$/.test(el.tagName) ? el
      : [...el.querySelectorAll('h1,h2,h3,h4,h5,h6,[role=heading]')]
        .find((h) => /\p{L}{2,}/u.test(own(h)) && own(h).length <= 120 && !RX.price.test(own(h)) && seen(h))
      || strong(el).find((h) => !label(own(h)));
    let above = '';
    for (const h of headings) {
      if (el.contains(h)) continue;
      if (!(h.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)) break;
      if (!records.some((r) => r !== el && r.contains(h))) above = own(h);
    }
    let cells = [];
    const table = el.tagName === 'TR' ? el.closest('table') : null;
    if (table && table.rows[0] && table.rows[0] !== el) {
      const head = [...table.rows[0].cells];
      if (head.every((c) => c.tagName === 'TH') || table.tHead) {
        cells = [...el.cells].slice(0, 12)
          .map((c, i) => [head[i] ? own(head[i]).slice(0, 60) : '', own(c).slice(0, 160)]);
      }
    }
    return {lines: lines.filter((l) => !buttons.includes(l)).slice(0, 40).map((l) => l.slice(0, 200)),
            head: named ? own(named) : '', above: above.slice(0, 120), cells};
  };
  const declared = [];
  for (const el of document.querySelectorAll('[itemprop=priceCurrency],meta[property$="price:currency"]')) {
    declared.push(clean(el.getAttribute('content') || el.textContent));
  }
  for (const s of [...document.querySelectorAll('script[type="application/ld+json"]')].slice(0, 20)) {
    const m = /"priceCurrency"\s*:\s*"([A-Za-z]{3})"/.exec(s.textContent || '');
    if (m) declared.push(m[1]);
  }
  return {title: document.title, url: location.href, kind, total: records.length, currencies: declared.slice(0, 10),
          page: own(body).slice(0, 4000), records: records.slice(0, opt.limit).map(describe)};
}"""


def js_options(anchors: list[str]) -> dict[str, Any]:
    """The argument of :data:`RECORDS_JS`. ``anchors``: what a record is built around, the best kind first."""
    def js(pattern: Any) -> str:
        return pattern.pattern.replace("(?P<", "(?<")

    return {"patterns": {"price": js(PRICE_RE), "rating": js(RATING_RE), "hours": js(HOURS_RE), "level": js(LEVEL_RE)},
            "currency": js(_CODE), "anchors": anchors, "limit": RECORDS_MAX, "chars": RECORD_CHARS}


def site_of(url: str) -> str:
    """The site of an address as it is shown: ``https://www.example.com/a`` -> ``example.com``."""
    return urlsplit(url).netloc.rsplit("@", 1)[-1].lower().removeprefix("www.") or url[:80]


def brand_of(url: str) -> str:
    """What makes two addresses the same company: ``de.example.com``, ``example.co.uk`` and ``example.in`` are one."""
    host = (urlsplit(url).hostname or "").lower()
    if regex.fullmatch(r"[\d.]+|.*:.*", host):
        return site_of(url)
    labels = host.split(".")[:-1]
    if len(labels) > 1 and labels[-1] in ("co", "com", "net", "org", "gov", "ac", "edu"):
        labels.pop()
    return labels[-1] if labels else host


# ------------------------------------------------------------------------------------------------ columns
@dataclass(frozen=True, slots=True)
class Column:
    name: str
    title: str
    kind: str = "text"
    hint: str = ""  # words that may stand for it, in any language
    skip: tuple[str, ...] = ()  # words that mean another value ("deposit" is not the price)

    @property
    def words(self) -> set[str]:
        return {w for w in norm_text(f"{self.name} {self.title} {self.hint}").split() if len(w) > 2}


def columns(raw: list[dict[str, Any]]) -> list[Column]:
    out: list[Column] = []
    for c in raw:
        name = str(c.get("name") or "")
        if not name or c.get("kind", "text") not in KINDS or any(o.name == name for o in out):
            raise ValueError("every column needs a name of its own and one of these kinds: " + ", ".join(KINDS))
        out.append(Column(name, str(c.get("title") or name).strip()[:40], c.get("kind", "text"),
                          str(c.get("hint") or "")[:300], tuple(norm_text(s) for s in c.get("skip") or ())))
    return out


@dataclass(slots=True)
class Offer:
    """One row of the comparison: what one record of one page says."""

    url: str
    site: str
    text: str
    values: dict[str, str] = field(default_factory=dict)
    amount: float | None = None
    currency: str = ""
    more_prices: bool = False
    value: float | None = None  # the price in the user's currency, to compare with
    rating: float | None = None  # 0..1
    minutes: int | None = None
    open_now: bool | None = None
    read: bool = True  # False: only seen as a search result
    record: dict[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------------------------------------ reading a record
def currency_hints(url: str, declared: list[str], page: str, users: str) -> list[str]:
    """Which currency a sign such as "Rs" or "$" means here: what the page declares or writes out, the country of the
    site's address, then the user's own."""
    codes = [c.upper() for c in declared if c.upper() in ISO]
    written = [m.group(1).upper() for m in _CODE.finditer(page[:20000], timeout=TIMEOUT) if m.group(1)]
    codes += sorted(set(written), key=lambda c: -written.count(c))
    country = (urlsplit(url).hostname or "").rsplit(".", 1)[-1].upper()
    if country in currency.COUNTRY_CURRENCY or country == "UK":
        codes.append(currency.currency_for_country("GB" if country == "UK" else country))
    return list(dict.fromkeys([*codes, users]))


def _settle(raw: str, code: str, hints: list[str]) -> str:
    sign = regex.sub(r"[\d\s.,]", "", raw).upper()
    group = SHARED_SIGNS.get(sign)
    return next((h for h in hints if h in group), code) if group else code


def prices_in(text: str, hints: list[str]) -> list[tuple[float, str]]:
    """The amounts in a text with their currencies; ``hints`` settle what a shared sign means."""
    return [(amount, _settle(raw, code, hints)) for amount, code, raw in find_prices(text)]


def _prices(lines: list[str], hints: list[str], skip: tuple[str, ...]) -> list[tuple[float, str]]:
    out = []
    for line in lines:
        said = f" {norm_text(line)} "
        if not any(f" {word} " in said for word in skip if word):
            out += prices_in(line, hints)
    return out


def _with_sign(header: str, cell: str) -> str:
    """A plain number under "Fare (EUR)" is a price in EUR."""
    m = _CODE.search(header, timeout=TIMEOUT)
    plain = regex.fullmatch(r"\D{0,4}\d[\d.,\s]*", cell) and not find_prices(cell)
    return f"{m.group(0)} {cell}" if m and plain else cell


def _clocks(text: str) -> list[str]:
    """The times of day in a text; "01:10 +1" arrives the next day."""
    return [m.group(1) + (f" ({m.group(2).replace(' ', '')} day)" if m.group(2) else "")
            for m in CLOCK_RE.finditer(text, timeout=TIMEOUT)]


def _length(text: str) -> tuple[int, str] | None:
    m = DURATION_RE.search(text, timeout=TIMEOUT)
    if m is None:
        return None
    if m.group("m2"):
        minutes = int(m.group("m2"))
    else:
        minutes = int(m.group("d") or 0) * 1440 + int(m.group("h")) * 60 + int(m.group("m") or 0)
    h, rest = divmod(minutes, 60)
    return minutes, (f"{h} h {rest} min" if h and rest else f"{h} h" if h else f"{rest} min")


def _rating(text: str) -> tuple[float, str] | None:
    m = RATING_RE.search(text, timeout=TIMEOUT)
    if m is not None:
        raw = next(v for v in (m.group("v"), m.group("v2"), m.group("v3"), m.group("v4")) if v)
        top = float(m.group("of") or 5)
    elif (m := SCORE_RE.search(text, timeout=TIMEOUT)) is not None:
        raw = m.group(1)
        top = 10.0 if float(raw.replace(",", ".")) > 5 else 5.0
    else:
        return None
    value = float(raw.replace(",", "."))
    if value > top:
        return None
    reviews = REVIEWS_RE.search(text, timeout=TIMEOUT)
    count = " ".join((reviews.group(1) or reviews.group(2)).split()) if reviews else ""
    return value / top, f"{value:g}/{top:g}" + (f" ({count})" if count else "")


def _minute(clock: str, *, like: str = "") -> int | None:
    m = regex.fullmatch(r"(\d{1,2})(?::(\d\d))?\s?(?:([ap])\.?m\b\.?)?", clock.strip(), regex.I)
    if m is None:
        return None
    hour, half = int(m.group(1)), (m.group(3) or "").lower()
    if not half and like:  # "9 - 11 pm"
        other = regex.search(r"([ap])\.?m", like, regex.I)
        half = other.group(1).lower() if other else ""
    if half and hour <= 12:
        hour = hour % 12 + (12 if half == "p" else 0)
    return hour * 60 + int(m.group(2) or 0) if hour <= 24 else None


def open_at(text: str, now: datetime) -> bool | None:
    """Do the opening hours in ``text`` include ``now``? None when there are none to go by."""
    found = None
    for m in HOURS_RE.finditer(text, timeout=TIMEOUT):
        start, end = _minute(m.group(1), like=m.group(2)), _minute(m.group(2))
        if start is None or end is None:
            continue
        if start > end and not regex.search(r"[ap]\.?m", m.group(1), regex.I):
            start = _minute(m.group(1)) or 0  # "11 - 3 pm" starts in the morning
        at = now.hour * 60 + now.minute
        inside = start <= at < end if start < end else at >= start or at < end  # past midnight
        found = bool(found) or inside
    return found


def _is_value(line: str) -> bool:
    """A line that is a price, time, length or rating, not a name."""
    rest = line
    for rx in (PRICE_RE, DURATION_RE, CLOCK_RE, RATING_RE, REVIEWS_RE, LEVEL_RE):
        rest = rx.sub(" ", rest, timeout=TIMEOUT)
    return len(_LETTERS.findall(rest)) == 0


def _cell_for(col: Column, cells: list[list[str]]) -> str | None:
    best, text = 0.0, None
    for header, cell in cells:
        have = set(norm_text(header).split())
        score = len(have & col.words) / len(have) if have else 0.0
        if norm_text(header) == norm_text(col.title):
            score = 2.0
        if score > best:
            best, text = score, cell
    return text


def read_record(record: dict[str, Any], cols: list[Column], *, url: str, hints: list[str], now: datetime,
                read: bool = True) -> Offer:
    """Everything the rules can read from one record. A value that is not there stays empty."""
    cells = [[h, _with_sign(h, c)] for h, c in record.get("cells") or []]
    lines = [c for _, c in cells if c] or [str(x) for x in record.get("lines") or []]
    text = " | ".join(lines)
    offer = Offer(url, site_of(url), text, read=read, record=record)
    by_header = {c.name: _cell_for(c, cells) for c in cols} if cells else {}

    rest = text
    hours = next((c for c in cols if c.kind == "hours"), None)
    length = next((c for c in cols if c.kind == "duration"), None)
    if length is not None:
        found = _length(by_header.get(length.name) or "") or _length(text)
        if found:
            offer.minutes, offer.values[length.name] = found
    rest = DURATION_RE.sub(" ", rest, timeout=TIMEOUT)
    if hours is not None:
        spans = [m.group(0) for m in HOURS_RE.finditer(rest, timeout=TIMEOUT)]
        offer.values[hours.name] = ", ".join(spans[:3])
        offer.open_now = open_at(rest, now)
    clocks = _clocks(rest)
    for col in (c for c in cols if c.kind == "time"):
        cell = by_header.get(col.name)
        if cell is not None:
            offer.values[col.name] = next(iter(_clocks(cell)), "")
        elif clocks:
            offer.values[col.name] = clocks.pop(0)
    for col in (c for c in cols if c.kind == "rating"):
        got = _rating(by_header.get(col.name) or "") or _rating(text if cells else text.replace(" | ", " "))
        if got:
            offer.rating, offer.values[col.name] = got
    for col in (c for c in cols if c.kind == "price"):
        own = by_header.get(col.name)
        prices = (_prices([own], hints, col.skip) if own else []) or _prices(lines, hints, col.skip) \
            or _prices([" ".join(lines)], hints, col.skip)
        if prices and offer.amount is None:
            offer.amount, offer.currency = min(prices)
            offer.more_prices = len({amount for amount, code in prices if code == offer.currency}) > 1
        elif not prices and (level := LEVEL_RE.search(text, timeout=TIMEOUT)):
            offer.values[col.name] = level.group(0)
    _texts(offer, cols, by_header, lines)
    return offer


def _texts(offer: Offer, cols: list[Column], by_header: dict[str, str | None], lines: list[str]) -> None:
    """Text columns by rule: the cell under the fitting header, "Label: value", a line with one of the hint words; the
    first column gets the record's own name."""
    record, taken = offer.record, set()
    head = str(record.get("head") or "")
    first = True
    for col in (c for c in cols if c.kind == "text"):
        value = by_header.get(col.name) or ""
        if not value:
            for line in lines:
                label, sep, after = line.partition(":")
                if sep and after.strip() and not _is_value(after) and set(norm_text(label).split()) & col.words:
                    value = after.strip()
                    break
        if not value and first:
            names = [head, *(x for x in lines if not _is_value(x))]
            value = next((x for x in names if _LETTERS.search(x) and x not in taken), "") if not by_header else head
        elif not value and not by_header:
            value = next((x for x in lines if x not in taken and x != head and len(x) <= 90 and not _is_value(x)
                          and set(norm_text(x).split()) & col.words), "")
        if first and any(norm_text(value) == norm_text(c.title) for c in cols):
            value = ""  # "Price" at the head of a row is a label
        first = False
        taken.add(value)
        offer.values[col.name] = value


def accepted(offer: Offer, value: Any) -> str:
    """A text a model copied from the record, or "" when the record does not say it."""
    text = " ".join(str(value or "").split())
    record = offer.record
    said = norm_text(" ".join([offer.text, str(record.get("head") or ""), str(record.get("above") or "")]))
    return text[:CELL_CHARS * 2] if norm_text(text) and f" {norm_text(text)} " in f" {said} " else ""


# ------------------------------------------------------------------------------------------------ comparing
def money(offer: Offer, target: str, rates: dict[str, Any]) -> str:
    """The price in the user's currency with the original in brackets; only the original when there is no rate."""
    if offer.amount is None:
        return ""
    both = currency.dual(offer.amount, offer.currency, target, rates)
    offer.value = both["value"] if both else offer.amount if offer.currency == target else None
    text = both["text"] if both else currency.fmt(offer.amount, offer.currency)
    return f"from {text}" if offer.more_prices else text


def sorted_offers(offers: list[Offer], cols: list[Column], order: str, limit: int) -> list[Offer]:
    """The best first by one column (``-rating``: the highest first), with at least one offer of every site: otherwise
    one site with many cheap fares would be the whole comparison."""
    down, name = order.startswith("-"), order.lstrip("-")
    kind = next((c.kind for c in cols if c.name == name), "")

    def key(o: Offer) -> tuple[bool, Any]:
        known: dict[str, Any] = {"price": o.value, "rating": o.rating, "duration": o.minutes}
        value = known[kind] if kind in known else o.values.get(name) or None
        if value is None:
            return True, 0
        return False, -value if down and isinstance(value, (int, float)) else value

    ranked = sorted(offers, key=key)
    best: dict[str, Offer] = {}
    for offer in ranked:
        best.setdefault(offer.site, offer)
    keep = list(best.values())[:limit]
    keep += [o for o in ranked if o not in keep][: limit - len(keep)]
    return sorted(keep, key=key)


def stands_out(offers: list[Offer], cols: list[Column]) -> list[str]:
    """The cheapest, the quickest and the best rated offer, worked out from the numbers. A model named the third row as
    the cheapest above a table that began with a lower price (live, 2026-12-20): answers take these words instead."""
    names = [c.name for c in cols if c.kind == "text"]
    prices = [c.name for c in cols if c.kind == "price"]
    told = []
    for label, kind, known, best in (("Cheapest", "price", lambda o: o.value, min),
                                     ("Quickest", "duration", lambda o: o.minutes, min),
                                     ("Best rated", "rating", lambda o: o.rating, max)):
        col = next((c.name for c in cols if c.kind == kind), None)
        rated = [o for o in offers if known(o) is not None]
        if col is None or len(rated) < 2:
            continue
        offer = best(rated, key=known)
        who = next((offer.values[n] for n in names if offer.values.get(n)), offer.site)
        facts = [offer.values.get(n, "") for n in dict.fromkeys([col, *prices])]
        told.append(f"{label}: {who}, {', '.join(f for f in facts if f)} ({offer.site})")
    return told


def told_once(offers: list[Offer], cols: list[Column]) -> list[Offer]:
    """The offers of one page, each once. Pages with journeys tell the same fare in a box, in a table and again in a
    sentence: there, an entry without times goes when another one has the same price."""
    facts = [c.name for c in cols if c.kind not in ("text", "price")]
    journeys = any(c.kind in ("time", "duration") for c in cols)
    seen: set[tuple[Any, ...]] = set()
    told = {(o.amount, o.currency) for o in offers if any(o.values.get(n) for n in facts)}
    out = []
    for o in offers:
        price = (o.amount, o.currency)
        same = (*price, *(norm_text(o.values.get(c.name)) for c in cols))
        bare = journeys and not any(o.values.get(n) for n in facts)
        if same not in seen and not (bare and price in told):
            out.append(o)
        seen.add(same)
        told.add(price)
    return out


def without_adverts(offers: list[Offer], cols: list[Column]) -> list[Offer]:
    """The offers of one page without the odd ones out: an entry that says nothing of what most others of the same page
    say (a price without times in a list of departures) is an advert, not an offer."""
    common = [c.name for c in cols if c.kind != "text" and c.kind != "price"
              and sum(bool(o.values.get(c.name)) for o in offers) > len(offers) / 2]
    if len(offers) < 3 or not common:
        return offers
    return [o for o in offers if any(o.values.get(name) for name in common)]


def _cell(text: str, limit: int = CELL_CHARS) -> str:
    """Page text as plain words: nothing in it can become a link, a picture or another column of the table."""
    text = regex.sub(r"\bhttps?://\S+|[<>`*\\]", "", str(text or ""))
    text = " ".join(text.translate(str.maketrans("|[]", "/()")).split())
    return (text if len(text) <= limit else text[: limit - 1].rstrip() + "…") or "–"


def table_lines(offers: list[Offer], cols: list[Column]) -> list[str]:
    """The comparison as the lines of a Markdown table. A column nobody filled is left out."""
    used = [c for c in cols if any(o.values.get(c.name) for o in offers)]
    rows = [[*(c.title for c in used), "Source"]]
    for o in offers:
        source = o.site if o.read else f"{o.site} (search result)"
        rows.append([*(_cell(o.values.get(c.name, "")) for c in used), source])
    lines = ["| " + " | ".join(row) + " |" for row in rows]
    return [lines[0], "|" + "---|" * (len(used) + 1), *lines[1:]]
