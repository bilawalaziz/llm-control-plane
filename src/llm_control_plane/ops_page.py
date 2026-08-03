"""The dashboard page, as one string.

No template engine and no static directory, because adding either would mean
adding a build step, a directory to package, and a second way for this repo to
be wrong about where a file is. The page is small enough to be a literal and is
the only HTML in the project.

Everything is inline. Nothing is fetched from a CDN — an ops page that goes blank
when the network is unhappy is exactly backwards, since the network being
unhappy is when you want to look at it.

It polls one JSON endpoint. There is no websocket and no server-sent stream: the
data is a 15-minute aggregate that changes on the timescale of a poll, and a
push channel would be machinery in service of nothing.
"""

from __future__ import annotations

# Shared by every page here and by the admin panel, substituted rather than
# interpolated: the pages are full of `${...}` template literals, so an f-string
# would need every one of them escaped and the next edit would forget one.
STYLE = """
  :root {
    color-scheme: light dark;
    --bg: #fbfbfa; --fg: #1b1b19; --muted: #6b6b66; --line: #e2e2dd;
    --card: #ffffff; --ok: #2f7d4f; --warn: #b8860b; --bad: #b3352e;
    --bar: #d9d9d4;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #161614; --fg: #e9e9e4; --muted: #9a9a92; --line: #2c2c28;
      --card: #1e1e1b; --ok: #6fbf8b; --warn: #d9a441; --bad: #e0736a;
      --bar: #33332e;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 1.5rem; background: var(--bg); color: var(--fg);
    font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  h1 { font-size: 1.1rem; margin: 0 0 .25rem; }
  h2 { font-size: .8rem; text-transform: uppercase; letter-spacing: .06em;
       color: var(--muted); margin: 0 0 .6rem; font-weight: 600; }
  .sub { color: var(--muted); margin: 0 0 1.25rem; }
  .grid { display: grid; gap: 1rem; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
          padding: 1rem; overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
  th, td { text-align: right; padding: .35rem .5rem; border-bottom: 1px solid var(--line); }
  th:first-child, td:first-child { text-align: left; }
  th { color: var(--muted); font-weight: 600; font-size: .78rem; }
  tbody tr:last-child td { border-bottom: 0; }
  .bar { position: relative; height: 6px; background: var(--bar); border-radius: 3px;
         min-width: 70px; margin-top: .3rem; }
  .bar > span { position: absolute; inset: 0 auto 0 0; border-radius: 3px; background: var(--ok); }
  .bar.warn > span { background: var(--warn); }
  .bar.bad  > span { background: var(--bad); }
  .light { display: inline-block; width: .6rem; height: .6rem; border-radius: 50%;
           margin-right: .4rem; vertical-align: baseline; }
  .closed { background: var(--ok); } .half_open { background: var(--warn); }
  .open { background: var(--bad); }
  .warning { border-left: 3px solid var(--warn); padding: .6rem .8rem; margin-bottom: 1rem;
             background: var(--card); border-radius: 0 6px 6px 0; }
  .muted { color: var(--muted); }
  a { color: inherit; text-decoration-color: var(--muted); text-underline-offset: 2px; }
  a:hover { text-decoration-thickness: 2px; }
  .note { font-size: .78rem; margin: .6rem 0 0; }
  .shedding { color: var(--warn); font-size: .78rem; }
  footer { margin-top: 1.5rem; color: var(--muted); font-size: .8rem; max-width: 70ch; }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .85em; }
  .back { font-size: .8rem; }
  .kv { display: grid; grid-template-columns: auto 1fr; gap: .25rem .75rem; }
  .kv dt { color: var(--muted); }
  .kv dd { margin: 0; font-variant-numeric: tabular-nums; }
  /* The headline row. Everything in it is derived from the snapshot the page
     already fetches -- no new endpoint -- because the first question anybody
     asks is "how much, how fast, how much did it cost", and answering it in a
     table means reading six rows to find out. */
  .tiles { display: grid; gap: 1rem; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
           margin-bottom: 1rem; }
  .tile { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
          padding: .9rem 1rem; }
  .tile .label { color: var(--muted); font-size: .74rem; text-transform: uppercase;
                 letter-spacing: .06em; font-weight: 600; }
  .tile .value { font-size: 1.9rem; font-weight: 600; line-height: 1.2; margin-top: .2rem;
                 font-variant-numeric: tabular-nums; }
  .tile .hint { color: var(--muted); font-size: .78rem; margin-top: .15rem; }
  .tile.good .value { color: var(--ok); }
  .tile.warn .value { color: var(--warn); }
  .spark { width: 100%; height: 44px; display: block; }
  .spark rect { fill: var(--ok); }
  .unknown { border-left: 3px solid var(--bad); padding: .6rem .8rem; margin-bottom: 1rem;
             background: var(--card); border-radius: 0 6px 6px 0; }
"""

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>llm-control-plane — ops</title>
<style>__STYLE__</style>
</head>
<body>
<h1>llm-control-plane</h1>
<p class="sub" id="meta">loading…</p>
<div id="partial"></div>

