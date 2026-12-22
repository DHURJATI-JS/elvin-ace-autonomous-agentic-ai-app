/*! Elvin Ace - code-github.js: connect / disconnect GitHub (the token is checked with GitHub, stored encrypted and
    never shown again - only "connected as <login>"), GitHub account, statistics, suggestions, every repository
    (search + filters, AJAX pagination) and a read-only viewer (README, files, commits). Nothing on GitHub is ever
    changed here. */
import { api, qs } from "../core/api.js";
import { $, confirmDialog, debounce, el, fmtBytes, timeAgo, toast } from "../core/ui.js";
import { liveList } from "../core/list.js";
import { onSync } from "../core/realtime.js";
import { setMarkdown } from "../core/md.js";
import { errorText } from "./code-common.js";

const root = $("#gh-page");
const configured = root?.dataset.configured === "yes";

/* ---------------------------------------------------------------- connection (the token is never shown) */
const conn = $("#gh-connection");

function connectForm() {
  const form = $("#gh-connect-template").content.firstElementChild.cloneNode(true);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = form.querySelector("#gh-token");
    const token = input.value.trim();
    input.value = ""; // never kept in the page
    if (!token) return;
    if (!/^[A-Za-z0-9_]{20,255}$/.test(token)) {
      toast("That does not look like a GitHub token (letters, digits and _ only - for example ghp_… or github_pat_…). Nothing was sent.", { level: "error", title: "Not connected" });
      return;
    }
    const btn = form.querySelector("#gh-connect-btn");
    btn.disabled = true;
    try {
      const r = await api.post("/api/code/github/connect", { token });
      toast(`Connected as @${r.login} - the token is stored encrypted.`, { level: "success" });
      window.__elvinForceReload = true;
      location.reload();
    } catch (err) { toast(errorText(err), { level: "error", title: "Not connected" }); } finally { btn.disabled = false; }
  });
  return form;
}

async function disconnect() {
  const ok = await confirmDialog("Disconnect GitHub?", "The token saved in Elvin Ace is deleted. Nothing on GitHub changes - revoke the token on GitHub as well if you no longer need it.", { okLabel: "Disconnect", danger: true });
  if (!ok) return;
  try {
    const r = await api.post("/api/code/github/disconnect", {});
    toast(r.message, { level: "success" });
    window.__elvinForceReload = true;
    location.reload();
  } catch (err) { toast(errorText(err), { level: "error" }); }
}

async function loadConnection() {
  if (!conn) return;
  let c;
  try { c = await api.get("/api/code/github/connection"); } catch (e) { conn.replaceChildren(el("div", { class: "alert alert-error", text: errorText(e) })); return; }
  const kids = [];
  if (c.connected) {
    const where = c.source === "ui" ? `token saved encrypted in Elvin Ace${c.connected_at ? ` · since ${new Date(c.connected_at).toLocaleDateString()}` : ""}` : "token from GITHUB_TOKEN in .env";
    kids.push(el("div", { class: "flex flex-wrap items-center gap-3" },
      el("span", { class: "size-2.5 rounded-full bg-ok shrink-0" }),
      el("div", { class: "min-w-0 flex-1" },
        el("div", { class: "font-medium", text: c.login ? `Connected as @${c.login}` : "Connected" }),
        el("div", { class: "text-[12px] text-ink-faint", text: `${where}${c.scopes?.length ? ` · scopes: ${c.scopes.join(", ")}` : ""}${c.error ? ` · ${c.error}` : ""}` })),
      c.can_disconnect ? el("button", { title: "Delete the stored token. Your repositories on GitHub stay", type: "button", class: "btn btn-sm btn-danger", onclick: disconnect }, "Disconnect") : null));
    const details = el("details", { class: "text-[13px]" }, el("summary", { title: "Use another access token", class: "cursor-pointer text-ink-muted", text: c.source === "ui" ? "Replace the token" : "Connect a different token (preferred over .env)" }), el("div", { class: "pt-2" }, connectForm()));
    kids.push(details);
  } else {
    kids.push(el("div", { class: "flex items-center gap-2" }, el("span", { class: "size-2.5 rounded-full bg-warn" }), el("span", { class: "font-medium", text: "GitHub is not connected" })), connectForm());
  }
  if (Boolean(c.connected) !== configured) {
    kids.push(el("div", { class: "alert alert-info flex flex-wrap items-center gap-2" }, el("span", { text: "The connection changed on another device." }),
      el("button", { title: "Try to read GitHub again", type: "button", class: "btn btn-sm ml-auto", onclick: () => location.reload() }, "Reload")));
  }
  conn.replaceChildren(...kids);
}
loadConnection();
onSync("code_github", () => loadConnection());

