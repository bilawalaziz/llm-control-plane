# Data and secrets — this repo

- **Never `docker compose down -v`.** The Postgres volume holds the decision log
  every published number was read from.
- **Never commit `config/principals.json` or any `.env`.** Provider keys come
  from the environment only. Prompt bodies are never written to the decision log
  — it stores a SHA-256 instead.
- **`config/principals.json` is gitignored**; `principals.example.json` is the
  tracked template. It has drifted from the live backend set before — an entry
  for a model no backend serves. Startup now names such grants and a test holds
  the example to the declared set.
- **`config/policy.yaml` is optional and changes behaviour when present**: the
  per-principal `allowed_models` list is then ignored entirely. Absent falls back
  to it; malformed refuses to start. `config/policy.example.yaml` is tracked.
- **`loadtest/results/**` is committed raw**, including the runs that failed and
  their post-mortems. Keep every run a published figure or document rests on.
  `loadtest/redact.sh` replaces the hostname and home paths with placeholders.
- **`CLAUDE.local.md` is gitignored** and holds the commit identity. Never commit
  it.
