"use strict";
// Lethe dashboard. Plain JS, no dependencies. All server data is rendered as text
// (never as HTML), and the page runs under a strict Content-Security-Policy.

const KEY = "lethe.apiKey";
const BASE = location.pathname.replace(/\/dashboard(\/.*)?$/, "");
const view = document.getElementById("view");
let pollTimer = null;

// --- helpers -------------------------------------------------------------------------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

// Replace the page content. Skips null/false so optional sections can be written inline
// (replaceChildren itself would print them as the text "null").
function show(...nodes) {
  view.replaceChildren(...nodes.flat().filter((n) => n !== null && n !== undefined && n !== false));
}

async function api(method, path, body) {
  const headers = { "x-lethe-key": sessionStorage.getItem(KEY) || "" };
  if (body !== undefined) headers["content-type"] = "application/json";
  const res = await fetch(BASE + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  let data = null;
  try { data = await res.json(); } catch (_) { /* empty body */ }
  if (res.status === 401) { signOut("Your session ended: the API key is no longer valid."); throw new Error("Signed out"); }
  if (!res.ok) {
    const detail = data && data.detail !== undefined ? data.detail : data;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail || res.statusText));
  }
  return data;
}

const STATUS = {
  completed: ["ok", "Completed"], completed_with_exceptions: ["warn", "Completed with exceptions"],
  queued: ["info", "Queued"], running: ["info", "Running"], verifying: ["info", "Verifying"], retrying: ["info", "Retrying"],
  partial: ["bad", "Incomplete"], failed: ["bad", "Failed"], dry_run: ["", "Dry run"],
  ok: ["ok", "Deleted"], no_data: ["", "No data"], exception: ["warn", "Exception"], unverified: ["warn", "Unverified"],
  expired: ["", "Expired"],
};
const PROOF = { proven: ["ok", "Proven"], verified: ["info", "Verified"], unverified: ["warn", "Unverified"],
  manual: ["", "Manual"] };
const PENDING = new Set(["queued", "running", "verifying", "retrying"]);
const ATTENTION = new Set(["partial", "failed"]);

function badge(map, key) {
  const [cls, label] = map[key] || ["bad", key === null || key === undefined ? "Misconfigured" : String(key)];
  return h("span", { class: `badge ${cls}` }, label);
}
const when = (t) => (t ? new Date(t * 1000).toLocaleString() : "—");
const shortRef = (ref) => (ref ? ref.replace(/^sha256:/, "").slice(0, 12) + "…" : "—");
const num = (v) => h("td", { class: "num" }, v === undefined || v === null ? "—" : v);

function table(headers, rows) {
  return h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, headers.map((x) => h("th", { class: x.endsWith(" ") ? "num" : "" }, x.trim())))),
    h("tbody", {}, rows.length ? rows : h("tr", {}, h("td", { colspan: headers.length, class: "muted" }, "Nothing yet.")))));
}

function download(name, obj) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" }));
  const a = h("a", { href: url, download: name });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function openDialog(title, body, actions) {
  const dlg = h("dialog", {}, h("h2", {}, title), body, h("div", { class: "toolbar" }, actions));
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
  return dlg;
}

// --- views -----------------------------------------------------------------------------

