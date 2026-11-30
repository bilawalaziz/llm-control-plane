# The admin surface

Change who may call what without restarting, without a database, and without
taking the rules out of git — the panel writes the file, and tells you what the
file would do before you commit to it.

Part of the [llm-control-plane](../README.md) measurement write-up.

---

### The tension this had to resolve

[`policy.py`](../src/llm_control_plane/policy.py) opens by arguing that rules
belong in YAML versioned in git, so a change to who may call what is "a
reviewable diff rather than an edit to a JSON blob nobody reads". An admin panel
cuts directly against that — unless the panel *writes the file*.

So it does. Every write lands in `config/policy.yaml` or
`config/principals.json`, and the running engine is then rebuilt from what was
written. **The panel can do nothing a `git diff` cannot show.** After an apply the
working tree is dirty and wants committing, and the page says so.

What the panel adds is not a capability. It is telling you what the diff *means*
before you make it.

### Three verbs, and the middle one is the point

| | |
|---|---|
| `GET /admin/api/config` | both documents as text, which file each came from, whether writes are possible at all |
| `POST /admin/api/validate` | parse; return errors, a unified diff against the file, and the impact table |
| `POST /admin/api/apply` | re-validate, back up, write atomically, reload — **requires the operator token** |

A diff says three lines changed. The impact table says which credential loses
which model:

```
acme-prod   llama3.2:1b   allow (acme-mid, out=512)  ->  deny (default-deny)
```

It is computed by building the candidate engine and store in memory and
evaluating both them and the running configuration over every (subject, model)
pair, reporting only the cells that differ. Cheap enough to run on every
keystroke — [policy](policy.md) measures the policy stage at about 0.03–0.06 ms
for up to 100 rules, and this is that order of cost times a handful of
credentials times the models one process serves.

**Ceilings are reported as enforced, not as written.** A rule saying
`max_output_tokens: 1024` under a service cap of 512 shows 512, because 512 is
what happens. The same discipline the [tenant drill-down](ops.md) uses, for the
same reason: a page that echoes the number in the file back is reporting a limit
nobody applies.

**Entitlement changes are their own table.** A quota or a rate limit is not a
per-model verdict, and a credential being *removed* is not a row about models —
it stops authenticating entirely, so per-model rows for it would describe a
situation that cannot arise.

**Only the models this process serves are evaluated.** A rule about a model no
enabled backend runs cannot change a decision here — `LCP_ENABLED_BACKENDS`
deliberately runs two of the three declared tiers on this host — so listing it
would promise an effect that will not happen. The page states the size of the set
it checked, because "nothing changes" means little without it.

### Text goes in and the same text comes out

A document is parsed to check it and then written **verbatim**, never
re-serialised from the parsed form. A round trip through a YAML loader and dumper
discards every comment and reorders every key, and
[`config/policy.example.yaml`](../config/policy.example.yaml) is more comment
than rule — the comments are where the semantics are explained. A panel whose
first edit produces a two-hundred-line reformatting diff is a panel nobody is
allowed to use twice.

### The diff is against the file; the impact is against what is running

Usually the same thing. When they are not, that is the most important fact on the
page: somebody edited the file and never applied it, so the change being
previewed sits on top of an edit nobody loaded. Reported as **drift** rather than
silently picking one of the two baselines. A file that no longer parses is drift
as well — whatever is running cannot have come from it — and that case is
reported even though the proposal itself is refused.

### What a write does, in order

Validate **both** documents, then write, then reload. Two documents means two
writes, and the common failure — a document that does not parse — must not be
able to leave one of them applied. A valid policy alongside a broken principal
store writes neither.

The backup is taken before the write, not after: a backup that fails has to stop
the write rather than follow it. `os.replace` onto a temporary file in the same
directory is atomic, so a concurrent reader sees the whole old file or the whole
new one and never a half-written policy — which is the one state
`PolicyEngine.from_file` treats as fatal. Backups accumulate as
`config/<name>.<timestamp>.bak` and are never pruned; deleting an operator's
record of what the rules used to be is not a decision this code makes on its own.
`config/*.bak` is gitignored, because the existing rule covers one exact filename
and a backup of the principal store holds the same entitlements the file does.

