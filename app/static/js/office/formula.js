/*! Elvin Ace - office/formula.js: spreadsheet formula engine. Twin of app/services/office/formula.py
    (same grammar, functions and error values; tests/test_office_formula.py and test_office_parity_formula.py check
    both agree). References to other sheets: Sheet2!A1, Sheet2!B2:B9, 'My sheet'!A1 (evaluateBook / Book).
    Lookups: VLOOKUP, HLOOKUP, INDEX, MATCH. Errors are values: #DIV/0! #REF! #NAME? #VALUE! #CIRC! #N/A #NUM! #ERROR!
    Recalculation orders the formula cells of the whole workbook by strongly connected components (iterative
    Tarjan): cycles -> #CIRC!. Inserting / deleting rows and columns rewrites references on every sheet (shiftBook). */

export class Err {
  constructor(code) { this.code = code; }
  toString() { return this.code; }
}
const mk = (c) => Object.freeze(new Err(c));
export const E = {
  DIV0: mk("#DIV/0!"), REF: mk("#REF!"), NAME: mk("#NAME?"), VALUE: mk("#VALUE!"), CIRC: mk("#CIRC!"),
  NA: mk("#N/A"), NUM: mk("#NUM!"), ERROR: mk("#ERROR!"), NULL: mk("#NULL!"),
};
export const ERRORS = Object.fromEntries(Object.values(E).map((e) => [e.code, e]));
export const isErr = (v) => v instanceof Err;
export const MAX_ROWS = 1048576;
export const MAX_COLS = 16384;
export const LIMITS = { rows: 5000, cols: 104 };

export class FormulaSyntaxError extends Error {}

/* ------------------------------------------------------------------ references */
export function colToIndex(letters) {
  let n = 0;
  for (const ch of letters.toUpperCase()) {
    if (ch < "A" || ch > "Z") throw new Error(`bad column ${letters}`);
    n = n * 26 + (ch.charCodeAt(0) - 64);
  }
  return n - 1;
}

export function indexToCol(index) {
  if (index < 0) throw new Error("negative column");
  let out = "";
  let n = index + 1;
  while (n) {
    const rem = (n - 1) % 26;
    n = Math.floor((n - 1) / 26);
    out = String.fromCharCode(65 + rem) + out;
  }
  return out;
}

const REF_FULL = /^\$?([A-Za-z]{1,3})\$?([0-9]{1,7})$/;
export function parseRef(text) {
  const m = REF_FULL.exec(String(text).trim());
  if (!m || Number(m[2]) < 1) throw new Error(`bad reference ${text}`);
  return [colToIndex(m[1]), Number(m[2]) - 1];
}
export const refStr = (col, row) => `${indexToCol(col)}${row + 1}`;
export function parseRange(text) {
  const parts = String(text).split(":");
  if (parts.length === 1) { const [c, r] = parseRef(parts[0]); return [c, r, c, r]; }
  if (parts.length !== 2) throw new Error(`bad range ${text}`);
  const [c1, r1] = parseRef(parts[0]);
  const [c2, r2] = parseRef(parts[1]);
  return [Math.min(c1, c2), Math.min(r1, r2), Math.max(c1, c2), Math.max(r1, r2)];
}
export function rangeStr(c1, r1, c2, r2) {
  const a = refStr(c1, r1);
  return c1 === c2 && r1 === r2 ? a : `${a}:${refStr(c2, r2)}`;
}

const BARE_SHEET = /^[A-Za-z_][A-Za-z0-9_.]*$/;
const REF_LIKE = /^[A-Za-z]{1,3}[0-9]+$/;
/** A sheet name as written in a formula: Sheet2 or 'My sheet' (quotes doubled). */
export function quoteSheet(name) {
  const s = String(name);
  if (BARE_SHEET.test(s) && !REF_LIKE.test(s)) return s;
  return `'${s.replace(/'/g, "''")}'`;
}
export const sameSheet = (a, b) => a !== null && a !== undefined && b !== null && b !== undefined && String(a).trim().toLowerCase() === String(b).trim().toLowerCase();