async function overview() {
  const [cov, jobs, rc] = await Promise.all([
    api("GET", "/v1/coverage"), api("GET", "/v1/deletions?limit=500"), api("GET", "/v1/receipts"),
  ]);
  const list = jobs.jobs;
  const monthAgo = Date.now() / 1000 - 30 * 86400;
  const pending = list.filter((j) => PENDING.has(j.status)).length;
  const attention = list.filter((j) => ATTENTION.has(j.status)).length;
  const proven = cov.stores.filter((s) => s.proof_level === "proven").length;
  const tiles = [
    ["Stores connected", cov.stores.length],
    ["Fully provable stores", `${proven} of ${cov.stores.length}`],
    ["Deletions, last 30 days", list.filter((j) => j.created_at >= monthAgo).length],
    ["In progress", pending],
    ["Need attention", attention],
    ["Receipt chain", rc.chain_valid ? "Intact" : "BROKEN"],
  ];
  const coverageRows = cov.stores.map((s) => h("tr", {},
    h("td", {}, h("strong", {}, s.store), s.description ? h("div", { class: "hint" }, s.description) : null),
    h("td", {}, s.type), h("td", {}, badge(PROOF, s.proof_level)),
    num(s.active_records),
    h("td", {}, s.warnings.length ? h("ul", { class: "warnings" }, s.warnings.map((w) => h("li", {}, w))) : h("span", { class: "muted" }, "None"))));
  show(
    h("h1", {}, "Overview"),
    attention ? h("div", { class: "notice bad" }, `${attention} deletion(s) could not be completed after every retry. `,
      h("a", { href: "#/deletions" }, "Review them")) : null,
    !rc.chain_valid ? h("div", { class: "notice bad" }, `Receipt chain check failed: ${rc.chain_detail}`) : null,
    cov.unconfigured_stores_with_data.length ? h("div", { class: "notice warn" },
      `Data is tracked in stores that are no longer configured: ${cov.unconfigured_stores_with_data.join(", ")}`) : null,
    h("div", { class: "tiles" }, tiles.map(([label, value]) =>
      h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value)))),
    h("section", { class: "card" }, h("h2", {}, "Where user data lives"),
      h("p", { class: "hint" }, "Proven: re-checked after deletion and searched for copies nobody tracked. " +
        "Verified: re-checked only. Manual: can't be deleted on request, listed honestly on receipts."),
      table(["Store", "Type", "Proof", "Tracked records ", "Warnings"], coverageRows)));
}

async function users() {
  const input = h("input", { id: "subject", required: true, autocomplete: "off", placeholder: "e.g. user-42 or priya@example.com" });
  const discover = h("input", { type: "checkbox", id: "discover", checked: true });
  const out = h("div");
  const form = h("form", { class: "card" },
    h("h1", {}, "Find a user's data"),
    h("p", { class: "hint" }, "The user id is sent in the request body only; it never appears in a URL or in Lethe's database."),
    h("div", { class: "row" },
      h("div", { class: "grow" }, h("label", { for: "subject" }, "User id"), input),
      h("label", { class: "muted", for: "discover" }, discover, " also search each store live for untracked copies"),
      h("button", { class: "primary", type: "submit" }, "Find")));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    out.replaceChildren(h("p", { class: "muted" }, "Searching…"));
    try {
      const m = await api("POST", "/v1/subjects/map", { subject_id: input.value, discover: discover.checked });
      const rows = m.stores.map((s) => h("tr", {}, h("td", {}, h("strong", {}, s.store)), h("td", {}, s.type || "—"),
        num(s.tracked_records), num(s.found_in_store), num(s.untracked_copies),
        h("td", {}, s.kinds && s.kinds.length ? s.kinds.join(", ") : "—"),
        h("td", { class: s.error ? "error" : "muted" }, s.error || when(s.oldest ? Date.parse(s.oldest) / 1000 : null))));
      out.replaceChildren(h("section", { class: "card" },
        h("h2", {}, `${m.total_tracked_records} tracked record(s)`),
        h("p", { class: "hint mono" }, m.subject_ref),
        table(["Store", "Type", "Tracked ", "Found in store ", "Untracked copies ", "Kinds", "Oldest / error"], rows),
        h("div", { class: "toolbar" }, h("button", { class: "danger", onclick: () => confirmDeletion(input.value) },
          "Delete this user's data everywhere…"))));
    } catch (err) { out.replaceChildren(h("div", { class: "notice bad" }, err.message)); }
  });
  show(form, out);
  input.focus();
}