**The reload re-reads from disk.** The candidate objects built during validation
are thrown away and the configuration is loaded again through the same
`load_policy` and `load_principals` that startup uses. What is live is then
provably what an operator would find in the tree, and there is no second loading
path to drift from the first. If that load fails, the previous objects stay
bound — `PolicyEngine.from_file`'s "a malformed policy must never degrade to no
policy", extended from startup to runtime — and the response says the files were
written and the process is behind, because a bare 500 would be read as "the
change did not happen", which is the single wrong conclusion available.

A reload governs requests that **start** after it. One already past the policy
stage keeps the decision it was given.

### The reload has to reach everything holding the store

`Authenticator` keeps its own reference to the `PrincipalStore` it was
constructed with. Assigning `service.principals` a new object left authentication
deciding from the old file while `entitlements()` and the ops page read the new
one, so **a credential added by a reload came back `401 unknown principal` from a
gateway that had just been told about it**. Latent until something reloaded;
this surface is what made it reachable.

The dict inside the one shared object is swapped instead — a single assignment,
so every holder of that reference sees the whole new set or the whole old one.
The engine has no such alias. The test that covers it authenticates as a
credential the reload introduced, and it was confirmed failing against the naive
form.

### Turning the policy file on is a mode change

Going from no policy file to one makes every `allowed_models` list in the
principal store stop being consulted, and removing one makes them start again.
The largest change this surface can make and the least visible in a diff: the
per-pair rows show the consequences and nothing in them says why. It is called
out on its own line.

An empty policy *document* and no policy document mean opposite things. Zero
rules denies everything — no match is a deny — while no document at all falls
back to the allow-list and denies nothing on its own. An operator who clears the
box is asking for the second.

### Authentication

Two settings, both fail-closed:

- **`LCP_ADMIN_ENABLED`** (default off). Separate from
  `LCP_OPS_DASHBOARD_ENABLED`, deliberately: reading every tenant's spend and
  rewriting every tenant's entitlements are not the same risk, and an operator
  who wants the first should not have to accept the second. When off the routes
  are **not registered**, rather than registered and returning 404 — a route that
  404s still appears in the schema and tells a prober what this deployment could
  be made to expose, and that argument is stronger here than on the ops page.
- **`LCP_ADMIN_TOKEN`** (default empty), compared with `secrets.compare_digest`.
  **Unset means every write returns 503**, and the message names the variable. No
  token is not an open surface, it is a deployment that has not finished being
  configured; answering 401 would send an operator looking for a credential that
  does not exist anywhere. `GET /admin/api/config` reports `writable: false` so
  the panel renders read-only rather than letting somebody discover this halfway
  through an edit.

Reads and `validate` carry no credential, like `/ops`, and
[`_register_ops`](../src/llm_control_plane/app.py)'s reasoning is extended rather
than contradicted: the JWTs this gateway understands identify callers, not
operators, so an operator credential is a shared secret configured out of band
and the whole surface still belongs on an interface callers cannot reach.
`validate` in particular has to stay unauthenticated, or an operator could not
see the blast radius of a change until they had already assembled the credential
to make it — which is an operator who assembles the credential first and looks
second.

The token is held in a field on the page and sent as a bearer header. It is never
stored: a panel that remembered an operator credential in local storage would be
a credential store nobody audited, on the one interface that can rewrite every
tenant's entitlements. A test asserts the page contains no `localStorage`,
`sessionStorage` or `document.cookie`.

### What is not here

**No rollback button.** The `.bak` files are what a revert reads from, and
`config/policy.yaml` is in git, which is a better revert than anything this page
could offer. Adding one would mean a second write path with its own semantics.

**No per-request preview.** `validate` answers "what would this rule do to this
credential", not "what would this rule have done to yesterday's traffic".
Replaying the decision log against a candidate policy is a real thing to want and
is not built; it would need the log's prompts, which it deliberately does not
store.

**No audit log of who changed what.** There is one operator credential and no
operator identity, so there is nothing truthful to record beyond a warning line
in the process log naming the files and the number of decisions changed. An
audit trail attributing every change to "the token holder" reads as accountability
and provides none.
