"""The admin panel, as one string.

Same construction as the ops page and for the same reasons: no template engine,
no static directory, no build step, nothing fetched from a CDN. It shares that
page's stylesheet by substitution rather than by owning a second copy.

What it adds over a text editor is the middle pane. Every keystroke posts both
documents to ``/admin/api/validate`` and renders what would change -- the pairs
whose verdict moves, the entitlement fields that move, and the diff. Apply is not
reachable until that pane has been populated by a valid proposal, so the sequence
is enforced by the page rather than recommended by it.

Three things the page has to say out loud, because none of them are visible in a
diff and all of them surprise somebody:

* **an apply writes the file**, so ``config/policy.yaml`` is now dirty in the
  working tree and wants committing -- the whole argument for keeping rules in
  git is that somebody reviews the change afterwards;
* **a reload governs requests that start after it**, not one already in flight;
* **``config/principals.json`` is gitignored and ``config/policy.yaml`` is not**,
  which is deliberate -- one is an entitlement store, the other is the reviewable
  artefact -- and an operator editing both in one page would otherwise assume
  they are treated alike.

The token is held in a field and sent as a bearer header. It is never stored, in
the page or anywhere else: a panel that remembered an operator credential in
local storage would be a credential store nobody audited.
"""

from __future__ import annotations

from .ops_page import STYLE

_ADMIN_STYLE = """
  .editors { display: grid; gap: 1rem; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr));
             margin-bottom: 1rem; }
  textarea { width: 100%; min-height: 22rem; resize: vertical; background: var(--bg);
             color: var(--fg); border: 1px solid var(--line); border-radius: 6px;
             padding: .6rem; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
             font-size: .82rem; line-height: 1.45; tab-size: 2; }
  textarea:focus { outline: 2px solid var(--muted); outline-offset: -1px; }
  textarea[readonly] { opacity: .7; }
  pre.diff { margin: 0; overflow-x: auto; font-size: .8rem; line-height: 1.45;
             font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  pre.diff .add { color: var(--ok); }
  pre.diff .del { color: var(--bad); }
  pre.diff .hunk { color: var(--muted); }
  .error { border-left: 3px solid var(--bad); padding: .6rem .8rem; margin-bottom: .6rem;
           background: var(--card); border-radius: 0 6px 6px 0;
           font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .8rem;
           white-space: pre-wrap; }
  .allow { color: var(--ok); } .deny { color: var(--bad); }
  .row { display: flex; gap: .6rem; align-items: center; flex-wrap: wrap; }
  input[type=password] { flex: 1 1 16rem; background: var(--bg); color: var(--fg);
                         border: 1px solid var(--line); border-radius: 6px; padding: .45rem .6rem;
                         font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  button { background: var(--fg); color: var(--bg); border: 0; border-radius: 6px;
           padding: .5rem 1.1rem; font: inherit; font-weight: 600; cursor: pointer; }
  button:disabled { background: var(--bar); color: var(--muted); cursor: not-allowed; }
  details > summary { cursor: pointer; color: var(--muted); font-size: .8rem;
                      margin-bottom: .6rem; }
  .stale { opacity: .45; }
"""

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>llm-control-plane — rules</title>
<style>__STYLE__</style>
</head>
<body>
<p class="back"><a href="/ops">← ops</a></p>
<h1>Rules</h1>
<p class="sub" id="meta">loading…</p>
<div id="notices"></div>

<div class="editors">
  <div class="card">
    <h2>Policy</h2>
    <textarea id="policy" spellcheck="false"
              placeholder="empty: the per-principal allowed_models decides"></textarea>
    <p class="muted note" id="policy-path"></p>
  </div>
  <div class="card">
    <h2>Principals</h2>
    <textarea id="principals" spellcheck="false"></textarea>
    <p class="muted note" id="principals-path"></p>
  </div>
</div>

<div class="card" id="impact-card">
  <h2>What changes</h2>
  <div id="errors"></div>
  <div id="impact"></div>
  <details id="diff-box">
    <summary>the diff that would be written</summary>
    <pre class="diff" id="diff"></pre>
  </details>
</div>