async function confirmDeletion(subjectId) {
  const preview = await api("POST", "/v1/deletions", { subject_id: subjectId, dry_run: true });
  const rows = preview.job.stores.map((s) => h("tr", {}, h("td", {}, s.store),
    s.status === "exception" ? h("td", { class: "num" }, badge(STATUS, "exception")) : num(s.would_delete)));
  const reason = h("input", { id: "reason", placeholder: "e.g. user request via support ticket #123" });
  const go = h("button", { class: "danger" }, "Delete everywhere");
  const dlg = openDialog("Delete this user's data?", h("div", { class: "stack" },
    h("p", {}, "Preview of what will be deleted:"), table(["Store", "Records "], rows),
    h("label", { for: "reason" }, "Reason (kept with the job)"), reason,
    h("p", { class: "hint" }, "This can't be undone. You'll get a signed receipt when it's done.")),
  [go, h("button", { onclick: () => dlg.close() }, "Cancel")]);
  go.addEventListener("click", async () => {
    go.disabled = true;
    try {
      const res = await api("POST", "/v1/deletions", { subject_id: subjectId, reason: reason.value || null,
        requested_by: "dashboard" });
      dlg.close();
      location.hash = `#/deletions/${encodeURIComponent(res.job.id)}`;
    } catch (err) { go.disabled = false; dlg.append(h("p", { class: "error" }, err.message)); }
  });
}

async function deletions() {
  const data = await api("GET", "/v1/deletions?limit=500");
  const filter = h("select", { id: "filter" },
    h("option", { value: "all" }, "All"), h("option", { value: "pending" }, "In progress"),
    h("option", { value: "attention" }, "Need attention"), h("option", { value: "done" }, "Completed"));
  const body = h("div");
  const render = () => {
    const f = filter.value;
    const rows = data.jobs.filter((j) => f === "all" || (f === "pending" && PENDING.has(j.status)) ||
      (f === "attention" && ATTENTION.has(j.status)) || (f === "done" && j.status.startsWith("completed")))
      .map((j) => h("tr", { class: "clickable", tabindex: 0,
        onclick: () => { location.hash = `#/deletions/${encodeURIComponent(j.id)}`; },
        onkeydown: (e) => { if (e.key === "Enter") location.hash = `#/deletions/${encodeURIComponent(j.id)}`; } },
      h("td", {}, when(j.created_at)), h("td", {}, badge(STATUS, j.status)),
      h("td", { class: "mono" }, shortRef(j.subject_ref)), num((j.summary || {}).records_deleted),
      num((j.summary || {}).untracked_copies_found), num((j.summary || {}).records_still_present),
      num(j.attempts), h("td", { class: "muted" }, j.reason || "")));
    body.replaceChildren(table(["Requested", "Status", "User (hashed)", "Deleted ", "Untracked found ",
      "Still present ", "Attempts ", "Reason"], rows));
  };
  filter.addEventListener("change", render);
  render();
  show(h("h1", {}, "Deletions"), h("section", { class: "card" },
    h("div", { class: "row" }, h("div", {}, h("label", { for: "filter" }, "Show"), filter)), body));
}