/** replaceChildren that skips null/false (the DOM API would print them as text). */
function fill(node, ...kids) {
  node.replaceChildren(...kids.filter((k) => k !== null && k !== undefined && k !== false));
}

function ext(href, text, cls = "text-brand-400 underline underline-offset-2 break-all") {
  return el("a", { title: "Open on GitHub in a new tab", href, target: "_blank", rel: "noopener noreferrer", class: cls, text });
}

function tile(label, value, hint = "") {
  const shown = value === null || value === undefined ? "–" : String(value);
  return el("div", { class: "card p-3" },
    el("div", { class: "text-[11px] uppercase tracking-wide text-ink-faint", text: label }),
    el("div", { class: "text-xl font-semibold tabular-nums mt-0.5", text: shown }),
    hint ? el("div", { class: "text-[11px] text-ink-faint", text: hint }) : null);
}

function renderOverview(data) {
  const a = data.account || {};
  const s = data.stats || {};
  fill($("#gh-account"),
    el("div", { class: "flex items-center gap-3" },
      el("div", { class: "avatar size-11 text-base", text: (a.login || "?").slice(0, 1).toUpperCase() }),
      el("div", { class: "min-w-0" }, el("div", { class: "font-semibold truncate", text: a.name || a.login }),
        ext(a.html_url, `@${a.login}`, "text-sm text-brand-400 hover:underline"))),
    a.bio ? el("p", { class: "text-[13px] text-ink-muted mt-2", text: a.bio }) : null,
    el("div", { class: "text-[11.5px] text-ink-faint mt-2", text: `Member since ${a.created_at ? new Date(a.created_at).toLocaleDateString() : "?"}${s.refreshed_at ? ` · updated ${timeAgo(s.refreshed_at)}` : ""}` }));
  $("#gh-stats").replaceChildren(
    tile("Repositories", s.repos_total, `${s.repos_owned ?? 0} own · ${s.forks_owned ?? 0} forks`),
    tile("Stars", s.stars, `${s.forks_received ?? 0} forks of yours`),
    tile("Followers", s.followers, `following ${s.following ?? 0}`),
    tile("Open pull requests", s.open_prs, `${s.merged_prs ?? "–"} merged in total`),
    tile("Open issues", s.open_issues, "opened by you"),
    tile("Review requests", s.review_requests, "waiting for you"),
    tile("Notifications", s.unread_notifications, s.unread_notifications === null ? "token scope missing" : "unread"),
    tile("Private", s.private, `${s.archived ?? 0} archived · ${s.org_repos ?? 0} in orgs`));
  const c = s.contributions_90d;
  const contrib = $("#gh-contrib");
  if (c) {
    contrib.classList.remove("hidden");
    contrib.replaceChildren(el("div", { class: "font-semibold mb-2", text: "Contributions in the last 90 days" }),
      el("div", { class: "grid grid-cols-2 sm:grid-cols-5 gap-2" }, tile("Commits", c.commits), tile("Pull requests", c.pull_requests),
        tile("Issues", c.issues), tile("Reviews", c.reviews), tile("New repositories", c.repos_created)));
  } else contrib.classList.add("hidden");
  const tips = data.suggestions || [];
  const box = $("#gh-suggestions");
  box.classList.toggle("hidden", !tips.length);
  box.replaceChildren(el("div", { class: "font-semibold", text: "Suggestions" }),
    el("ul", { class: "space-y-1.5" }, ...tips.map((t) => el("li", { class: "flex gap-2 text-[13px]" },
      el("span", { class: "badge badge-brand shrink-0", text: t.kind }), el("span", { class: "text-ink-muted", text: t.text })))));
}