/* ------------------------------------------------------------------ tokenizer */
const T_REF = /(\$?)([A-Za-z]{1,3})(\$?)([0-9]{1,7})(?![A-Za-z0-9_.(])/y;
const T_SHEET = /[A-Za-z_][A-Za-z0-9_.]*!/y;
const T_IDENT = /[A-Za-z_][A-Za-z0-9_.]*/y;
const T_NUM = /(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?/y;
const T_ERR = /#(?:DIV\/0!|REF!|NAME\?|VALUE!|N\/A|NUM!|CIRC!|ERROR!|NULL!)/y;
const sticky = (re, s, i) => { re.lastIndex = i; return re.exec(s); };

/** The cell reference after "Sheet!" (pos = index after the "!"). Token value: [col, row, absCol, absRow, sheet, prefix]. */
function sheetRef(s, start, pos, sheet) {
  const m = sticky(T_REF, s, pos);
  if (!m || Number(m[4]) < 1) throw new FormulaSyntaxError(`expected a cell reference after the sheet name at ${pos}`);
  if (!sheet.trim()) throw new FormulaSyntaxError("empty sheet name");
  return { kind: "ref", value: [colToIndex(m[2]), Number(m[4]) - 1, !!m[1], !!m[3], sheet, s.slice(start, pos)], start, end: pos + m[0].length };
}

export function tokenize(formula) {
  const s = String(formula);
  let i = s.startsWith("=") ? 1 : 0;
  const out = [];
  const n = s.length;
  while (i < n) {
    const ch = s[i];
    if (" \t\r\n".includes(ch)) { i += 1; continue; }
    if (ch === "'") {
      let j = i + 1;
      let buf = "";
      for (;;) {
        if (j >= n) throw new FormulaSyntaxError("unterminated sheet name");
        if (s[j] === "'") {
          if (s[j + 1] === "'") { buf += "'"; j += 2; continue; }
          break;
        }
        buf += s[j];
        j += 1;
      }
      if (j + 1 >= n || s[j + 1] !== "!") throw new FormulaSyntaxError(`expected '!' after the sheet name at ${j + 1}`);
      const tok = sheetRef(s, i, j + 2, buf);
      out.push(tok);
      i = tok.end;
      continue;
    }
    if (ch === '"') {
      let j = i + 1;
      let buf = "";
      for (;;) {
        if (j >= n) throw new FormulaSyntaxError("unterminated string");
        if (s[j] === '"') {
          if (s[j + 1] === '"') { buf += '"'; j += 2; continue; }
          break;
        }
        buf += s[j];
        j += 1;
      }
      out.push({ kind: "str", value: buf, start: i, end: j + 1 });
      i = j + 1;
      continue;
    }
    if (ch === "#") {
      const m = sticky(T_ERR, s, i);
      if (!m) throw new FormulaSyntaxError(`unexpected '#' at ${i}`);
      out.push({ kind: "err", value: m[0], start: i, end: i + m[0].length });
      i += m[0].length;
      continue;
    }
    if (/[0-9]/.test(ch) || (ch === "." && /[0-9]/.test(s[i + 1] || ""))) {
      const m = sticky(T_NUM, s, i);
      out.push({ kind: "num", value: Number(m[0]), start: i, end: i + m[0].length });
      i += m[0].length;
      continue;
    }
    if (ch === "$" || /[A-Za-z_]/.test(ch)) {
      const sm = ch !== "$" ? sticky(T_SHEET, s, i) : null;
      if (sm) {
        const tok = sheetRef(s, i, i + sm[0].length, sm[0].slice(0, -1));
        out.push(tok);
        i = tok.end;
        continue;
      }
      const m = sticky(T_REF, s, i);
      if (m) {
        const row = Number(m[4]) - 1;
        if (row >= 0) {
          out.push({ kind: "ref", value: [colToIndex(m[2]), row, !!m[1], !!m[3], null, ""], start: i, end: i + m[0].length });
          i += m[0].length;
          continue;
        }
      }
      const w = sticky(T_IDENT, s, i);
      if (!w) throw new FormulaSyntaxError(`unexpected '${ch}' at ${i}`);
      const word = w[0];
      const j = i + word.length;
      let k = j;
      while (k < n && (s[k] === " " || s[k] === "\t")) k += 1;
      if (s[k] === "(") out.push({ kind: "func", value: word.toUpperCase(), start: i, end: j });
      else if (word.toUpperCase() === "TRUE" || word.toUpperCase() === "FALSE") out.push({ kind: "bool", value: word.toUpperCase() === "TRUE", start: i, end: j });
      else out.push({ kind: "name", value: word, start: i, end: j });
      i = j;
      continue;
    }
    const two = s.slice(i, i + 2);
    if (two === "<>" || two === "<=" || two === ">=") { out.push({ kind: "op", value: two, start: i, end: i + 2 }); i += 2; continue; }
    if ("+-*/^&=<>%".includes(ch)) { out.push({ kind: "op", value: ch, start: i, end: i + 1 }); i += 1; continue; }
    if (ch === "(") out.push({ kind: "lp", value: ch, start: i, end: i + 1 });
    else if (ch === ")") out.push({ kind: "rp", value: ch, start: i, end: i + 1 });
    else if (ch === "," || ch === ";") out.push({ kind: "sep", value: ch, start: i, end: i + 1 });
    else if (ch === ":") out.push({ kind: "colon", value: ch, start: i, end: i + 1 });
    else throw new FormulaSyntaxError(`unexpected '${ch}' at ${i}`);
    i += 1;
  }
  return out;
}

/* ------------------------------------------------------------------ parser */
class Parser {
  constructor(tokens) { this.t = tokens; this.i = 0; }
  peek() { return this.i < this.t.length ? this.t[this.i] : null; }
  take() { const tok = this.peek(); if (!tok) throw new FormulaSyntaxError("unexpected end of formula"); this.i += 1; return tok; }
  isOp(...ops) { const tok = this.peek(); return !!tok && tok.kind === "op" && ops.includes(tok.value); }
  parse() {
    if (!this.t.length) throw new FormulaSyntaxError("empty formula");
    const node = this.comparison();
    if (this.peek()) throw new FormulaSyntaxError(`unexpected '${this.peek().value}'`);
    return node;
  }
  comparison() { let node = this.concat(); while (this.isOp("=", "<>", "<", ">", "<=", ">=")) { const op = this.take().value; node = ["bin", op, node, this.concat()]; } return node; }
  concat() { let node = this.additive(); while (this.isOp("&")) { this.take(); node = ["bin", "&", node, this.additive()]; } return node; }
  additive() { let node = this.term(); while (this.isOp("+", "-")) { const op = this.take().value; node = ["bin", op, node, this.term()]; } return node; }
  term() { let node = this.power(); while (this.isOp("*", "/")) { const op = this.take().value; node = ["bin", op, node, this.power()]; } return node; }
  power() { let node = this.unary(); while (this.isOp("^")) { this.take(); node = ["bin", "^", node, this.unary()]; } return node; }
  unary() {
    if (this.isOp("-")) { this.take(); return ["neg", this.unary()]; }
    if (this.isOp("+")) { this.take(); return this.unary(); }
    return this.postfix();
  }
  postfix() { let node = this.primary(); while (this.isOp("%")) { this.take(); node = ["pct", node]; } return node; }
  primary() {
    const tok = this.take();
    switch (tok.kind) {
      case "num": return ["num", tok.value];
      case "str": return ["str", tok.value];
      case "bool": return ["bool", tok.value];
      case "err": return ["err", tok.value];
      case "name": return ["name", tok.value];
      case "ref": {
        const sheet = tok.value[4];
        const nxt = this.peek();
        if (nxt && nxt.kind === "colon") {
          this.take();
          const end = this.take();
          if (end.kind !== "ref") throw new FormulaSyntaxError("bad range");
          if (end.value[4] !== null && !sameSheet(end.value[4], sheet)) throw new FormulaSyntaxError("a range must stay on one sheet");
          const [c1, r1] = tok.value; const [c2, r2] = end.value;
          return ["range", Math.min(c1, c2), Math.min(r1, r2), Math.max(c1, c2), Math.max(r1, r2), sheet];
        }
        return ["ref", tok.value[0], tok.value[1], sheet];
      }
      case "func": {
        const lp = this.take();
        if (lp.kind !== "lp") throw new FormulaSyntaxError("expected '('");
        const args = [];
        if (this.peek() && this.peek().kind === "rp") { this.take(); return ["func", tok.value, args]; }
        for (;;) {
          const nxt = this.peek();
          if (nxt && (nxt.kind === "sep" || nxt.kind === "rp")) args.push(["blank"]);
          else args.push(this.comparison());
          const sep = this.take();
          if (sep.kind === "rp") break;
          if (sep.kind !== "sep") throw new FormulaSyntaxError("expected ',' or ')'");
        }
        return ["func", tok.value, args];
      }
      case "lp": {
        const node = this.comparison();
        const rp = this.take();
        if (rp.kind !== "rp") throw new FormulaSyntaxError("expected ')'");
        return node;
      }
      default: throw new FormulaSyntaxError(`unexpected '${tok.value}'`);
    }
  }
}

export const parse = (formula) => new Parser(tokenize(formula)).parse();

export function referencedFunctions(formula) {
  try { return new Set(tokenize(formula).filter((t) => t.kind === "func").map((t) => t.value)); } catch { return new Set(); }
}

/** Names of the other sheets a formula refers to (as written). */
export function referencedSheets(formula) {
  try { return new Set(tokenize(formula).filter((t) => t.kind === "ref" && t.value[4] !== null).map((t) => t.value[4])); } catch { return new Set(); }
}

function depsOf(node, out) {
  const kind = node[0];
  if (kind === "ref" || kind === "range") out.push(node);
  else if (kind === "func") node[2].forEach((a) => depsOf(a, out));
  else if (kind === "bin") { depsOf(node[2], out); depsOf(node[3], out); }
  else if (kind === "neg" || kind === "pct") depsOf(node[1], out);
}

/* ------------------------------------------------------------------ coercion */
const NUMERIC_TEXT = /^\s*([+-]?)\$?((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)(%?)\s*$/;
export function textToNumber(s) {
  const m = NUMERIC_TEXT.exec(String(s));
  if (!m || !/[0-9]/.test(m[2])) return null;
  let v = Number(m[2].replace(/,/g, ""));
  if (Number.isNaN(v)) return null;
  if (m[1] === "-") v = -v;
  if (m[3]) v /= 100;
  return Number.isFinite(v) ? v : null;
}

export function toNumber(v) {
  if (isErr(v)) return v;
  if (v === null || v === undefined) return 0;
  if (typeof v === "boolean") return v ? 1 : 0;
  if (typeof v === "number") return v;
  const n = textToNumber(String(v));
  return n === null ? E.VALUE : n;
}

export function numberText(v) {
  if (Number.isInteger(v) && Math.abs(v) < 1e21) return String(v);
  return String(Number(v.toPrecision(15)));
}

export function toText(v) {
  if (isErr(v)) return v;
  if (v === null || v === undefined) return "";
  if (typeof v === "boolean") return v ? "TRUE" : "FALSE";
  if (typeof v === "number") return numberText(v);
  return String(v);
}

export function toBool(v) {
  if (isErr(v)) return v;
  if (v === null || v === undefined) return false;
  if (typeof v === "boolean") return v;
  if (typeof v === "number") return v !== 0;
  const s = String(v).trim().toUpperCase();
  if (s === "TRUE") return true;
  if (s === "FALSE") return false;
  return E.VALUE;
}

const rank = (v) => (typeof v === "boolean" ? 2 : typeof v === "number" ? 0 : 1);
export function compare(a, b) {
  if (isErr(a)) return a;
  if (isErr(b)) return b;
  if (a === null && b === null) return 0;
  if (a === null) a = typeof b === "boolean" ? false : typeof b === "number" ? 0 : "";
  if (b === null) b = typeof a === "boolean" ? false : typeof a === "number" ? 0 : "";
  const ra = rank(a); const rb = rank(b);
  if (ra !== rb) return ra < rb ? -1 : 1;
  let x; let y;
  if (ra === 1) { x = String(a).toLowerCase(); y = String(b).toLowerCase(); } else { x = Number(a); y = Number(b); }
  return x === y ? 0 : x < y ? -1 : 1;
}

const finite = (v) => (Number.isFinite(v) ? v : E.NUM);

function shiftDecimal(x, d) {
  const [m, e] = String(x).split("e");
  return Number(`${m}e${Number(e || 0) + d}`);
}

function roundDec(x, digits, mode) {
  const d = Math.trunc(digits);
  const sign = x < 0 ? -1 : 1;
  const shifted = shiftDecimal(Math.abs(x), d);
  if (!Number.isFinite(shifted)) return E.NUM;
  const r = mode === "half" ? Math.round(shifted) : mode === "up" ? Math.ceil(shifted) : Math.floor(shifted);
  const res = sign * shiftDecimal(r, -d);
  return Number.isFinite(res) ? (res === 0 ? 0 : res) : E.NUM;
}

/* ------------------------------------------------------------------ criteria */
const CRIT_OPS = ["<>", "<=", ">=", "<", ">", "="];
const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
export function makeCriteria(crit) {
  if (typeof crit === "boolean") return (v) => typeof v === "boolean" && v === crit;
  if (typeof crit === "number") {
    return (v) => (typeof v === "number" && v === crit) || (typeof v === "string" && textToNumber(v) === crit);
  }
  let s = crit === null || crit === undefined ? "" : String(crit);
  let op = "=";
  for (const c of CRIT_OPS) { if (s.startsWith(c)) { op = c; s = s.slice(c.length); break; } }
  const num = s.trim() ? textToNumber(s) : null;
  if (num !== null) {
    return (v) => {
      if (typeof v === "boolean" || v === null || v === undefined) return op === "<>";
      const x = typeof v === "number" ? v : textToNumber(String(v));
      if (x === null) return op === "<>";
      return { "=": x === num, "<>": x !== num, "<": x < num, ">": x > num, "<=": x <= num, ">=": x >= num }[op];
    };
  }
  if (s === "") {
    if (op === "<>") return (v) => v !== null && v !== undefined && v !== "";
    return (v) => v === null || v === undefined || v === "";
  }
  const pattern = new RegExp(`^${[...s].map((c) => (c === "*" ? ".*" : c === "?" ? "." : escapeRe(c))).join("")}$`, "is");
  return (v) => {
    let t;
    if (v === null || v === undefined) t = "";
    else if (typeof v === "boolean") t = v ? "TRUE" : "FALSE";
    else if (typeof v === "number") { if (["<", ">", "<=", ">="].includes(op)) return false; t = numberText(v); } else t = String(v);
    if (op === "=") return pattern.test(t);
    if (op === "<>") return !pattern.test(t);
    const a = t.toLowerCase(); const b = s.toLowerCase();
    return { "<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b }[op];
  };
}

/* ------------------------------------------------------------------ evaluation */
export const SUPPORTED_FUNCTIONS = new Set(["SUM", "AVERAGE", "MIN", "MAX", "COUNT", "COUNTA", "COUNTIF", "SUMIF", "AVERAGEIF",
  "IF", "IFERROR", "AND", "OR", "NOT", "ROUND", "ROUNDUP", "ROUNDDOWN", "INT", "MOD", "ABS", "SQRT", "POWER", "PRODUCT",
  "MEDIAN", "STDEV", "CONCAT", "CONCATENATE", "LEN", "UPPER", "LOWER", "TRIM", "LEFT", "RIGHT", "PI",
  "VLOOKUP", "HLOOKUP", "INDEX", "MATCH"]);

function literal(cell) {
  if (!cell) return null;
  const v = cell.v;
  if (v === null || v === undefined || v === "") return null;
  if (typeof v === "boolean" || typeof v === "number") return v;
  const s = String(v);
  return ERRORS[s] || s;
}

const fsum = (nums) => {  // Neumaier summation (close to Python's math.fsum for everyday data)
  let sum = 0; let c = 0;
  for (const x of nums) { const t = sum + x; c += Math.abs(sum) >= Math.abs(x) ? (sum - t) + x : (x - t) + sum; sum = t; }
  return sum + c;
};

function bisectLeft(arr, x) { let lo = 0; let hi = arr.length; while (lo < hi) { const mid = (lo + hi) >> 1; if (arr[mid] < x) lo = mid + 1; else hi = mid; } return lo; }
function bisectRight(arr, x) { let lo = 0; let hi = arr.length; while (lo < hi) { const mid = (lo + hi) >> 1; if (arr[mid] <= x) lo = mid + 1; else hi = mid; } return lo; }

/** Evaluates the formulas of one sheet; inside a Book the references to other sheets resolve (alone: #REF!). */
export class Calc {
  constructor(cells, { book = null, index = 0, name = "" } = {}) {
    this.cells = cells || {};
    this.book = book;
    this.index = index;
    this.name = name;
    this.values = {};
    this.pos = {};
    this.byCol = new Map();
    this.formulaByCol = new Map();
    this.asts = {};
    this.circular = new Set();
    for (const [ref, cell] of Object.entries(this.cells)) {
      let c; let r;
      try { [c, r] = parseRef(ref); } catch { continue; }
      this.pos[ref] = [c, r];
      if (!this.byCol.has(c)) this.byCol.set(c, []);
      this.byCol.get(c).push(r);
      if (cell && cell.f) {
        if (!this.formulaByCol.has(c)) this.formulaByCol.set(c, []);
        this.formulaByCol.get(c).push(r);
      }
    }
    for (const rows of this.byCol.values()) rows.sort((a, b) => a - b);
    for (const rows of this.formulaByCol.values()) rows.sort((a, b) => a - b);
  }

  ast(ref) {
    if (!(ref in this.asts)) {
      try { this.asts[ref] = parse(String(this.cells[ref].f || "")); } catch { this.asts[ref] = E.ERROR; }
    }
    return this.asts[ref];
  }

  *formulaCellsIn(c1, r1, c2, r2) {
    for (const [c, rows] of this.formulaByCol) {
      if (c < c1 || c > c2) continue;
      const lo = bisectLeft(rows, r1); const hi = bisectRight(rows, r2);
      for (let k = lo; k < hi; k += 1) yield refStr(c, rows[k]);
    }
  }

  /** The sheet a reference points at (null = this one); null when that sheet does not exist. */
  target(sheet) {
    if (sheet === null || sheet === undefined) return this;
    if (this.book) return this.book.sheet(sheet);
    return sameSheet(sheet, this.name) ? this : null;
  }

  formulaRefs() { return Object.keys(this.cells).filter((ref) => this.cells[ref] && this.cells[ref].f && ref in this.pos); }

  /** Formula cells this formula depends on, as "sheetIndex!REF" keys. */
  deps(ref) {
    const ast = this.ast(ref);
    if (isErr(ast)) return [];
    const nodes = [];
    depsOf(ast, nodes);
    const out = [];
    for (const n of nodes) {
      const tgt = this.target(n[0] === "ref" ? n[3] : n[5]);
      if (!tgt) continue;
      if (n[0] === "ref") {
        const key = refStr(n[1], n[2]);
        if (tgt.cells[key] && tgt.cells[key].f) out.push(`${tgt.index}!${key}`);
      } else {
        for (const k of tgt.formulaCellsIn(n[1], n[2], n[3], n[4])) out.push(`${tgt.index}!${k}`);
      }
    }
    return out;
  }

  /** Evaluate (with the whole book when this sheet belongs to one) and return this sheet's values. */
  compute() {
    (this.book || Book.of([this])).compute();
    return this.values;
  }

  fillLiterals() { for (const [ref, cell] of Object.entries(this.cells)) if (!(ref in this.values)) this.values[ref] = literal(cell); }

  evaluate(ref) {
    const ast = this.ast(ref);
    if (isErr(ast)) return ast;
    let v;
    try { v = this.ev(ast); } catch (e) { return e instanceof RangeError ? E.ERROR : E.NUM; }
    if (v === null || v === undefined) return 0;
    if (typeof v === "number") return finite(v);
    return v;
  }

  get(col, row) {
    const key = refStr(col, row);
    const cell = this.cells[key];
    if (!cell) return null;
    if (cell.f) return key in this.values ? this.values[key] : E.CIRC;
    return literal(cell);
  }

  rangeValues(c1, r1, c2, r2) {
    const out = [];
    for (const [c, rows] of this.byCol) {
      if (c < c1 || c > c2) continue;
      const lo = bisectLeft(rows, r1); const hi = bisectRight(rows, r2);
      for (let k = lo; k < hi; k += 1) out.push([c, rows[k], this.get(c, rows[k])]);
    }
    out.sort((a, b) => a[1] - b[1] || a[0] - b[0]);
    return out;
  }

  /** [sheet, c1, r1, c2, r2] of a ref / range node; #REF! for an unknown sheet, #VALUE! for other nodes. */
  area(node) {
    if (node[0] === "ref") { const tgt = this.target(node[3]); return tgt ? [tgt, node[1], node[2], node[1], node[2]] : E.REF; }
    if (node[0] === "range") { const tgt = this.target(node[5]); return tgt ? [tgt, node[1], node[2], node[3], node[4]] : E.REF; }
    return E.VALUE;
  }

  refValues(node) {
    const area = this.area(node);
    if (isErr(area)) return area;
    const [tgt, c1, r1, c2, r2] = area;
    if (node[0] === "ref") return [tgt.get(c1, r1)];
    return tgt.rangeValues(c1, r1, c2, r2).map((t) => t[2]);
  }

  ev(node) {
    switch (node[0]) {
      case "num": case "str": case "bool": return node[1];
      case "err": return ERRORS[node[1]] || E.ERROR;
      case "name": return E.NAME;
      case "blank": return null;
      case "ref": { const tgt = this.target(node[3]); return tgt ? tgt.get(node[1], node[2]) : E.REF; }
      case "range": return E.VALUE;
      case "neg": { const x = toNumber(this.ev(node[1])); return isErr(x) ? x : -x; }
      case "pct": { const x = toNumber(this.ev(node[1])); return isErr(x) ? x : x / 100; }
      case "bin": return this.binary(node[1], this.ev(node[2]), this.ev(node[3]));
      case "func": { const fn = FUNCS[node[1]]; return fn ? fn(this, node[2]) : E.NAME; }
      default: return E.ERROR;
    }
  }

  binary(op, a, b) {
    if (op === "&") {
      const x = toText(a); const y = toText(b);
      if (isErr(x)) return x;
      if (isErr(y)) return y;
      return x + y;
    }
    if (["=", "<>", "<", ">", "<=", ">="].includes(op)) {
      const c = compare(a, b);
      if (isErr(c)) return c;
      return { "=": c === 0, "<>": c !== 0, "<": c < 0, ">": c > 0, "<=": c <= 0, ">=": c >= 0 }[op];
    }
    const x = toNumber(a); const y = toNumber(b);
    if (isErr(x)) return x;
    if (isErr(y)) return y;
    switch (op) {
      case "+": return finite(x + y);
      case "-": return finite(x - y);
      case "*": return finite(x * y);
      case "/": return y === 0 ? E.DIV0 : finite(x / y);
      case "^":
        if (x === 0 && y < 0) return E.DIV0;
        if (x < 0 && y !== Math.trunc(y)) return E.NUM;
        return finite(x ** y);
      default: return E.ERROR;
    }
  }

  numbers(args) {
    const out = [];
    for (const a of args) {
      if (a[0] === "ref" || a[0] === "range") {
        const vals = this.refValues(a);
        if (isErr(vals)) return vals;
        for (const v of vals) {
          if (isErr(v)) return v;
          if (typeof v === "number") out.push(v);
        }
        continue;
      }
      const v = this.ev(a);
      if (isErr(v)) return v;
      if (v === null || v === undefined) continue;
      const n = toNumber(v);
      if (isErr(n)) return n;
      out.push(n);
    }
    return out;
  }

  scalars(args) {
    const out = [];
    for (const a of args) {
      if (a[0] === "ref" || a[0] === "range") {
        const vals = this.refValues(a);
        if (isErr(vals)) out.push(vals); else out.push(...vals);
      } else out.push(this.ev(a));
    }
    return out;
  }
}

/** A workbook: one dependency graph over the formulas of every sheet. new Book([[name, cells], ...]).compute()
    returns the values per sheet (references across sheets resolved, cycles across sheets -> #CIRC!). */
export class Book {
  constructor(sheets = []) {
    this.calcs = [];
    this.byName = new Map();
    for (const [name, cells] of sheets) this.add(new Calc(cells || {}, { book: this, name: String(name || "") }));
  }

  static of(calcs) {
    const book = new Book();
    for (const c of calcs) { c.book = book; book.add(c); }
    return book;
  }

  add(calc) {
    calc.index = this.calcs.length;
    this.calcs.push(calc);
    const key = calc.name.trim().toLowerCase();
    if (key && !this.byName.has(key)) this.byName.set(key, calc);
  }

  sheet(name) { return this.byName.get(String(name).trim().toLowerCase()) || null; }

  compute() {
    const nodes = [];
    for (const calc of this.calcs) for (const ref of calc.formulaRefs()) nodes.push(`${calc.index}!${ref}`);
    const deps = {};
    const split = (node) => { const k = node.indexOf("!"); return [this.calcs[Number(node.slice(0, k))], node.slice(k + 1)]; };
    for (const node of nodes) { const [calc, ref] = split(node); deps[node] = calc.deps(ref); }
    for (const comp of tarjan(nodes, deps)) {
      if (comp.length > 1 || deps[comp[0]].includes(comp[0])) {
        for (const node of comp) { const [calc, ref] = split(node); calc.values[ref] = E.CIRC; calc.circular.add(ref); }
        continue;
      }
      const [calc, ref] = split(comp[0]);
      calc.values[ref] = calc.evaluate(ref);
    }
    for (const calc of this.calcs) calc.fillLiterals();
    return this.calcs.map((c) => c.values);
  }
}

function tarjan(nodes, deps) {
  const index = new Map(); const low = new Map(); const onStack = new Set(); const stack = []; const order = [];
  let counter = 0;
  for (const root of nodes) {
    if (index.has(root)) continue;
    index.set(root, counter); low.set(root, counter); counter += 1;
    stack.push(root); onStack.add(root);
    const work = [[root, 0]];
    while (work.length) {
      const frame = work[work.length - 1];
      const v = frame[0];
      const list = deps[v] || [];
      let advanced = false;
      while (frame[1] < list.length) {
        const w = list[frame[1]];
        frame[1] += 1;
        if (!(w in deps)) continue;
        if (!index.has(w)) {
          index.set(w, counter); low.set(w, counter); counter += 1;
          stack.push(w); onStack.add(w);
          work.push([w, 0]);
          advanced = true;
          break;
        }
        if (onStack.has(w)) low.set(v, Math.min(low.get(v), index.get(w)));
      }
      if (advanced) continue;
      work.pop();
      if (work.length) { const parent = work[work.length - 1][0]; low.set(parent, Math.min(low.get(parent), low.get(v))); }
      if (low.get(v) === index.get(v)) {
        const comp = [];
        for (;;) { const w = stack.pop(); onStack.delete(w); comp.push(w); if (w === v) break; }
        order.push(comp);
      }
    }
  }
  return order;
}

/* ------------------------------------------------------------------ functions */
const argc = (args, lo, hi) => args.length >= lo && args.length <= hi;
const agg = (fn) => (c, args) => { const nums = c.numbers(args); return isErr(nums) ? nums : fn(nums); };

function numArgs(c, args, lo, hi, defaults) {
  if (!argc(args, lo, hi)) return E.VALUE;
  const out = [];
  for (let i = 0; i < hi; i += 1) {
    if (i < args.length && args[i][0] !== "blank") {
      const v = c.ev(args[i]);
      if (isErr(v)) return v;
      const n = toNumber(v);
      if (isErr(n)) return n;
      out.push(n);
    } else if (i < lo) out.push(0);
    else out.push(defaults[i - lo] ?? 0);
  }
  return out;
}

const rounder = (mode) => (c, args) => { const n = numArgs(c, args, 1, 2, [0]); return isErr(n) ? n : roundDec(n[0], n[1], mode); };
const unaryMath = (op) => (c, args) => {
  const n = numArgs(c, args, 1, 1, []);
  if (isErr(n)) return n;
  const r = op(n[0]);
  return isErr(r) ? r : finite(r);
};
const textFn = (op) => (c, args) => {
  if (args.length !== 1) return E.VALUE;
  const t = toText(c.ev(args[0]));
  return isErr(t) ? t : op(t);
};
const side = (left) => (c, args) => {
  if (!argc(args, 1, 2)) return E.VALUE;
  const t = toText(c.ev(args[0]));
  if (isErr(t)) return t;
  let n = 1;
  if (args.length === 2) { const v = toNumber(c.ev(args[1])); if (isErr(v)) return v; n = v; }
  if (n < 0) return E.VALUE;
  const k = Math.trunc(n);
  return left ? t.slice(0, k) : (k ? t.slice(-k) : "");
};

function logic(c, args, combine) {
  const vals = [];
  for (const a of args) {
    if (a[0] === "ref" || a[0] === "range") {
      const values = c.refValues(a);
      if (isErr(values)) return values;
      for (const v of values) {
        if (isErr(v)) return v;
        if (typeof v === "boolean") vals.push(v);
        else if (typeof v === "number") vals.push(v !== 0);
      }
      continue;
    }
    const b = toBool(c.ev(a));
    if (isErr(b)) return b;
    vals.push(b);
  }
  return vals.length ? combine(vals) : E.VALUE;
}

function critPairs(c, rng, crit, target) {
  if (rng[0] !== "ref" && rng[0] !== "range") return E.VALUE;
  if (isErr(crit)) return crit;
  const area = c.area(rng);
  if (isErr(area)) return area;
  const [src, c1, r1, c2, r2] = area;
  let out = src; let tc = c1; let tr = r1;
  if (target) {
    if (target[0] !== "ref" && target[0] !== "range") return E.VALUE;
    const tArea = c.area(target);
    if (isErr(tArea)) return tArea;
    [out, tc, tr] = tArea;
  }
  const match = makeCriteria(crit);
  const existing = new Map();
  for (const [cc, rr, v] of src.rangeValues(c1, r1, c2, r2)) existing.set(`${cc},${rr}`, v);
  const size = (c2 - c1 + 1) * (r2 - r1 + 1);
  let blankMatches = match(null);
  if (size > 200000) blankMatches = false;
  const positions = [];
  if (blankMatches) { for (let rr = r1; rr <= r2; rr += 1) for (let cc = c1; cc <= c2; cc += 1) positions.push([cc, rr]); } else {
    for (const key of existing.keys()) positions.push(key.split(",").map(Number));
    positions.sort((a, b) => a[1] - b[1] || a[0] - b[0]);
  }
  const pairs = [];
  for (const [cc, rr] of positions) {
    const v = existing.has(`${cc},${rr}`) ? existing.get(`${cc},${rr}`) : null;
    if (match(v)) pairs.push([v, out.get(tc + (cc - c1), tr + (rr - r1))]);
  }
  return pairs;
}

/* ---- lookups (VLOOKUP / HLOOKUP / INDEX / MATCH) */
/** Excel wildcards for exact text lookups: * any run, ? one character, ~* ~? ~~ literal. */
function wildcard(text) {
  let out = "";
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === "~" && i + 1 < text.length && "*?~".includes(text[i + 1])) { out += escapeRe(text[i + 1]); i += 1; continue; }
    out += ch === "*" ? ".*" : ch === "?" ? "." : escapeRe(ch);
  }
  return new RegExp(`^${out}$`, "is");
}

function exactPos(line, lookup) {
  let hit;
  if (typeof lookup === "boolean") hit = (v) => typeof v === "boolean" && v === lookup;
  else if (typeof lookup === "number") hit = (v) => typeof v === "number" && v === lookup;
  else { const re = wildcard(String(lookup)); hit = (v) => typeof v === "string" && re.test(v); }
  for (const [pos, v] of line) if (hit(v)) return pos;
  return null;
}

/** Sorted lookup: the last value <= lookup (ascending) or >= lookup (descending); other types are skipped. */
function approxPos(line, lookup, descending = false) {
  let best = null;
  for (const [pos, v] of line) {
    if (v === null || v === undefined || isErr(v) || rank(v) !== rank(lookup)) continue;
    const cmp = compare(v, lookup);
    if (isErr(cmp)) continue;
    if (descending ? cmp >= 0 : cmp <= 0) best = pos;
    else break;
  }
  return best;
}

/** [row, value] of the filled cells of the first column (vertical) or [col, value] of the first row. */
function lineValues(calc, c1, r1, c2, r2, vertical) {
  if (vertical) {
    const rows = calc.byCol.get(c1) || [];
    const lo = bisectLeft(rows, r1); const hi = bisectRight(rows, r2);
    return rows.slice(lo, hi).map((r) => [r, calc.get(c1, r)]);
  }
  return [...calc.byCol.keys()].sort((a, b) => a - b).filter((c) => c >= c1 && c <= c2 && refStr(c, r1) in calc.cells).map((c) => [c, calc.get(c, r1)]);
}

function xlookup(c, args, vertical) {
  if (!argc(args, 3, 4)) return E.VALUE;
  const lookup = c.ev(args[0]);
  if (isErr(lookup)) return lookup;
  const area = c.area(args[1]);
  if (isErr(area)) return area;
  const [tgt, c1, r1, c2, r2] = area;
  const k = toNumber(c.ev(args[2]));
  if (isErr(k)) return k;
  const index = Math.trunc(k);
  if (index < 1) return E.VALUE;
  if (index > (vertical ? c2 - c1 + 1 : r2 - r1 + 1)) return E.REF;
  let approx = true;
  if (args.length === 4 && args[3][0] !== "blank") {
    const flag = toBool(c.ev(args[3]));
    if (isErr(flag)) return flag;
    approx = flag;
  }
  if (lookup === null || lookup === undefined) return E.NA;
  const line = lineValues(tgt, c1, r1, c2, r2, vertical);
  const pos = approx ? approxPos(line, lookup) : exactPos(line, lookup);
  if (pos === null) return E.NA;
  const v = vertical ? tgt.get(c1 + index - 1, pos) : tgt.get(pos, r1 + index - 1);
  return v === null || v === undefined ? 0 : v;
}

function indexFn(c, args) {
  if (!argc(args, 2, 3)) return E.VALUE;
  const area = c.area(args[0]);
  if (isErr(area)) return area;
  const [tgt, c1, r1, c2, r2] = area;
  const nums = [];
  for (const a of args.slice(1)) {
    if (a[0] === "blank") { nums.push(0); continue; }
    const v = toNumber(c.ev(a));
    if (isErr(v)) return v;
    nums.push(v);
  }
  const rows = r2 - r1 + 1; const cols = c2 - c1 + 1;
  let r = Math.trunc(nums[0]);
  let k = nums.length > 1 ? Math.trunc(nums[1]) : null;
  if (k === null) {
    if (rows === 1 && cols > 1) { k = r; r = 1; } else k = 1;
  }
  if (r === 0 && rows === 1) r = 1;
  if (k === 0 && cols === 1) k = 1;
  if (r < 1 || k < 1) return E.VALUE;
  if (r > rows || k > cols) return E.REF;
  const v = tgt.get(c1 + k - 1, r1 + r - 1);
  return v === null || v === undefined ? 0 : v;
}

function matchFn(c, args) {
  if (!argc(args, 2, 3)) return E.VALUE;
  const lookup = c.ev(args[0]);
  if (isErr(lookup)) return lookup;
  const area = c.area(args[1]);
  if (isErr(area)) return area;
  const [tgt, c1, r1, c2, r2] = area;
  let mode = 1;
  if (args.length === 3 && args[2][0] !== "blank") {
    const m = toNumber(c.ev(args[2]));
    if (isErr(m)) return m;
    mode = m > 0 ? 1 : m < 0 ? -1 : 0;
  }
  if (c1 !== c2 && r1 !== r2) return E.NA;
  if (lookup === null || lookup === undefined) return E.NA;
  const vertical = c1 === c2;
  const line = lineValues(tgt, c1, r1, c2, r2, vertical);
  const pos = mode === 0 ? exactPos(line, lookup) : approxPos(line, lookup, mode < 0);
  if (pos === null) return E.NA;
  return pos - (vertical ? r1 : c1) + 1;
}

const FUNCS = {
  SUM: agg((n) => finite(fsum(n))),
  AVERAGE: agg((n) => (n.length ? finite(fsum(n) / n.length) : E.DIV0)),
  MIN: agg((n) => (n.length ? n.reduce((a, b) => (b < a ? b : a)) : 0)),
  MAX: agg((n) => (n.length ? n.reduce((a, b) => (b > a ? b : a)) : 0)),
  COUNT: (c, args) => {
    let n = 0;
    for (const a of args) {
      if (a[0] === "ref" || a[0] === "range") { const vals = c.refValues(a); if (isErr(vals)) return vals; n += vals.filter((v) => typeof v === "number").length; continue; }
      const v = c.ev(a);
      if (typeof v === "number" || typeof v === "boolean" || (typeof v === "string" && textToNumber(v) !== null)) n += 1;
    }
    return n;
  },
  COUNTA: (c, args) => {
    let n = 0;
    for (const a of args) {
      if (a[0] === "ref" || a[0] === "range") { const vals = c.refValues(a); if (isErr(vals)) return vals; n += vals.filter((v) => v !== null && v !== undefined).length; continue; }
      if (a[0] !== "blank") n += 1;
    }
    return n;
  },
  COUNTIF: (c, args) => { if (args.length !== 2) return E.VALUE; const p = critPairs(c, args[0], c.ev(args[1]), null); return isErr(p) ? p : p.length; },
  SUMIF: (c, args) => {
    if (!argc(args, 2, 3)) return E.VALUE;
    const p = critPairs(c, args[0], c.ev(args[1]), args.length === 3 ? args[2] : null);
    if (isErr(p)) return p;
    const nums = [];
    for (const [, v] of p) { if (isErr(v)) return v; if (typeof v === "number") nums.push(v); }
    return finite(fsum(nums));
  },
  AVERAGEIF: (c, args) => {
    if (!argc(args, 2, 3)) return E.VALUE;
    const p = critPairs(c, args[0], c.ev(args[1]), args.length === 3 ? args[2] : null);
    if (isErr(p)) return p;
    const nums = [];
    for (const [, v] of p) { if (isErr(v)) return v; if (typeof v === "number") nums.push(v); }
    return nums.length ? finite(fsum(nums) / nums.length) : E.DIV0;
  },
  IF: (c, args) => {
    if (!argc(args, 1, 3)) return E.VALUE;
    const cond = toBool(c.ev(args[0]));
    if (isErr(cond)) return cond;
    if (cond) return args.length > 1 ? c.ev(args[1]) : true;
    return args.length > 2 ? c.ev(args[2]) : false;
  },
  IFERROR: (c, args) => { if (args.length !== 2) return E.VALUE; const v = c.ev(args[0]); return isErr(v) ? c.ev(args[1]) : v; },
  AND: (c, args) => logic(c, args, (v) => v.every(Boolean)),
  OR: (c, args) => logic(c, args, (v) => v.some(Boolean)),
  NOT: (c, args) => { if (args.length !== 1) return E.VALUE; const b = toBool(c.ev(args[0])); return isErr(b) ? b : !b; },
  ROUND: rounder("half"),
  ROUNDUP: rounder("up"),
  ROUNDDOWN: rounder("down"),
  INT: unaryMath((x) => Math.floor(x)),
  MOD: (c, args) => {
    const n = numArgs(c, args, 2, 2, []);
    if (isErr(n)) return n;
    const [a, b] = n;
    return b === 0 ? E.DIV0 : finite(a - b * Math.floor(a / b));
  },
  ABS: unaryMath((x) => Math.abs(x)),
  SQRT: unaryMath((x) => (x < 0 ? E.NUM : Math.sqrt(x))),
  POWER: (c, args) => { const n = numArgs(c, args, 2, 2, []); return isErr(n) ? n : c.binary("^", n[0], n[1]); },
  PRODUCT: agg((n) => (n.length ? finite(n.reduce((a, b) => a * b, 1)) : 0)),
  MEDIAN: agg((n) => {
    if (!n.length) return E.NUM;
    const s = [...n].sort((a, b) => a - b);
    const m = s.length >> 1;
    return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2;
  }),
  STDEV: agg((n) => {
    if (n.length < 2) return E.DIV0;
    const mean = fsum(n) / n.length;
    return Math.sqrt(fsum(n.map((x) => (x - mean) ** 2)) / (n.length - 1));
  }),
  CONCAT: (c, args) => { let out = ""; for (const v of c.scalars(args)) { const t = toText(v); if (isErr(t)) return t; out += t; } return out; },
  LEN: textFn((t) => t.length),
  UPPER: textFn((t) => t.toUpperCase()),
  LOWER: textFn((t) => t.toLowerCase()),
  TRIM: textFn((t) => t.replace(/ +/g, " ").trim()),
  LEFT: side(true),
  RIGHT: side(false),
  PI: (c, args) => (args.length ? E.VALUE : Math.PI),
  VLOOKUP: (c, args) => xlookup(c, args, true),
  HLOOKUP: (c, args) => xlookup(c, args, false),
  INDEX: indexFn,
  MATCH: matchFn,
};
FUNCS.CONCATENATE = FUNCS.CONCAT;

/** Values of one sheet's cells (references to other sheets are #REF! here - use evaluateBook). */
export function evaluateCells(cells) { return new Calc(cells).compute(); }

/** Values of every sheet of a workbook ({sheets: [{name, cells}]} or the sheets array), references across sheets resolved. */
export function evaluateBook(bookOrSheets) {
  const sheets = Array.isArray(bookOrSheets) ? bookOrSheets : (bookOrSheets?.sheets || []);
  return new Book(sheets.map((sh) => [sh.name || "", sh.cells || {}])).compute();
}

/* ------------------------------------------------------------------ reference rewriting */
const renderRef = (col, row, ac, ar) => `${ac ? "$" : ""}${indexToCol(col)}${ar ? "$" : ""}${row + 1}`;

/** Replace references: callbacks get token values [col, row, absCol, absRow, sheet, prefix] and return the new
    text, or null to keep the original. */
function rewrite(formula, onRef, onRange) {
  let toks;
  try { toks = tokenize(formula); } catch { return formula; }
  let out = "";
  let pos = 0;
  let i = 0;
  while (i < toks.length) {
    const t = toks[i];
    if (t.kind === "ref") {
      if (i + 2 < toks.length && toks[i + 1].kind === "colon" && toks[i + 2].kind === "ref") {
        const b = toks[i + 2];
        const repl = onRange(t.value, b.value);
        if (repl !== null && repl !== undefined) { out += formula.slice(pos, t.start) + repl; pos = b.end; }
        i += 3;
        continue;
      }
      const repl = onRef(t.value);
      if (repl !== null && repl !== undefined) { out += formula.slice(pos, t.start) + repl; pos = t.end; }
    }
    i += 1;
  }
  return out + formula.slice(pos);
}

/** Does a reference (qualified with `sheet` or not) in a formula on sheet `home` point at `target`? target null =
    the formula's own sheet changes (unqualified references, and ones naming `home`). */
function pointsAt(sheet, home, target) {
  if (target === null || target === undefined) return sheet === null || sameSheet(sheet, home);
  return sameSheet(sheet !== null ? sheet : home, target);
}

function shiftIndex(v, at, count) {
  if (count > 0) return v >= at ? v + count : v;
  const n = -count;
  if (v < at) return v;
  if (v < at + n) return null;
  return v - n;
}

function shiftSpan(lo, hi, at, count) {
  if (count > 0) return [lo >= at ? lo + count : lo, hi >= at ? hi + count : hi];
  const n = -count;
  const nlo = lo < at ? lo : lo < at + n ? at : lo - n;
  const nhi = hi < at ? hi : hi < at + n ? at - 1 : hi - n;
  return nlo > nhi ? null : [nlo, nhi];
}

/** Rewrite references after inserting (count > 0) or deleting (count < 0) rows/columns at 0-based `at` of sheet
    opts.target; opts.home is the sheet holding the formula (both null: the formula's own sheet changes and only its
    unqualified references move). References to other sheets are left alone. opts may also be a number (= limit). */
export function shiftFormula(formula, axis, at, count, opts = {}) {
  if (!count) return formula;
  const o = typeof opts === "number" || opts === null ? { limit: opts } : opts;
  const target = o.target ?? null;
  const home = o.home ?? null;
  const isRow = axis === "row";
  const bound = o.limit ?? (isRow ? MAX_ROWS : MAX_COLS);
  return rewrite(formula, ([col, row, ac, ar, sheet, prefix]) => {
    if (!pointsAt(sheet, home, target)) return null;
    const idx = shiftIndex(isRow ? row : col, at, count);
    if (idx === null || idx >= bound) return "#REF!";
    return prefix + (isRow ? renderRef(col, idx, ac, ar) : renderRef(idx, row, ac, ar));
  }, (a, b) => {
    if (!pointsAt(a[4], home, target)) return null;
    let c1 = Math.min(a[0], b[0]); let r1 = Math.min(a[1], b[1]); let c2 = Math.max(a[0], b[0]); let r2 = Math.max(a[1], b[1]);
    const span = isRow ? shiftSpan(r1, r2, at, count) : shiftSpan(c1, c2, at, count);
    if (!span || span[1] >= bound) return "#REF!";
    if (isRow) [r1, r2] = span; else [c1, c2] = span;
    return `${a[5]}${renderRef(c1, r1, a[2], a[3])}:${b[5]}${renderRef(c2, r2, b[2], b[3])}`;
  });
}

export function translateFormula(formula, dcol, drow) {
  if (!dcol && !drow) return formula;
  const move = ([col, row, ac, ar]) => {
    const nc = ac ? col : col + dcol; const nr = ar ? row : row + drow;
    if (nc < 0 || nr < 0 || nc >= MAX_COLS || nr >= MAX_ROWS) return null;
    return [nc, nr];
  };
  return rewrite(formula, (v) => { const m = move(v); return m ? v[5] + renderRef(m[0], m[1], v[2], v[3]) : "#REF!"; },
    (a, b) => { const ma = move(a); const mb = move(b); return ma && mb ? `${a[5]}${renderRef(ma[0], ma[1], a[2], a[3])}:${b[5]}${renderRef(mb[0], mb[1], b[2], b[3])}` : "#REF!"; });
}

/** Rewrite every sheet qualifier: mapping(name) gives the new name (unchanged when equal) or null for a sheet that
    no longer exists (the reference becomes #REF!). */
export function mapSheetRefs(formula, mapping) {
  const prefixFor = (sheet) => { const n = mapping(sheet); return n === null || n === undefined ? null : `${quoteSheet(n)}!`; };
  return rewrite(formula, (v) => {
    if (v[4] === null) return null;
    if (mapping(v[4]) === v[4]) return null;
    const pre = prefixFor(v[4]);
    return pre === null ? "#REF!" : pre + renderRef(v[0], v[1], v[2], v[3]);
  }, (a, b) => {
    if (a[4] === null) return null;
    if (mapping(a[4]) === a[4] && (b[4] === null || mapping(b[4]) === b[4])) return null;
    const pre = prefixFor(a[4]);
    if (pre === null) return "#REF!";
    return `${pre}${renderRef(a[0], a[1], a[2], a[3])}:${b[4] !== null ? pre : ""}${renderRef(b[0], b[1], b[2], b[3])}`;
  });
}

/** References to sheet `oldName` now name `newName` (quoted when needed). */
export const renameSheetRefs = (formula, oldName, newName) => mapSheetRefs(formula, (n) => (sameSheet(n, oldName) ? newName : n));
/** References to a deleted sheet become #REF!. */
export const dropSheetRefs = (formula, name) => mapSheetRefs(formula, (n) => (sameSheet(n, name) ? null : n));

function eachFormula(book, fn) {
  for (const sh of book.sheets || []) {
    for (const cell of Object.values(sh.cells || {})) if (cell && cell.f && String(cell.f).includes("!")) cell.f = fn(String(cell.f), sh);
  }
}
/** In place: every formula of the workbook follows a renamed sheet. */
export function renameSheetInBook(book, oldName, newName) { eachFormula(book, (f) => renameSheetRefs(f, oldName, newName)); }
/** In place: formulas that referred to a deleted sheet show #REF! there. */
export function dropSheetInBook(book, name) { eachFormula(book, (f) => dropSheetRefs(f, name)); }

export function shiftRangeText(text, axis, at, count) {
  const body = shiftFormula(`=${text}`, axis, at, count).slice(1);
  return body.includes("#REF!") ? null : body.replace(/\$/g, "");
}

/** Grid geometry of the sheet editor (office-sheet.js ROW_H / DEF_W): floating elements are placed in px from the
    top-left corner of cell A1 and move with inserted / deleted rows and columns. */
export const SHEET_ROW_PX = 26;
export const SHEET_COL_PX = 104;

function colLeft(sheet, col) {
  let total = 0;
  for (let c = 0; c < col; c += 1) {
    const w = sheet.colw?.[indexToCol(c)];
    total += typeof w === "number" ? w : SHEET_COL_PX;
  }
  return total;
}

const r1d = (v) => Math.round(v * 10) / 10;
function shiftElements(before, elements, axis, at, count) {
  if (!elements?.length) return;
  const key = axis === "row" ? "y" : "x";
  let start; let end = 0; let grow;
  if (axis === "row") { start = at * SHEET_ROW_PX; if (count < 0) end = (at - count) * SHEET_ROW_PX; grow = count * SHEET_ROW_PX; } else {
    start = colLeft(before, at); if (count < 0) end = colLeft(before, at - count); grow = count * SHEET_COL_PX;
  }
  for (const e of elements) {
    const pos = Number(e[key]) || 0;
    if (count > 0) { if (pos >= start) e[key] = r1d(pos + grow); } else if (pos >= end) e[key] = r1d(pos - (end - start));
    else if (pos >= start) e[key] = r1d(start);
  }
}

/** Insert (count > 0) or delete (count < 0) rows/columns of a sheet object; returns a new sheet. Its formulas'
    references to itself move; references to other sheets stay (shiftBook handles the whole workbook). */
export function shiftSheet(sheet, axis, at, count) {
  const sh = structuredClone(sheet);
  const isRow = axis === "row";
  const key = isRow ? "rows" : "cols";
  if (count < 0) {
    count = -Math.min(-count, Math.max(0, sh[key] - at));
    if (count === 0) return sh;
  }
  const name = sh.name || null;
  const cells = {};
  for (const [ref, cell] of Object.entries(sh.cells || {})) {
    let c; let r;
    try { [c, r] = parseRef(ref); } catch { continue; }
    const idx = shiftIndex(isRow ? r : c, at, count);
    if (idx === null) continue;
    const nref = isRow ? refStr(c, idx) : refStr(idx, r);
    const ncell = { ...cell };
    if (ncell.f) ncell.f = shiftFormula(ncell.f, axis, at, count, { target: name, home: name });
    cells[nref] = ncell;
  }
  sh.cells = cells;
  if (sh.elements?.length) shiftElements(sheet, sh.elements, axis, at, count);
  const cap = isRow ? LIMITS.rows : LIMITS.cols;
  sh[key] = Math.max(1, Math.min(cap, sh[key] + count));
  if (count > 0) {
    for (const ref of Object.keys(sh.cells)) {
      const [c, r] = parseRef(ref);
      if ((isRow ? r : c) >= sh[key]) delete sh.cells[ref];
    }
  }
  if (!isRow) {
    const colw = {};
    for (const [letters, width] of Object.entries(sh.colw || {})) {
      const idx = shiftIndex(colToIndex(letters), at, count);
      if (idx !== null) colw[indexToCol(idx)] = width;
    }
    sh.colw = colw;
    if (sh.filter && sh.filter.col) {
      const idx = shiftIndex(colToIndex(sh.filter.col), at, count);
      sh.filter = idx === null ? null : { ...sh.filter, col: indexToCol(idx) };
    }
  } else {
    const freeze = Number(sh.freeze || 0);
    if (freeze && at < freeze) sh.freeze = Math.max(0, Math.min(50, count > 0 ? freeze + count : freeze - Math.min(-count, freeze - at)));
  }
  sh.charts = (sh.charts || []).map((ch) => ({ ...ch, range: shiftRangeText(ch.range || "", axis, at, count) })).filter((ch) => ch.range);
  sh.cf = (sh.cf || []).map((cf) => ({ ...cf, range: shiftRangeText(cf.range || "", axis, at, count) })).filter((cf) => cf.range);
  return sh;
}

/** Insert / delete rows or columns of sheet `index` of a workbook; formulas on EVERY sheet that refer to that sheet
    follow (=SUM(Sheet1!B2:B9) on another sheet grows to B2:B10 too). Returns a new workbook. */
export function shiftBook(book, index, axis, at, count) {
  const out = structuredClone(book);
  const sh = out.sheets[index];
  const key = axis === "row" ? "rows" : "cols";
  if (count < 0) {
    count = -Math.min(-count, Math.max(0, Number(sh[key]) - at));
    if (count === 0) return out;
  }
  const target = sh.name || null;
  out.sheets[index] = shiftSheet(sh, axis, at, count);
  if (target === null) return out;
  out.sheets.forEach((other, j) => {
    if (j === index) return;
    for (const cell of Object.values(other.cells || {})) {
      if (cell && cell.f && String(cell.f).includes("!")) cell.f = shiftFormula(cell.f, axis, at, count, { target, home: other.name || null });
    }
  });
  return out;
}

export function usedBounds(cells) {
  let maxC = 0; let maxR = 0;
  for (const ref of Object.keys(cells || {})) {
    try { const [c, r] = parseRef(ref); maxC = Math.max(maxC, c + 1); maxR = Math.max(maxR, r + 1); } catch { /* skip */ }
  }
  return [maxC, maxR];
}

/** Sort data rows (below headerRows) by column `col` using computed values (`values` = the sheet's values computed
    with its workbook, else computed here); formulas move with their rows. */
export function sortRows(sheet, col, { desc = false, headerRows = 1, values: given = null } = {}) {
  const sh = structuredClone(sheet);
  const cells = sh.cells || {};
  const [, usedRows] = usedBounds(cells);
  if (usedRows <= headerRows + 1) return sh;
  const values = given || evaluateCells(cells);
  const rows = [];
  for (let r = headerRows; r < usedRows; r += 1) rows.push(r);
  const keyOf = (r) => {
    const v = values[refStr(col, r)];
    if (v === null || v === undefined || v === "") return [2, 0, ""];
    if (isErr(v)) return [1, 0, v.code];
    if (typeof v === "boolean") return [0, 2, Number(v)];
    if (typeof v === "number") return [0, 0, v];
    return [0, 1, String(v).toLowerCase()];
  };
  const cmp = (a, b) => {
    const ka = keyOf(a); const kb = keyOf(b);
    for (let i = 0; i < 3; i += 1) { if (ka[i] < kb[i]) return -1; if (ka[i] > kb[i]) return 1; }
    return 0;
  };
  const filled = rows.filter((r) => keyOf(r)[0] !== 2);
  const blanks = rows.filter((r) => keyOf(r)[0] === 2);
  filled.sort((a, b) => (desc ? -cmp(a, b) : cmp(a, b)));
  const ordered = [...filled, ...blanks];
  const byRow = new Map();
  for (const [ref, cell] of Object.entries(cells)) {
    const [c, r] = parseRef(ref);
    if (!byRow.has(r)) byRow.set(r, []);
    byRow.get(r).push([c, cell]);
  }
  const next = {};
  for (const [ref, cell] of Object.entries(cells)) { const r = parseRef(ref)[1]; if (r < headerRows || r >= usedRows) next[ref] = cell; }
  rows.forEach((newR, i) => {
    const oldR = ordered[i];
    for (const [c, cell] of byRow.get(oldR) || []) {
      const moved = { ...cell };
      if (moved.f) moved.f = translateFormula(moved.f, 0, newR - oldR);
      next[refStr(c, newR)] = moved;
    }
  });
  sh.cells = next;
  return sh;
}

/* ------------------------------------------------------------------ input & display */
const EPOCH = Date.UTC(1899, 11, 30);
export const dateToSerial = (y, m, d) => Math.round((Date.UTC(y, m - 1, d) - EPOCH) / 86400000);
export function serialToDate(n) {
  const t = EPOCH + Math.floor(n) * 86400000;
  const d = new Date(t);
  return Number.isNaN(d.getTime()) ? null : d.toISOString().slice(0, 10);
}

/** What the user typed -> { value, fmt } (formulas are handled by the caller). */
export function parseInput(text) {
  const s = String(text ?? "").trim();
  if (s === "") return { value: null, fmt: null };
  const up = s.toUpperCase();
  if (up === "TRUE" || up === "FALSE") return { value: up === "TRUE", fmt: null };
  const m = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(s);
  if (m) {
    const y = Number(m[1]); const mo = Number(m[2]); const d = Number(m[3]);
    const dt = new Date(Date.UTC(y, mo - 1, d));
    if (dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d) return { value: dateToSerial(y, mo, d), fmt: "date" };
    return { value: s, fmt: null };
  }
  const num = textToNumber(s);
  if (num !== null) {
    if (s.endsWith("%")) return { value: num, fmt: "percent" };
    if (s.includes("$")) return { value: num, fmt: "currency" };
    return { value: num, fmt: null };
  }
  return { value: s, fmt: null };
}

const nf2 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });

/** Value -> displayed text (same rules as formula.display_value in Python). */
export function formatValue(v, fmt = "general") {
  if (v === null || v === undefined) return "";
  if (isErr(v)) return v.code;
  if (typeof v === "boolean") return v ? "TRUE" : "FALSE";
  if (typeof v === "number") {
    switch (fmt || "general") {
      case "number": return nf2.format(v);
      case "integer": return nf0.format(Math.sign(v) * Math.round(Math.abs(v)));
      case "currency": return v < 0 ? `-$${nf2.format(-v)}` : `$${nf2.format(v)}`;
      case "percent": return `${(v * 100).toFixed(2)}%`;
      case "date": return serialToDate(v) || numberText(v);
      case "text": return numberText(v);
      default: return v === 0 ? "0" : numberText(Number(v.toPrecision(10)));
    }
  }
  return String(v);
}