<div class="tiles">
  <div class="tile"><div class="label">Requests</div>
    <div class="value" id="t-requests">—</div>
    <div class="hint">including the ones that were refused</div></div>
  <div class="tile good"><div class="label">Answered from cache</div>
    <div class="value" id="t-cached">—</div>
    <div class="hint" id="t-cached-hint">no model ran, nothing was spent</div></div>
  <div class="tile"><div class="label">Modelled spend</div>
    <div class="value" id="t-spend">—</div>
    <div class="hint">never billed — these models are local</div></div>
  <div class="tile" id="t-denied-tile"><div class="label">Refused by a limit</div>
    <div class="value" id="t-denied">—</div>
    <div class="hint" id="t-denied-hint">a limit doing its job, not a fault</div></div>
  <div class="tile"><div class="label">Tenants</div>
    <div class="value" id="t-tenants">—</div>
    <div class="hint">with traffic in this window</div></div>
</div>

<div class="grid">
  <div class="card">
    <h2>Tenants — spend against quota</h2>
    <table><thead><tr>
      <th>tenant</th><th>requests</th><th>modelled spend</th><th>denied</th><th>cached</th>
    </tr></thead><tbody id="tenants"></tbody></table>
  </div>

  <div class="card">
    <h2>Models — latency and spend</h2>
    <table><thead><tr>
      <th>model</th><th>requests</th><th>p50</th><th>p95</th><th>p99</th><th>spend</th>
    </tr></thead><tbody id="models"></tbody></table>
  </div>

  <div class="card">
    <h2>Backends — breaker state</h2>
    <table><thead><tr>
      <th>backend</th><th>state</th><th>consecutive failures</th>
    </tr></thead><tbody id="breakers"></tbody></table>
  </div>

  <div class="card">
    <h2>Shed to a cheaper model</h2>
    <table><thead><tr>
      <th>substitution</th><th>why</th><th>requests</th><th>cost</th><th>at the original rate</th>
    </tr></thead><tbody id="shed"></tbody></table>
    <p class="muted note">The right-hand column is <strong>counterfactual</strong>:
    these token counts priced at the model the traffic was shed away from. That
    model would not have produced the same token counts, so it indicates scale
    rather than a saving anybody banked.</p>
  </div>

  <div class="card">
    <h2>Decisions</h2>
    <table><thead><tr><th>outcome</th><th>count</th></tr></thead>
    <tbody id="decisions"></tbody></table>
  </div>

  <div class="card">
    <h2>Cache</h2>
    <table><thead><tr><th>kind</th><th>count</th></tr></thead>
    <tbody id="cache"></tbody></table>
  </div>
</div>

<footer>
  <p><strong>Spend is modelled, never billed.</strong> These are local models;
  the figures come from a published rate card for the equivalent hosted models.</p>
  <p><strong>There is still no ramp-load button.</strong> The plan sketched one,
  and two things justified leaving it out. One of them has expired: shedding to a
  cheaper model is built now, and the shed panel above is what the button existed
  to make visible. The other has not — it would be a load-generating endpoint
  inside a multi-tenant gateway, reachable by anything that can reach this page,
  and no amount of demo value makes that a good thing to leave in a service that
  fronts other people's traffic. Drive load with
  <code>./loadtest/run_shed.sh</code> and watch this page.</p>
</footer>