async function loadOverview(refresh = false) {
  try {
    const data = await api.get(`/api/code/github/account${qs({ refresh: refresh ? 1 : "" })}`);
    if (data.configured === false) return;
    renderOverview(data);
  } catch (e) {
    fill($("#gh-account"),el("div", { class: "alert alert-error", text: errorText(e) }));
    $("#gh-stats").replaceChildren();
  }
}

/* ------------------------------------------------------------------ repositories */
let selected = null;

function repoRow(r) {
  const row = el("button", { type: "button", class: "w-full text-left rounded-xl border border-line px-3 py-2 hover:border-brand-500/50 hover:bg-surface-2 transition space-y-1" },
    el("div", { class: "flex items-center gap-2 min-w-0" },
      el("span", { class: "font-medium truncate", text: r.full_name }),
      el("span", { class: `badge ml-auto shrink-0 ${r.private ? "" : "badge-ok"}`, text: r.private ? "private" : "public" }),
      r.fork ? el("span", { class: "badge shrink-0", text: "fork" }) : null,
      r.archived ? el("span", { class: "badge badge-warn shrink-0", text: "archived" }) : null),
    r.description ? el("div", { class: "text-[12.5px] text-ink-muted line-clamp-2", text: r.description }) : null,
    el("div", { class: "flex flex-wrap gap-3 text-[11px] text-ink-faint" },
      r.language ? el("span", { text: r.language }) : null,
      el("span", { text: `★ ${r.stars}` }), el("span", { text: `forks ${r.forks}` }),
      r.license ? el("span", { text: r.license }) : null,
      r.pushed_at ? el("span", { text: `pushed ${timeAgo(r.pushed_at)}` }) : null));
  row.addEventListener("click", () => openRepo(r));
  return row;
}

const params = { q: "", filter: "all" };
let list = null;
if (configured) {
  list = liveList({ container: $("#gh-repos"), url: "/api/code/github/repos", render: repoRow, params, limit: 30,
    key: (r) => r.full_name, empty: "No repositories match.",
    onLoaded: (pg) => { $("#gh-count").textContent = pg.total !== null && pg.total !== undefined ? `${pg.total} repositor${pg.total === 1 ? "y" : "ies"}` : ""; } });
  const apply = debounce(() => list.setParams({ q: $("#gh-q").value.trim(), filter: $("#gh-filter").value }), 300);
  $("#gh-q").addEventListener("input", apply);
  $("#gh-filter").addEventListener("change", apply);
  $("#gh-refresh").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      await loadOverview(true);
      await list.setParams({ q: $("#gh-q").value.trim(), filter: $("#gh-filter").value });
      toast("GitHub data refreshed", { level: "success" });
    } finally { btn.disabled = false; }
  });
  loadOverview(false);
}

/* ------------------------------------------------------------------ viewer */
const viewer = $("#gh-viewer");

function tabButton(label, active, onclick) {
  return el("button", { type: "button", class: `px-3 py-1.5 text-sm border-b-2 -mb-px ${active ? "border-brand-500 text-ink font-medium" : "border-transparent text-ink-muted hover:text-ink"}`, onclick }, label);
}