<div class="card">
  <h2>Apply</h2>
  <div class="row">
    <input type="password" id="token" placeholder="operator token" autocomplete="off">
    <button id="apply" disabled>Apply</button>
  </div>
  <p class="note" id="apply-status"></p>
  <p class="muted note"><strong>This writes the file.</strong> The documents above are
  the ones on disk, and applying replaces them — so <code>config/policy.yaml</code>
  will be dirty in the working tree afterwards and wants committing. That is the
  point of keeping rules in git rather than in a database: the change stays a
  reviewable diff. The previous version is kept alongside it as a
  <code>.bak</code>.</p>
  <p class="muted note">A reload governs requests that <strong>start</strong> after it.
  One already past the policy stage keeps the decision it was given.</p>
</div>

<footer>
  <p><code>config/principals.json</code> is gitignored and <code>config/policy.yaml</code>
  is not. That asymmetry is deliberate — one is an entitlement store that happens to
  live in a file, the other is the artefact the review process is built around — and
  the backups of both are ignored.</p>
  <p>The token is sent as a bearer header and is not stored anywhere, here or in the
  browser. Reads on this page need no credential; every write needs that one.</p>
</footer>

<script>
const esc = s => String(s).replace(/[&<>"']/g, c => (
  {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = n => n === null || n === undefined ? "—" : Number(n).toLocaleString();

const el = id => document.getElementById(id);
let CONFIG = null;      // what /admin/api/config last reported
let PROPOSAL = null;    // what /admin/api/validate last reported
let PENDING = null;     // debounce handle

function ceilings(v) {
  if (!v) return '<span class="muted">no such credential</span>';
  const bits = [];
  if (v.max_output_tokens !== null) bits.push(`${v.max_output_tokens} out`);
  if (v.max_in_flight !== null) bits.push(`${v.max_in_flight} in flight`);
  if (v.routing_policy) bits.push(esc(v.routing_policy));
  const head = v.allowed
    ? '<span class="allow">allow</span>' : '<span class="deny">deny</span>';
  return `${head} <span class="muted">${esc(v.rule_id)}</span>` +
         (bits.length ? `<br><span class="muted">${bits.join(", ")}</span>` : "");
}

function renderDiff(diffs) {
  const text = Object.values(diffs).filter(Boolean).join("\\n");
  el("diff-box").style.display = text ? "" : "none";
  el("diff").innerHTML = text.split("\\n").map(line => {
    const cls = line.startsWith("+++") || line.startsWith("---") ? "hunk"
              : line.startsWith("@@") ? "hunk"
              : line.startsWith("+") ? "add"
              : line.startsWith("-") ? "del" : "";
    return cls ? `<span class="${cls}">${esc(line)}</span>` : esc(line);
  }).join("\\n");
}

function renderImpact(p) {
  el("errors").innerHTML = (p.errors || [])
    .map(e => `<div class="error">${esc(e)}</div>`).join("");

  if (!p.valid) { el("impact").innerHTML = ""; renderDiff(p.diffs); return; }

  const notes = [];
  if (p.mode_change) {
    notes.push(`<div class="warning"><strong>This changes which source decides
      access.</strong> ${esc(p.mode_change)}.</div>`);
  }
  if (!p.changed.length) {
    notes.push('<p class="muted">Identical to what is on disk.</p>');
  }

  let tables = "";
  if (p.entitlements.length) {
    tables += `<h2>Entitlements</h2><table><thead><tr>
      <th>subject</th><th>field</th><th>from</th><th>to</th></tr></thead><tbody>` +
      p.entitlements.map(c => `<tr>
        <td>${esc(c.subject)}</td><td>${esc(c.field)}</td>
        <td class="muted">${esc(JSON.stringify(c.before))}</td>
        <td>${esc(JSON.stringify(c.after))}</td></tr>`).join("") +
      "</tbody></table>";
  }
  if (p.decisions.length) {
    tables += `<h2>Decisions</h2><table><thead><tr>
      <th>subject</th><th>model</th><th>now</th><th>after</th></tr></thead><tbody>` +
      p.decisions.map(c => `<tr>
        <td>${esc(c.subject)}<br><span class="muted">${esc(c.tenant_id)}</span></td>
        <td>${esc(c.model)}</td>
        <td>${ceilings(c.before)}</td>
        <td>${ceilings(c.after)}</td></tr>`).join("") +
      "</tbody></table>";
  }
  if (!tables && p.changed.length) {
    tables = `<p class="muted">The documents changed, but no decision and no
      entitlement moves. Comments, ordering or a rule nothing matches.</p>`;
  }

  // Say what was covered, not just what moved. "Nothing changes" means little
  // without the size of the set it was checked against.
  const scope = `<p class="muted note">Checked ${p.subjects} credential(s) against
    ${p.models.length} served model(s): ${p.models.map(esc).join(", ")}. Models this
    process does not serve cannot change a decision and are not evaluated.</p>`;

  el("impact").innerHTML = notes.join("") + tables + scope;
  renderDiff(p.diffs);
}

function renderNotices() {
  const notes = [];
  if (CONFIG && !CONFIG.writable) {
    notes.push(`<div class="unknown"><strong>This gateway accepts no configuration
      writes.</strong> No operator token is configured, so <code>LCP_ADMIN_TOKEN</code>
      is unset and every apply would be refused. The documents below are read-only.</div>`);
  }
  for (const kind of (PROPOSAL ? PROPOSAL.drift : [])) {
    notes.push(`<div class="warning"><strong>The ${esc(kind)} file on disk is not what
      this process is running.</strong> Somebody edited it without applying it, or an
      apply wrote it and could not load it back. The diff below is against the file;
      the impact is against what is deciding traffic. They are not the same
      baseline.</div>`);
  }
  el("notices").innerHTML = notes.join("");
}

function refreshApplyButton() {
  const ready = CONFIG && CONFIG.writable && PROPOSAL && PROPOSAL.valid
                && PROPOSAL.changed.length > 0 && el("token").value.length > 0;
  el("apply").disabled = !ready;
}

function documents() {
  return {policy: el("policy").value, principals: el("principals").value};
}

async function validate() {
  el("impact-card").classList.add("stale");
  try {
    const r = await fetch("/admin/api/validate", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(documents()),
    });
    PROPOSAL = await r.json();
  } catch (e) {
    el("errors").innerHTML = '<div class="error">cannot reach the gateway</div>';
    return;
  } finally {
    el("impact-card").classList.remove("stale");
  }
  renderImpact(PROPOSAL);
  renderNotices();
  refreshApplyButton();
}

function scheduleValidate() {
  clearTimeout(PENDING);
  // Long enough not to fire mid-word, short enough that the pane is never
  // describing a document that has scrolled off the screen.
  PENDING = setTimeout(validate, 350);
}

async function load() {
  let d;
  try {
    d = await (await fetch("/admin/api/config")).json();
  } catch (e) {
    el("meta").textContent = "cannot reach the gateway";
    return;
  }
  CONFIG = d;
  el("policy").value = d.files.policy.text;
  el("principals").value = d.files.principals.text;
  for (const kind of ["policy", "principals"]) {
    const f = d.files[kind];
    el(kind).readOnly = !d.writable;
    el(kind + "-path").textContent = f.path
      ? (f.exists ? f.path : f.path + " (does not exist yet)")
      : "no path configured; this document cannot be written";
  }
  el("meta").textContent =
    `${d.principals} credential(s), ` +
    (d.policy_active ? `${d.rules} rule(s) in force` : "no policy file: the allow-list decides") +
    ` · serving ${d.models.join(", ")}`;
  renderNotices();
  await validate();
}

async function apply() {
  const button = el("apply");
  button.disabled = true;
  el("apply-status").textContent = "applying…";
  let r, body;
  try {
    r = await fetch("/admin/api/apply", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + el("token").value,
      },
      body: JSON.stringify(documents()),
    });
    body = await r.json();
  } catch (e) {
    el("apply-status").innerHTML = '<span class="deny">cannot reach the gateway</span>';
    refreshApplyButton();
    return;
  }
  if (!r.ok) {
    el("apply-status").innerHTML =
      `<span class="deny">${esc(body.error || r.statusText)}</span>`;
    refreshApplyButton();
    return;
  }
  const written = body.applied.map(a => a.path).join(", ") || "nothing";
  el("apply-status").innerHTML =
    `<span class="allow">applied.</span> wrote ${esc(written)}. ` +
    `Commit the change so the rules stay reviewable.`;
  // Re-read rather than trusting what was sent: the file is the source of truth
  // now, and this is the cheapest possible confirmation that it holds what the
  // page thinks it does.
  await load();
}

el("policy").addEventListener("input", scheduleValidate);
el("principals").addEventListener("input", scheduleValidate);
el("token").addEventListener("input", refreshApplyButton);
el("apply").addEventListener("click", apply);
load();
</script>
</body>
</html>
""".replace("__STYLE__", STYLE + _ADMIN_STYLE)
