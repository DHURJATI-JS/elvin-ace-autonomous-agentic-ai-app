/*! Elvin Ace - code-git.js: a project's local git status, push to GitHub (approval first), create a repository,
    push history (live across devices). Nothing is pushed or created until the user approves the exact plan. */
import { api } from "../core/api.js";
import { $, busy, el, timeAgo, toast } from "../core/ui.js";
import { onSync } from "../core/realtime.js";
import { liveList } from "../core/list.js";
import { errorText, page, sevBadge } from "./code-common.js";

const { projectId } = page();
const statusBox = $("#git-status");
const resultBox = $("#push-result");

function link(href, text) {
  return el("a", { title: "Open on GitHub in a new tab", href, target: "_blank", rel: "noopener noreferrer", class: "text-brand-400 underline underline-offset-2 break-all", text });
}

function renderStatus(s) {
  const out = [];
  if (!s.git_installed) out.push(el("div", { class: "alert alert-error", text: "Git is not installed on this computer." }));
  if (s.problems?.length) out.push(...s.problems.map((p) => el("div", { class: "alert alert-error", text: p })));
  const facts = el("div", { class: "flex flex-wrap gap-2 text-xs" },
    el("span", { class: `badge ${s.is_repo ? "badge-ok" : ""}`, text: s.is_repo ? "git repository" : "not a git repository yet" }),
    s.branch ? el("span", { class: "badge badge-brand", text: `branch ${s.branch}` }) : null,
    s.changes !== null && s.changes !== undefined ? el("span", { class: `badge ${s.changes ? "badge-warn" : "badge-ok"}`, text: s.changes ? `${s.changes} uncommitted change(s)` : "clean" }) : null,
    el("span", { class: "badge", text: s.folder || "" }));
  out.push(facts);
  if (!s.is_repo) out.push(el("p", { class: "text-ink-muted text-[13px]", text: "The first push creates the repository (git init) - after your approval." }));
  if (s.remotes?.length) {
    out.push(el("div", { class: "space-y-1" }, el("div", { class: "label", text: "Remotes" }),
      ...s.remotes.map((r) => el("div", { class: "text-[13px] font-mono break-all" }, `${r.name}  `, /^https:\/\//.test(r.url) ? link(r.url.replace(/\.git$/, ""), r.url) : r.url))));
  }
  if (s.commits?.length) {
    out.push(el("div", { class: "label", text: "Recent commits" }), el("ul", { class: "divide-y divide-line rounded-xl border border-line" },
      ...s.commits.map((c) => el("li", { class: "px-3 py-2 flex gap-3 items-baseline" },
        el("code", { class: "text-[12px] text-brand-400 shrink-0", text: c.short }),
        el("span", { class: "min-w-0 flex-1 truncate", text: c.message }),
        el("span", { class: "text-[11px] text-ink-faint shrink-0", text: `${c.author} · ${timeAgo(c.date)}` })))));
  } else if (s.is_repo) {
    out.push(el("p", { class: "text-ink-faint text-[13px]", text: "No commits yet." }));
  }
  statusBox.replaceChildren(...out);
}

async function loadStatus() {
  try {
    renderStatus(await api.get(`/api/code/projects/${projectId}/git`));
  } catch (e) {
    statusBox.replaceChildren(el("div", { class: "alert alert-error", text: `Could not read the git status: ${errorText(e)}` }));
  }
}

function showResult(node, tone = "info") {
  resultBox.className = `alert alert-${tone} animate-fade space-y-2`;
  resultBox.replaceChildren(node);
  resultBox.classList.remove("hidden");
}

function secretsTable(secrets) {
  return el("div", { class: "overflow-x-auto" }, el("table", { class: "w-full text-[12.5px]" },
    el("thead", {}, el("tr", { class: "text-left text-ink-faint" }, el("th", { class: "py-1 pr-3", text: "File" }), el("th", { class: "py-1 pr-3", text: "Line" }),
      el("th", { class: "py-1 pr-3", text: "What" }), el("th", { class: "py-1", text: "Severity" }))),
    el("tbody", {}, ...secrets.map((f) => el("tr", { class: "border-t border-line" },
      el("td", { class: "py-1 pr-3 font-mono break-all", text: f.file }), el("td", { class: "py-1 pr-3", text: f.line || "" }),
      el("td", { class: "py-1 pr-3", text: `${f.title} (${f.excerpt})` }), el("td", { class: "py-1" }, sevBadge(f.severity)))))));
}

$("#push-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const btn = $("#push-btn");
  const data = new FormData(form);
  const body = { repo: String(data.get("repo") || "").trim(), branch: String(data.get("branch") || "main").trim() || "main",
    message: String(data.get("message") || "").trim(), create: !!data.get("create"), private: !!data.get("private") };
  if (!body.repo) return;
  busy(btn, true, "Checking…");
  try {
    const res = await api.post(`/api/code/projects/${projectId}/github/push`, body);
    showResult(el("div", {},
      el("div", { class: "font-medium", text: "Waiting for your approval" }),
      el("p", { class: "text-[13px] text-ink-muted", text: res.message || "The permission dialog shows the exact plan. Nothing is pushed until you approve." })), "info");
    toast("Check the permission dialog to approve the push.", { level: "info" });
  } catch (e) {
    const secrets = e.body?.secrets || [];
    showResult(el("div", { class: "space-y-2" }, el("div", { class: "font-medium", text: "Push not prepared" }),
      el("p", { class: "text-[13px]", text: errorText(e) }), secrets.length ? secretsTable(secrets) : null), "error");
  } finally {
    busy(btn, false);
  }
});

$("#create-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const btn = $("#create-btn");
  const data = new FormData(form);
  busy(btn, true, "Checking…");
  try {
    const res = await api.post("/api/code/github/repos", { name: String(data.get("name") || "").trim(),
      description: String(data.get("description") || "").trim(), private: !!data.get("private"), project_id: projectId });
    toast(res.message || "Waiting for your approval.", { level: "info", title: "Create repository" });
    form.reset();
  } catch (e) {
    toast(errorText(e), { level: "error", title: "Repository not created" });
  } finally {
    busy(btn, false);
  }
});

function historyRow(r) {
  return el("div", { class: "rounded-xl border border-line px-3 py-2 space-y-0.5" },
    el("div", { class: "flex items-center gap-2" }, link(r.html_url, r.full_name),
      el("span", { class: `badge ml-auto ${r.private ? "" : "badge-warn"}`, text: r.private ? "private" : "public" })),
    el("div", { class: "text-[11.5px] text-ink-faint" },
      r.last_push_at ? `pushed ${timeAgo(r.last_push_at)} · ${r.default_branch}${r.last_commit ? ` · ${r.last_commit.slice(0, 7)}` : ""}` : `created ${timeAgo(r.created_at)}`));
}

liveList({ container: $("#push-history"), url: "/api/code/github/pushes", params: { project_id: projectId },
  render: historyRow, entity: "code_github", limit: 10, empty: "Nothing pushed from this project yet." });

$("#git-refresh")?.addEventListener("click", loadStatus);
onSync("code_github", () => loadStatus());
loadStatus();
