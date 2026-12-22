/*! Elvin Ace - Memory page, section "Tables": the user's data tables. List, one table with sorting, paging, a filter and
    editing in place, upload of a sheet, CSV export and deleting (always after a dialog). #tables-12 opens table 12.
    Live on every device (sync "data_table"). Server: app/routers/data_tables.py. */
import { api, qs } from "../core/api.js";
import { $, busy, confirmDialog, debounce, dialog, el, promptDialog, timeAgo, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";

const PAGE = 25;
const TYPE_HINT = { text: "text", number: "number", date: "date, e.g. 2026-03-31", currency: "amount", "yes/no": "yes or no" };
let open = null; // the table that is shown
let view = { offset: 0, sort: null, descending: false, q: "" };
let editing = false; // a cell is being edited: a live update waits until it is saved
let stale = false;
let request = 0;
let arriving = true;

const countOf = (n, word) => `${Number(n).toLocaleString()} ${word}${n === 1 ? "" : "s"}`;
const fail = (e) => toast(e.message, { level: "error", title: "Tables" });

/* ------------------------------------------------------------------ the list */
function sourceBadge(t) {
  if (t.source === "upload") return el("span", { class: "badge", title: `Stored from the file ${t.source_name || ""}`, text: "uploaded" });
  return el("span", { class: "badge badge-brand", title: "Made by the AI in a chat", text: "made in chat" });
}

function tableRow(t) {
  const name = el("button", { class: "font-medium text-left hover:text-brand-400 break-words", type: "button", title: `Open the table ${t.name}`, text: t.name });
  name.addEventListener("click", () => show(t.id));
  const del = el("button", { class: "btn-ghost btn-xs text-bad", type: "button", title: `Delete the table ${t.name} and all of its rows`, text: "Delete" });
  del.addEventListener("click", () => remove(t));
  return el("div", { class: "py-2.5 flex flex-wrap items-center gap-x-3 gap-y-1.5 animate-fade" },
    el("div", { class: "min-w-0 flex-1 basis-56" }, name,
      el("div", { class: "flex flex-wrap items-center gap-1.5 text-xs text-ink-muted" },
        el("span", { class: "tabular-nums", text: countOf(t.rows, "row") }), sourceBadge(t),
        t.api_key_id ? el("span", { class: "badge badge-warn", title: "Made in the chat of this API key: only that chat can use it", text: `API key: ${t.api_key_name || t.api_key_id}` }) : null,
        el("span", { text: `changed ${timeAgo(t.updated_at)}` })),
      el("p", { class: "text-xs text-ink-faint break-words", text: t.columns.map((c) => c.name).join(", ") })),
    el("div", { class: "flex items-center gap-1 shrink-0" },
      el("a", { class: "btn-ghost btn-xs", href: `/api/tables/${t.id}/export.csv`, download: "", title: `Download ${t.name} as a CSV file`, text: "CSV" }), del));
}

const list = liveList({ container: $("#tables-list"), url: "/api/tables", render: tableRow, entity: "data_table", limit: 20,
  empty: "No tables yet.", onLoaded: (page) => {
    $("#tables-count").textContent = String(page.total ?? 0);
    if (arriving && location.hash === "#tables") $("#tables").scrollIntoView({ block: "start" }); // the page above it has grown
    arriving = false;
  } });

async function remove(t) {
  const ok = await confirmDialog(`Delete the table “${t.name}”?`, `The table and its ${countOf(t.rows, "row")} are deleted on every device. This cannot be undone.`,
    { danger: true, okLabel: "Delete table" });
  if (!ok) return;
  try {
    await api.del(`/api/tables/${t.id}`);
    toast(`Deleted “${t.name}”.`, { level: "success" });
    if (open?.id === t.id) close();
    list.reload();
  } catch (e) { fail(e); }
}

/* ------------------------------------------------------------------ one table */
async function show(id) {
  try { open = await api.get(`/api/tables/${id}`); } catch (e) { fail(e); close(); return; }
  view = { offset: 0, sort: null, descending: false, q: "" };
  $("#table-filter").value = "";
  toggle(true);
  about();
  await rows();
  if (location.hash !== `#tables-${id}`) history.replaceState(null, "", `#tables-${id}`);
  $("#tables").scrollIntoView({ block: "start" });
}

function close() {
  open = null;
  toggle(false);
  if (location.hash.startsWith("#tables-")) history.replaceState(null, "", "#tables");
}

function toggle(one) {
  $("#tables-list-view").hidden = one;
  $("#table-view").hidden = !one;
  $("#tables-back").hidden = !one;
  $("#tables-upload").hidden = one;
}

function about() {
  $("#table-name").textContent = open.name;
  $("#table-export").href = `/api/tables/${open.id}/export.csv`;
  const from = open.source === "upload" ? `uploaded from ${open.source_name || "a file"}` : open.chat_title ? `made in the chat “${open.chat_title}”` : "made in a chat";
  $("#table-about").textContent = [open.description, countOf(open.rows, "row"), from, `changed ${timeAgo(open.updated_at)}`].filter(Boolean).join(" · ");
}

function heading(column, i) {
  const active = view.sort === i;
  const button = el("button", { class: "inline-flex items-center gap-1 font-semibold hover:text-ink py-2", type: "button",
    title: active && !view.descending ? `Sort by ${column.name}, highest first` : `Sort by ${column.name}` },
    column.name, column.currency ? el("span", { class: "font-normal text-ink-faint", text: column.currency }) : null,
    el("span", { "aria-hidden": "true", text: active ? (view.descending ? "▼" : "▲") : "" }));
  button.addEventListener("click", () => {
    view = { ...view, offset: 0, sort: i, descending: active ? !view.descending : false };
    rows();
  });
  return el("th", { class: `px-3 ${numeric(column) ? "text-right" : ""}`, scope: "col", "aria-sort": active ? (view.descending ? "descending" : "ascending") : "none" }, button);
}

const numeric = (column) => column.type === "number" || column.type === "currency";

async function rows() {
  if (!open) return;
  const mine = ++request;
  const id = open.id;
  let page;
  try {
    page = await api.get(`/api/tables/${id}/rows${qs({ offset: view.offset, limit: PAGE, sort: view.sort, descending: view.descending || null, q: view.q })}`);
  } catch (e) { if (mine === request) fail(e); return; }
  if (mine !== request || open?.id !== id) return; // a newer request is on its way
  if (!page.items.length && view.offset) { view.offset = Math.max(0, view.offset - PAGE); rows(); return; } // the last row of a page went
  $("#table-head").replaceChildren(el("tr", {}, ...open.columns.map(heading), el("th", { class: "px-2 w-10", scope: "col" }, el("span", { class: "sr-only", text: "Delete" }))));
  $("#table-body").replaceChildren(...(page.items.length ? page.items.map(rowNode) : [el("tr", {}, el("td", { class: "px-3 py-6 text-center text-ink-faint", colspan: open.columns.length + 1,
    text: view.q ? "No row contains this text." : "This table has no rows yet." }))]));
  const last = page.offset + page.items.length;
  $("#table-range").textContent = page.total ? `${page.offset + 1}–${last} of ${page.total.toLocaleString()}` : "";
  $("#table-prev").disabled = !page.offset;
  $("#table-next").disabled = page.next_offset === null;
}

function rowNode(row) {
  const node = el("tr", { class: "hover:bg-surface-2/60" }, ...open.columns.map((column, i) => cellNode(row, column, i)));
  const del = el("button", { class: "btn-icon size-7", type: "button", title: "Delete this row", "aria-label": "Delete this row", text: "✕" });
  del.addEventListener("click", () => removeRow(row));
  node.append(el("td", { class: "px-2 text-right" }, del));
  return node;
}

function cellNode(row, column, i) {
  const td = el("td", { class: `px-3 py-1 ${numeric(column) ? "text-right tabular-nums" : ""} ${column.type === "text" && (row.cells[i] || "").length > 40 ? "cell-text" : ""}` });
  const paint = () => {
    const text = row.cells[i];
    const button = el("button", { class: `min-h-8 w-full ${numeric(column) ? "text-right" : "text-left"} rounded-md px-1 hover:bg-surface-3`, type: "button",
      title: `Change ${column.name}`, "aria-label": `${column.name}: ${text || "empty"}. Change it` }, text || el("span", { class: "text-ink-faint", text: "–" }));
    button.addEventListener("click", () => edit(td, row, column, i, paint));
    td.replaceChildren(button);
    return button;
  };
  paint();
  return td;
}

function field(column, value) {
  if (column.type === "yes/no") {
    const select = el("select", { title: column.name, class: "input input-xs w-auto", "aria-label": column.name },
      el("option", { value: "", text: "–" }), el("option", { value: "yes", text: "yes" }), el("option", { value: "no", text: "no" }));
    select.value = value || "";
    return select;
  }
  const dated = column.type === "date" && (!value || /^\d{4}-\d{2}-\d{2}$/.test(value)); // a time of day is kept as text
  const input = el("input", { class: "input input-xs w-full min-w-28", type: dated ? "date" : "text", "aria-label": column.name, title: `${column.name} (${TYPE_HINT[column.type] || "text"})`,
    maxlength: dated ? null : 500, inputmode: numeric(column) ? "decimal" : null, autocomplete: "off" });
  input.value = value || "";
  return input;
}

/** Edit one value in place: Enter or leaving the field saves, Esc keeps the old value. */
function edit(td, row, column, i, paint) {
  if (editing) return;
  editing = true;
  const input = field(column, row.raw[i]);
  const before = input.value;
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    if (save && input.value !== before) {
      input.disabled = true;
      try {
        Object.assign(row, await api.patch(`/api/tables/${open.id}/rows/${row.id}`, { column: i, value: input.value.trim() || null }));
      } catch (e) { // keep what was typed, so it can be corrected
        fail(e);
        done = false;
        input.disabled = false;
        input.focus();
        return;
      }
    }
    editing = false;
    const button = paint();
    if (save !== "left") button.focus();
    if (stale) { stale = false; refresh(); }
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    if (e.key === "Escape") { e.stopPropagation(); finish(false); }
  });
  input.addEventListener("blur", () => finish("left"));
  td.replaceChildren(input);
  input.focus();
  if (input.type === "text") input.select();
}