async function deletionDetail(id) {
  const job = await api("GET", `/v1/deletions/${encodeURIComponent(id)}`);
  const final = !PENDING.has(job.status);
  const receipt = final && job.receipt_id ? await api("GET", `/v1/deletions/${encodeURIComponent(id)}/receipt`) : null;
  const s = job.summary || {};
  const storeRows = (job.stores || []).map((r) => h("tr", {},
    h("td", {}, h("strong", {}, r.store), r.type ? h("div", { class: "hint" }, r.type) : null),
    h("td", {}, badge(PROOF, r.proof_level)), h("td", {}, badge(STATUS, r.status)),
    num(r.tracked), num(r.untracked_found), num(r.deleted), num(r.already_gone), num(r.verified_gone),
    num(r.still_present),
    h("td", {}, (r.errors || []).length ? h("span", { class: "error" }, r.errors.join("; ")) : null,
      r.note ? h("span", { class: "muted" }, r.note) : null)));
  const verifyOut = h("div");
  const parts = [
    h("p", {}, h("a", { href: "#/deletions" }, "← All deletions")),
    h("h1", {}, "Deletion ", badge(STATUS, job.status)),
    !final ? h("div", { class: "notice" }, `Still working (${job.status}). This page updates by itself; ` +
      "slow stores are re-checked in the background and failed ones retried.") : null,
    ATTENTION.has(job.status) ? h("div", { class: "notice bad" },
      "Some data could not be deleted after every retry. Fix the failing store, then start a new deletion for this user.") : null,
    h("section", { class: "card" }, h("dl", { class: "kv" },
      h("dt", {}, "Job"), h("dd", { class: "mono" }, job.id),
      h("dt", {}, "User (hashed)"), h("dd", { class: "mono" }, job.subject_ref),
      h("dt", {}, "Requested"), h("dd", {}, `${when(job.created_at)}${job.requested_by ? " by " + job.requested_by : ""}`),
      h("dt", {}, "Finished"), h("dd", {}, when(job.completed_at)),
      h("dt", {}, "Reason"), h("dd", {}, job.reason || "—"),
      h("dt", {}, "Attempts"), h("dd", {}, job.attempts || 1),
      h("dt", {}, "Records"), h("dd", {}, `${s.records_deleted || 0} deleted · ${s.records_verified_gone || 0} verified gone · ` +
        `${s.untracked_copies_found || 0} untracked found · ${s.records_still_present || 0} still present`))),
    h("section", { class: "card" }, h("h2", {}, "Per store"),
      table(["Store", "Proof", "Status", "Tracked ", "Untracked found ", "Deleted ", "Already gone ", "Verified gone ",
        "Still present ", "Errors / notes"], storeRows)),
    (job.exceptions || []).length ? h("section", { class: "card" }, h("h2", {}, "Exceptions (on the receipt)"),
      h("ul", {}, job.exceptions.map((e) => h("li", {}, h("strong", {}, e.store), `: ${e.reason}`,
        e.expires_by ? ` (gone by ${new Date(e.expires_by).toLocaleDateString()})` : "")))) : null,
    (job.notifications || []).length ? h("section", { class: "card" }, h("h2", {}, "Alerts sent"),
      h("ul", {}, job.notifications.map((n) => h("li", {}, `${n.channel}: ${n.ok ? "sent" : "failed"}`,
        n.error ? ` (${n.error})` : "")))) : null,
  ];
  if (receipt) {
    parts.push(h("section", { class: "card" }, h("h2", {}, "Signed receipt"),
      h("p", { class: "hint" }, "Anyone can check this receipt with the public key at /v1/public-key, without trusting this dashboard."),
      h("div", { class: "toolbar" },
        h("button", { class: "primary", onclick: async () => {
          const r = await api("POST", "/v1/receipts/verify", { receipt });
          verifyOut.replaceChildren(h("div", { class: `notice ${r.valid ? "ok" : "bad"}` },
            r.valid ? "Signature valid: this receipt was issued by this Lethe server and hasn't been changed." : `Invalid: ${r.reason}`));
        } }, "Verify signature"),
        h("button", { onclick: () => download(`${receipt.receipt_id}.json`, receipt) }, "Download JSON")),
      verifyOut, h("pre", { class: "json" }, JSON.stringify(receipt, null, 2))));
  }
  show(...parts.filter(Boolean));
  if (!final) pollTimer = setTimeout(route, 3000);
}

async function retention() {
  const data = await api("GET", "/v1/retention/runs");
  const rows = data.jobs.map((j) => h("tr", {}, h("td", {}, when(j.created_at)), h("td", {}, badge(STATUS, j.status)),
    num((j.summary || {}).records_deleted), num((j.stores || []).length)));
  const run = h("button", { class: "primary" }, "Run retention now");
  run.addEventListener("click", async () => { run.disabled = true; await api("POST", "/v1/retention/run"); route(); });
  show(h("h1", {}, "Retention"), h("section", { class: "card" },
    h("p", { class: "hint" }, "Records older than their store's retention period are deleted automatically once a day."),
    h("div", { class: "toolbar" }, run), table(["Ran", "Status", "Records deleted ", "Stores "], rows)));
}

