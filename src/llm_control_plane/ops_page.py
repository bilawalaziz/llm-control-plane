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

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>llm-control-plane — ops</title>
<style>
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
  .note { font-size: .78rem; margin: .6rem 0 0; }
  .shedding { color: var(--warn); font-size: .78rem; }
  footer { margin-top: 1.5rem; color: var(--muted); font-size: .8rem; max-width: 70ch; }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .85em; }
</style>
</head>
<body>
<h1>llm-control-plane</h1>
<p class="sub" id="meta">loading…</p>
<div id="partial"></div>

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

  rows("tenants", d.tenants, t => `<tr>
      <td>${esc(t.tenant_id)}<br>${quotaBar(t.quota_used_fraction)}</td>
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
"""