async function openRepo(r, tab = "readme", path = "") {
  selected = r;
  const [owner, name] = r.full_name.split("/");
  const base = `/api/code/github/repos/${encodeURIComponent(owner)}/${encodeURIComponent(name)}`;
  const body = el("div", { class: "min-w-0" }, el("div", { class: "skeleton h-40" }));
  fill(viewer,
    el("div", { class: "flex flex-wrap items-center gap-2" }, el("h3", { class: "font-semibold break-all", text: r.full_name }),
      ext(r.html_url, "open on GitHub ↗", "ml-auto text-xs text-brand-400 hover:underline")),
    r.description ? el("p", { class: "text-[13px] text-ink-muted", text: r.description }) : null,
    el("div", { class: "flex gap-1 border-b border-line" },
      tabButton("README", tab === "readme", () => openRepo(r, "readme")),
      tabButton("Files", tab === "files", () => openRepo(r, "files", "")),
      tabButton("Commits", tab === "commits", () => openRepo(r, "commits"))),
    body);
  try {
    if (tab === "readme") {
      const res = await api.get(`${base}/readme`);
      if (selected !== r) return;
      if (res.missing) body.replaceChildren(el("div", { class: "empty py-8", text: "This repository has no README." }));
      else {
        const md = el("div", { class: "prose-chat max-h-[65vh] overflow-y-auto scrollbar-thin" });
        setMarkdown(md, res.text);
        fill(body, md, res.truncated ? el("p", { class: "text-xs text-ink-faint", text: "README truncated (very long)." }) : null);
      }
    } else if (tab === "files") {
      const res = await api.get(`${base}/files${qs({ path })}`);
      if (selected !== r) return;
      const crumbs = el("div", { class: "flex flex-wrap items-center gap-1 text-[12.5px] mb-2" },
        el("button", { title: "Go to the top folder", type: "button", class: "text-brand-400 hover:underline", onclick: () => openRepo(r, "files", "") }, name));
      let acc = "";
      for (const part of (res.path || "").split("/").filter(Boolean)) {
        acc = acc ? `${acc}/${part}` : part;
        const target = acc;
        crumbs.append(el("span", { class: "text-ink-faint", text: "/" }),
          el("button", { title: "Open this folder", type: "button", class: "text-brand-400 hover:underline", onclick: () => openRepo(r, "files", target) }, part));
      }
      if (res.entries) {
        fill(body, crumbs, el("ul", { class: "divide-y divide-line rounded-xl border border-line max-h-[60vh] overflow-y-auto scrollbar-thin" },
          ...res.entries.map((e) => el("li", {}, el("button", { type: "button", class: "w-full text-left px-3 py-1.5 flex gap-2 hover:bg-surface-2 text-[13px]", onclick: () => openRepo(r, "files", e.path) },
            el("span", { class: e.type === "dir" ? "text-brand-400" : "text-ink-faint", text: e.type === "dir" ? "▸" : "·" }),
            el("span", { class: "truncate flex-1", text: e.name }),
            e.type === "file" ? el("span", { class: "text-[11px] text-ink-faint", text: fmtBytes(e.size) }) : null)))),
        res.entries.length ? null : el("div", { class: "empty py-6", text: "Empty folder." }));
      } else if (res.file) {
        const f = res.file;
        const content = f.text !== undefined
          ? el("pre", { class: "rounded-xl bg-[#0b0d14] text-[#dfe3f0] p-3 text-[12px] leading-5 overflow-auto max-h-[60vh] whitespace-pre", text: f.text })
          : el("div", { class: "alert alert-info", text: f.binary ? "Binary file - open it on GitHub." : "File too large to preview here - open it on GitHub." });
        body.replaceChildren(crumbs, el("div", { class: "flex items-center gap-2 text-xs text-ink-faint mb-2" }, `${fmtBytes(f.size)}`, f.html_url ? ext(f.html_url, "view on GitHub ↗", "ml-auto text-brand-400 hover:underline") : null), content);
      }
    } else {
      const res = await api.get(`${base}/commits`);
      if (selected !== r) return;
      body.replaceChildren(res.items.length ? el("ul", { class: "divide-y divide-line rounded-xl border border-line" },
        ...res.items.map((c) => el("li", { class: "px-3 py-2 flex gap-3 items-baseline text-[13px]" },
          c.html_url ? ext(c.html_url, c.short, "font-mono text-[12px] text-brand-400 shrink-0") : el("code", { text: c.short }),
          el("span", { class: "flex-1 min-w-0 truncate", text: c.message }),
          el("span", { class: "text-[11px] text-ink-faint shrink-0", text: `${c.author} · ${timeAgo(c.date)}` }))))
        : el("div", { class: "empty py-8", text: "No commits yet." }));
    }
  } catch (e) {
    if (selected === r) body.replaceChildren(el("div", { class: "alert alert-error", text: errorText(e) }));
  }
}