const TEMPLATES = {
  qdrant: { url: "https://your-cluster.qdrant.io:6333", collection: "documents", api_key_secret: "qdrant-key", subject_field: "user_id" },
  pinecone: { url: "https://your-index.svc.pinecone.io", namespace: "", api_key_secret: "pinecone-key", id_prefix: "{subject_id}#", verify_window_seconds: 300 },
  postgres: { dsn_secret: "database-url", table: "public.document_chunks", id_column: "id", subject_column: "user_id" },
  mem0: { api_key_secret: "mem0-key" },
  langfuse: { url: "https://cloud.langfuse.com", public_key_secret: "langfuse-public", secret_key_secret: "langfuse-secret", verify_window_seconds: 600, retention_days: 30 },
  openai_files: { api_key_secret: "openai-key" },
  webhook: { url: "https://api.your-app.com/internal/lethe", signing_key_secret: "webhook-signing-key", capabilities: ["delete", "verify", "discover"] },
  manual: { note: "database backups rotate out after 35 days", expires_after_days: 35 },
};

function storeDialog(existing) {
  const name = h("input", { id: "store-name", value: existing ? existing.name : "", required: true, disabled: !!existing });
  const type = h("select", { id: "store-type", disabled: !!existing }, Object.keys(TEMPLATES).map((t) =>
    h("option", { value: t, selected: existing && existing.type === t }, t)));
  const opts = h("textarea", { id: "store-options", spellcheck: "false" });
  const fill = () => {
    const base = existing ? Object.fromEntries(Object.entries(existing).filter(([k]) => k !== "name" && k !== "type"))
      : TEMPLATES[type.value];
    opts.value = JSON.stringify(base, null, 2);
  };
  type.addEventListener("change", fill);
  fill();
  const err = h("p", { class: "error" });
  const save = h("button", { class: "primary" }, "Save store");
  const dlg = openDialog(existing ? `Edit ${existing.name}` : "Add a store", h("div", {},
    h("label", { for: "store-name" }, "Name"), name, h("label", { for: "store-type" }, "Type"), type,
    h("label", { for: "store-options" }, "Options (JSON)"), opts,
    h("p", { class: "hint" }, "Credentials are never written here: store them under Secrets and refer to them by name (…_secret)."), err),
  [save, h("button", { onclick: () => dlg.close() }, "Cancel")]);
  save.addEventListener("click", async () => {
    try {
      const body = { ...JSON.parse(opts.value), type: type.value };
      await api("PUT", `/v1/config/stores/${encodeURIComponent(name.value)}`, body);
      dlg.close(); route();
    } catch (e) { err.textContent = e.message; }
  });
}

function secretDialog() {
  const name = h("input", { id: "secret-name", required: true, placeholder: "e.g. qdrant-key" });
  const value = h("input", { id: "secret-value", type: "password", required: true, autocomplete: "off" });
  const err = h("p", { class: "error" });
  const save = h("button", { class: "primary" }, "Save secret");
  const dlg = openDialog("Set a secret", h("div", {}, h("label", { for: "secret-name" }, "Name"), name,
    h("label", { for: "secret-value" }, "Value"), value,
    h("p", { class: "hint" }, "Encrypted at rest and never shown again. Setting an existing name replaces it."), err),
  [save, h("button", { onclick: () => dlg.close() }, "Cancel")]);
  save.addEventListener("click", async () => {
    try { await api("PUT", `/v1/config/secrets/${encodeURIComponent(name.value)}`, { value: value.value }); dlg.close(); route(); }
    catch (e) { err.textContent = e.message; }
  });
}