<script>
const fmtUsd = n => "$" + Number(n).toFixed(4);
const fmtMs  = n => n === null || n === undefined ? "—" : Math.round(n) + " ms";
const esc = s => String(s).replace(/[&<>"']/g, c => (
  {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function quotaBar(frac) {
  if (frac === null || frac === undefined) return '<span class="muted">no ceiling</span>';
  const pct = Math.min(frac * 100, 100);
  const cls = frac >= 0.9 ? "bad" : frac >= 0.7 ? "warn" : "";
  return `${(frac * 100).toFixed(1)}%` +
         `<div class="bar ${cls}"><span style="width:${pct}%"></span></div>`;
}

function rows(el, items, render) {
  document.getElementById(el).innerHTML =
    items.length ? items.map(render).join("") :
    '<tr><td colspan="6" class="muted">nothing in this window</td></tr>';
}

function set(el, value) { document.getElementById(el).textContent = value; }

// Summed here rather than served: every one of these is already in the
// snapshot, and a second endpoint computing the same totals is a second thing
// that can disagree with the tables underneath it.
function headline(d) {
  const requests = d.tenants.reduce((n, t) => n + t.requests, 0);
  const cached   = d.tenants.reduce((n, t) => n + t.cache_hits, 0);
  const denied   = d.tenants.reduce((n, t) => n + t.denials, 0);
  const spend    = d.tenants.reduce((n, t) => n + t.spend_usd, 0);

  set("t-requests", requests.toLocaleString());
  set("t-cached", cached.toLocaleString());
  set("t-cached-hint", requests
    ? `${Math.round(cached / requests * 100)}% of requests — no model ran`
    : "no model ran, nothing was spent");
  set("t-spend", fmtUsd(spend));
  set("t-denied", denied.toLocaleString());
  set("t-tenants", d.tenants.length.toLocaleString());

  // Coloured only when there is something to colour. Selected by id rather than
  // by the class being toggled: `querySelector(".tile.warn")` stops finding the
  // element the moment the class comes off, so the next poll would throw.
  document.getElementById("t-denied-tile").classList.toggle("warn", denied > 0);
}

async function refresh() {
  let d;
  try {
    // Absolute. Relative would be resolved against `/ops`, which has no trailing
    // slash, so the browser drops the last segment and asks for `/api/snapshot`.
    d = await (await fetch("/ops/api/snapshot")).json();
  } catch (e) {
    document.getElementById("meta").textContent = "cannot reach the gateway";
    return;
  }

  document.getElementById("meta").textContent =
    `last ${d.window_minutes} minutes · generated ${d.generated_at}`;

  document.getElementById("partial").innerHTML = d.partial
    ? `<div class="warning"><strong>This is a partial sample.</strong>
       ${d.dropped_rows.toLocaleString()} decision-log rows could not be written
       since this process started, so every count below is a floor rather than a
       total. The writer sheds under load, which is exactly when these numbers
       matter most.</div>`
    : "";

  headline(d);

  rows("tenants", d.tenants, t => `<tr>
      <td><a href="/ops/t/${encodeURIComponent(t.tenant_id)}">${esc(t.tenant_id)}</a>
          <br>${quotaBar(t.quota_used_fraction)}</td>
      <td>${t.requests.toLocaleString()}</td>
      <td>${fmtUsd(t.spend_usd)}${t.quota_usd
          ? ' <span class="muted">/ ' + fmtUsd(t.quota_usd) + "</span>" : ""}</td>
      <td>${t.denials.toLocaleString()}</td>
      <td>${t.cache_hits.toLocaleString()}</td></tr>`);

  rows("models", d.models, m => `<tr>
      <td>${esc(m.model)}</td>
      <td>${m.requests.toLocaleString()}</td>
      <td>${fmtMs(m.p50_ms)}</td><td>${fmtMs(m.p95_ms)}</td><td>${fmtMs(m.p99_ms)}</td>
      <td>${fmtUsd(m.spend_usd)}</td></tr>`);

  rows("breakers", d.breakers, b => `<tr>
      <td>${esc(b.backend)}</td>
      <td><span class="light ${esc(b.state)}"></span>${esc(b.state)}
          ${b.shedding ? '<div class="shedding">shedding to a cheaper model</div>' : ""}</td>
      <td>${b.failures}</td></tr>`);

  rows("shed", d.shed || [], s => `<tr>
      <td>${esc(s.from_model)} &rarr; ${esc(s.to_model)}</td>
      <td>${esc(s.reason)}</td>
      <td>${s.requests.toLocaleString()}</td>
      <td>${fmtUsd(s.spend_usd)}</td>
      <td class="muted">${fmtUsd(s.would_have_cost_usd)}</td></tr>`);

  rows("decisions", Object.entries(d.decisions),
       ([k, v]) => `<tr><td>${esc(k)}</td><td>${v.toLocaleString()}</td></tr>`);
  rows("cache", Object.entries(d.cache),
       ([k, v]) => `<tr><td>${esc(k)}</td><td>${v.toLocaleString()}</td></tr>`);
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
""".replace("__STYLE__", STYLE)


TENANT_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>llm-control-plane — tenant</title>
<style>__STYLE__</style>
</head>
<body>
<p class="back"><a href="/ops">← all tenants</a></p>
<h1 id="title">…</h1>
<p class="sub" id="meta">loading…</p>
<div id="unknown"></div>
<div id="partial"></div>

<div class="grid">
  <div class="card">
    <h2>Enforced limits, by credential</h2>
    <table><thead><tr>
      <th>subject</th><th>quota</th><th>max out</th><th>in flight</th>
      <th>req/s</th><th>burst</th><th>routing</th>
    </tr></thead><tbody id="subjects"></tbody></table>
    <p class="muted note">These are the limits <strong>being enforced</strong>, not
    the ones written in the principal file — a ceiling can come from the
    entitlement, from a policy rule or from the service default. A policy rule
    constrains a (subject, model) pair, so per-model ceilings are not shown here.</p>
  </div>

  <div class="card">
    <h2>Now</h2>
    <dl class="kv">
      <dt>requests</dt><dd id="k-requests">—</dd>
      <dt>generations</dt><dd id="k-generations">—</dd>
      <dt>coalesced</dt><dd id="k-coalesced">—</dd>
      <dt>modelled spend</dt><dd id="k-spend">—</dd>
      <dt>quota used</dt><dd id="k-quota">—</dd>
      <dt>in flight</dt><dd id="k-inflight">—</dd>
    </dl>
  </div>

  <div class="card">
    <h2>Requests over the window</h2>
    <svg class="spark" id="spark" preserveAspectRatio="none"></svg>
    <p class="muted note" id="spark-note"></p>
  </div>

  <div class="card">
    <h2>Outcomes</h2>
    <table><thead><tr><th>decision</th><th>count</th></tr></thead>
    <tbody id="decisions"></tbody></table>
    <p class="muted note">Every refusal has its own word. <code>deny_quota</code> and
    <code>deny_concurrency</code> are answered differently: one is out of budget,
    the other is out of slots.</p>
  </div>

  <div class="card">
    <h2>Models — latency and spend</h2>
    <table><thead><tr>
      <th>model</th><th>requests</th><th>p50</th><th>p95</th><th>p99</th><th>spend</th>
    </tr></thead><tbody id="models"></tbody></table>
  </div>

  <div class="card">
    <h2>Cache</h2>
    <table><thead><tr><th>kind</th><th>count</th></tr></thead>
    <tbody id="cache"></tbody></table>
  </div>
</div>

<footer>
  <p><strong>Spend is modelled, never billed.</strong> These are local models; the
  figures come from a published rate card for the equivalent hosted models.</p>
</footer>

<script>
const fmtUsd = n => "$" + Number(n).toFixed(4);
const fmtMs  = n => n === null || n === undefined ? "—" : Math.round(n) + " ms";
const esc = s => String(s).replace(/[&<>"']/g, c => (
  {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = n => n === null || n === undefined ? "—" : Number(n).toLocaleString();

// The tenant is the last path segment, decoded. Taken from the URL rather than
// baked in, because this one string is served for every tenant.
const TENANT = decodeURIComponent(location.pathname.split("/").pop());

function rows(el, items, render, cols) {
  document.getElementById(el).innerHTML =
    items.length ? items.map(render).join("") :
    `<tr><td colspan="${cols || 6}" class="muted">nothing in this window</td></tr>`;
}

function sparkline(buckets) {
  const svg = document.getElementById("spark");
  const note = document.getElementById("spark-note");
  if (!buckets.length) {
    svg.innerHTML = "";
    note.textContent = "no requests in this window";
    return;
  }
  const peak = Math.max(...buckets.map(b => b.requests), 1);
  const w = 100 / buckets.length;
  svg.setAttribute("viewBox", "0 0 100 100");
  svg.innerHTML = buckets.map((b, i) => {
    const h = (b.requests / peak) * 100;
    return `<rect x="${i * w}" y="${100 - h}" width="${w * 0.86}" height="${h}"></rect>`;
  }).join("");
  note.textContent = `peak ${peak.toLocaleString()} requests in one bucket, `
    + `${buckets.length} buckets`;
}

async function refresh() {
  let d;
  try {
    d = await (await fetch(`/ops/api/tenant/${encodeURIComponent(TENANT)}`)).json();
  } catch (e) {
    document.getElementById("meta").textContent = "cannot reach the gateway";
    return;
  }

  document.getElementById("title").textContent = d.tenant_id;
  document.getElementById("meta").textContent =
    `last ${d.window_minutes} minutes · generated ${d.generated_at}`;

  // A tenant nobody has configured and a tenant that has sent nothing look
  // identical in every panel below, so the difference is stated rather than left
  // to be inferred from empty tables.
  document.getElementById("unknown").innerHTML = d.known ? "" :
    `<div class="unknown"><strong>No credential in the running configuration
     carries this tenant.</strong> Either the name is wrong, or it was removed
     since these rows were written.</div>`;

  document.getElementById("partial").innerHTML = d.partial
    ? `<div class="warning"><strong>This is a partial sample.</strong>
       ${d.dropped_rows.toLocaleString()} decision-log rows could not be written
       since this process started, so every count below is a floor rather than a
       total.</div>`
    : "";

  document.getElementById("k-requests").textContent = num(d.requests);
  document.getElementById("k-generations").textContent = num(d.generations);
  document.getElementById("k-coalesced").textContent = num(d.coalesced);
  document.getElementById("k-spend").textContent = fmtUsd(d.spend_usd)
    + (d.quota_usd ? ` / ${fmtUsd(d.quota_usd)}` : "");
  document.getElementById("k-quota").textContent =
    d.quota_used_fraction === null || d.quota_used_fraction === undefined
      ? "no ceiling" : (d.quota_used_fraction * 100).toFixed(1) + "%";
  // None and 0 are different: no limiter configured, versus a limiter reading
  // zero. Rendering both as "0" would hide an unbounded tenant.
  document.getElementById("k-inflight").textContent =
    d.in_flight === null || d.in_flight === undefined ? "no limiter" : num(d.in_flight);

  rows("subjects", d.subjects, s => `<tr>
      <td>${esc(s.subject)}<br><span class="muted">${
        s.allowed_models.length ? s.allowed_models.map(esc).join(", ") : "no models"}</span></td>
      <td>${s.quota_usd === null ? '<span class="muted">none</span>' : fmtUsd(s.quota_usd)}</td>
      <td>${num(s.max_output_tokens)}</td>
      <td>${s.max_in_flight === null ? '<span class="muted">∞</span>' : num(s.max_in_flight)}</td>
      <td>${s.requests_per_second === null
            ? '<span class="muted">∞</span>' : s.requests_per_second}</td>
      <td>${num(s.rate_burst)}</td>
      <td>${s.routing_policy || '<span class="muted">default</span>'}</td></tr>`, 7);

  rows("models", d.models, m => `<tr>
      <td>${esc(m.model)}</td>
      <td>${num(m.requests)}</td>
      <td>${fmtMs(m.p50_ms)}</td><td>${fmtMs(m.p95_ms)}</td><td>${fmtMs(m.p99_ms)}</td>
      <td>${fmtUsd(m.spend_usd)}</td></tr>`);

  rows("decisions", Object.entries(d.decisions),
       ([k, v]) => `<tr><td>${esc(k)}</td><td>${v.toLocaleString()}</td></tr>`, 2);
  rows("cache", Object.entries(d.cache),
       ([k, v]) => `<tr><td>${esc(k)}</td><td>${v.toLocaleString()}</td></tr>`, 2);

  sparkline(d.buckets || []);
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
""".replace("__STYLE__", STYLE)