async function removeRow(row) {
  const what = row.cells.filter(Boolean).slice(0, 4).join(" · ");
  if (!(await confirmDialog("Delete this row?", `${what || "This empty row"}\n\nThis cannot be undone.`, { danger: true, okLabel: "Delete row" }))) return;
  try { await api.del(`/api/tables/${open.id}/rows/${row.id}`); toast("Row deleted.", { level: "success" }); refresh(); } catch (e) { fail(e); }
}

async function addRow() {
  const fields = open.columns.map((column) => field(column, ""));
  const body = el("div", { class: "space-y-2" }, ...open.columns.map((column, i) =>
    el("label", { class: "block space-y-1" }, el("span", { class: "label", text: `${column.name} (${column.currency || TYPE_HINT[column.type] || "text"})` }), fields[i])));
  const ok = await dialog({ title: `Add a row to “${open.name}”`, body, actions: [{ label: "Cancel", value: false, kind: "ghost" }, { label: "Add row", value: true, kind: "primary" }] });
  if (ok !== true) return;
  const cells = fields.map((f) => f.value.trim() || null);
  if (!cells.some(Boolean)) { toast("Fill in at least one value.", { level: "warn" }); return; }
  try { await api.post(`/api/tables/${open.id}/rows`, { cells }); toast("Row added.", { level: "success" }); refresh(); } catch (e) { fail(e); }
}