async function settings() {
  const cfg = await api("GET", "/v1/config");
  const ed = cfg.editable;
  const storeRows = cfg.stores.map((s) => h("tr", {}, h("td", {}, h("strong", {}, s.name)), h("td", {}, s.type),
    h("td", { class: "mono" }, Object.entries(s).filter(([k]) => !["name", "type"].includes(k))
      .map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join("  ·  ")),
    h("td", {}, ed ? [h("button", { onclick: () => storeDialog(s) }, "Edit"), " ",
      h("button", { onclick: async () => { if (confirm(`Remove store ${s.name}? Tracked records stay in the ledger.`)) {
        await api("DELETE", `/v1/config/stores/${encodeURIComponent(s.name)}`); route(); } } }, "Remove")] : "")));
  const secretRows = cfg.secrets.map((s) => h("tr", {}, h("td", { class: "mono" }, s.name), h("td", {}, when(s.updated_at)),
    h("td", {}, ed ? h("button", { onclick: async () => { if (confirm(`Delete secret ${s.name}?`)) {
      await api("DELETE", `/v1/config/secrets/${encodeURIComponent(s.name)}`); route(); } } }, "Delete") : "")));
  const notify = h("textarea", { id: "notify", spellcheck: "false" },
    JSON.stringify(cfg.notify || { webhook_url: null, webhook_signing_key_secret: null, email_to: [],
      events: ["completed", "completed_with_exceptions", "partial", "failed"] }, null, 2));
  const notifyMsg = h("p");
  show(
    h("h1", {}, "Settings"),
    !ed ? h("div", { class: "notice" }, "This account is configured by the server's config file, so settings are read-only here.") : null,
    h("section", { class: "card" }, h("h2", {}, "Stores"),
      ed ? h("div", { class: "toolbar" }, h("button", { class: "primary", onclick: () => storeDialog(null) }, "Add store")) : null,
      table(["Name", "Type", "Options", ""], storeRows)),
    h("section", { class: "card" }, h("h2", {}, "Secrets"),
      ed ? h("div", { class: "toolbar" }, h("button", { onclick: secretDialog }, "Set secret")) : null,
      table(["Name", "Updated", ""], secretRows)),
    h("section", { class: "card" }, h("h2", {}, "Alerts"),
      h("p", { class: "hint" }, "Where to send an alert when a deletion finishes. Webhooks are signed with the named secret."),
      notify, ed ? h("div", { class: "toolbar" }, h("button", { class: "primary", onclick: async () => {
        try { await api("PUT", "/v1/config/notify", JSON.parse(notify.value)); notifyMsg.className = "hint"; notifyMsg.textContent = "Saved."; }
        catch (e) { notifyMsg.className = "error"; notifyMsg.textContent = e.message; }
      } }, "Save alerts")) : null, notifyMsg));
  notify.disabled = !ed;
}

// --- routing & session -----------------------------------------------------------------

const ROUTES = { overview, users, deletions, retention, settings };

async function route() {
  clearTimeout(pollTimer);
  const m = location.hash.match(/^#\/([^/]*)\/?(.*)$/) || [];
  const name = ROUTES[m[1]] ? m[1] : "overview";
  for (const a of document.querySelectorAll("#nav a")) {
    if (a.dataset.route === name) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  if (!view.childElementCount) show(h("p", { class: "muted" }, "Loading…"));
  try {
    if (name === "deletions" && m[2]) await deletionDetail(decodeURIComponent(m[2]));
    else await ROUTES[name]();
  } catch (err) {
    if (err.message !== "Signed out") show(h("div", { class: "notice bad" }, err.message));
  }
}

function signOut(message) {
  sessionStorage.removeItem(KEY);
  document.getElementById("shell").hidden = true;
  document.getElementById("login").hidden = false;
  const e = document.getElementById("login-error");
  e.hidden = !message; e.textContent = message || "";
}

async function start() {
  try {
    const me = await api("GET", "/v1/me");
    document.getElementById("tenant-name").textContent = me.name || me.tenant_id;
    document.getElementById("login").hidden = true;
    document.getElementById("shell").hidden = false;
    show();
    await route();
  } catch (_) { /* signOut already shown */ }
}

document.getElementById("login-form").addEventListener("submit", (e) => {
  e.preventDefault();
  sessionStorage.setItem(KEY, document.getElementById("api-key").value.trim());
  document.getElementById("api-key").value = "";
  start();
});
document.getElementById("logout").addEventListener("click", () => signOut(""));
window.addEventListener("hashchange", () => { show(); route(); });

if (sessionStorage.getItem(KEY)) start(); else signOut("");
