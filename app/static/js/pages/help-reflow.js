/*! Elvin Ace - help-reflow.js: GitHub-style soft wraps for the Docs page. The project's Markdown is hard-wrapped at
    120 columns; core/md.js (built for chat) turns every newline into <br> and ends a list at an indented
    continuation line. reflow() joins wrapped paragraph, list-item and quote lines first. Fenced code, headings, tables,
    rules and hard breaks (two trailing spaces) are never touched, so md.js renders exactly the headings - and anchors -
    that app/services/docs_index.py indexed (tests/test_help_docs_md.py checks every document). No DOM: Node can test it. */

const FENCE = /^(`{3,})\s*([\w+#.-]*).*$/; // the same fence rule as md.js
const HEADING = /^(#{1,4})\s+(.*)$/;
const LIST = /^\s*([-*+]|\d+[.)])\s+/;
const QUOTE = /^\s*>\s?/;
const RULE = /^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/;
const TABLE = /^\s*\|/;
const HARD_BREAK = / {2,}$/;
const CALLOUT = /^\s*>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$/i;

export function reflow(src) {
  const lines = String(src ?? "").replace(/\r\n?/g, "\n").split("\n");
  const out = [];
  let open = null; // what the last output line can absorb: "para" | "list" | "quote" | null
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    const fence = line.match(FENCE);
    if (fence) { // copied verbatim up to its closer (or the end), exactly like md.js reads it
      const closer = new RegExp(`^${fence[1]}\`*\\s*$`);
      out.push(line);
      for (i += 1; i < lines.length; i += 1) {
        out.push(lines[i]);
        if (closer.test(lines[i])) break;
      }
      open = null;
      continue;
    }
    const last = out.length - 1;
    if (QUOTE.test(line)) {
      if (open === "quote" && !HARD_BREAK.test(out[last]) && !CALLOUT.test(out[last])) {
        out[last] = `${out[last].trimEnd()} ${line.replace(QUOTE, "").trim()}`;
      } else {
        out.push(line);
      }
      open = "quote";
      continue;
    }
    if (!line.trim() || HEADING.test(line) || RULE.test(line) || TABLE.test(line)) {
      out.push(line);
      open = null;
      continue;
    }
    if (LIST.test(line)) {
      out.push(line);
      open = "list";
      continue;
    }
    if ((open === "para" || open === "list") && !HARD_BREAK.test(out[last])) {
      out[last] = `${out[last].trimEnd()} ${line.trim()}`; // a soft wrap (CommonMark: lazy continuation)
    } else {
      out.push(line);
      open = "para";
    }
  }
  return out.join("\n");
}