async function rename() {
  const name = await promptDialog("Rename this table", { label: "Name", value: open.name });
  if (!name || name.trim() === open.name) return;
  try { open = await api.patch(`/api/tables/${open.id}`, { name: name.trim() }); about(); toast("Renamed.", { level: "success" }); } catch (e) { fail(e); }
}

async function refresh() {
  if (!open) return;
  if (editing) { stale = true; return; }
  try { open = await api.get(`/api/tables/${open.id}`); } catch (e) { if (e.status === 404) { toast("This table was deleted.", { level: "warn" }); close(); } return; }
  about();
  rows();
}

/* ------------------------------------------------------------------ upload */
async function upload(file) {
  const button = $("#tables-upload");
  busy(button, true, "Storing…");
  try {
    const form = new FormData();
    form.append("file", file);
    form.append("purpose", "sheet");
    const stored = await api.post("/api/data/upload", form);
    const table = await api.post("/api/tables/import", { file_id: stored.id });
    toast([`Stored “${table.name}” with ${countOf(table.rows, "row")}.`, ...(table.notes || [])].join(" "), { level: "success", timeout: 8000 });
    list.reload();
    show(table.id);
  } catch (e) { fail(e); } finally { busy(button, false); }
}

/* ------------------------------------------------------------------ wiring */
$("#tables-upload").addEventListener("click", () => $("#tables-file").click());
$("#tables-file").addEventListener("change", (e) => {
  const [file] = e.target.files;
  e.target.value = "";
  if (file) upload(file);
});
$("#tables-back").addEventListener("click", close);
$("#table-rename").addEventListener("click", rename);
$("#table-delete").addEventListener("click", () => remove(open));
$("#table-add-row").addEventListener("click", addRow);
$("#table-filter").addEventListener("input", debounce((e) => { view = { ...view, offset: 0, q: e.target.value.trim() }; rows(); }, 250));
$("#table-prev").addEventListener("click", () => { view.offset = Math.max(0, view.offset - PAGE); rows(); });
$("#table-next").addEventListener("click", () => { view.offset += PAGE; rows(); });
const fromHash = () => {
  const id = /^#tables-(\d+)$/.exec(location.hash)?.[1];
  if (id && Number(id) !== open?.id) show(Number(id));
};
window.addEventListener("hashchange", fromHash);
onSync("data_table", debounce(refresh, 300));
fromHash();
