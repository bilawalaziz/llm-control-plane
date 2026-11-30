# Project tasks. `make check` is the gate: it runs exactly what a commit must pass.
#
# `make format` rewrites; `make lint` only reports, so the gate never edits your
# source out from under you.

PY := .venv/bin/python
RUFF := .venv/bin/ruff
COMPOSE := docker compose

# Models the committed load tests name. Warmed together because a cold Ollama
# call measured 54.5s on this host, and an unwarmed arm reports the model load
# as its own latency.
WARM_MODELS := qwen3.5:0.8b llama3.2:1b
OLLAMA := http://localhost:11434

.DEFAULT_GOAL := help
.PHONY: help setup config check lint format test up down infra warm hooks gpu preflight merge \
        run run-stub openapi observe observe-down demo

help:  ## Show this help
	@grep -hE '^[a-z-]+:.*?##' $(MAKEFILE_LIST) \
		| sed 's/:.*##/\t/' | awk -F'\t' '{printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup: config  ## Create the venv, install deps, write config, point git at .githooks
	# --allow-existing, never --clear: re-running setup must not delete a venv
	# somebody has already installed into.
	uv venv --python 3.12 --allow-existing .venv
	uv pip install --python $(PY) -e ".[dev]"
	$(MAKE) hooks
	@echo
	@echo "Ready. 'make up' starts Postgres and Redis; 'make run' starts the gateway."

# Neither real file is committed -- principals.json is gitignored because it is
# a working copy's own entitlements -- so a fresh clone has *no* principals at
# all and the gateway refuses every call with `unknown principal`. Only prose
# said to copy them, which is a setup step held in a document rather than in the
# tooling. Nothing here overwrites: these files belong to whoever is running it.
#
# Tested with `[ -f ]` rather than `cp -n`: GNU cp exits 0 when it declines to
# overwrite, so `cp -n ... && echo wrote` reports having written a file it left
# alone -- which is worse than silence, because it is the message that would tell
# you your edits had just been replaced.
config:  ## Create config/ from the tracked examples, never overwriting
	@if [ ! -f config/principals.json ]; then \
		cp config/principals.example.json config/principals.json; \
		echo "wrote config/principals.json"; fi
	@if [ ! -f config/policy.yaml ]; then \
		cp config/policy.example.yaml config/policy.yaml; \
		echo "wrote config/policy.yaml — the policy engine now decides, and each principal's allowed_models list is ignored"; fi
	@echo "config/ ready (anything that already existed was left alone)"

hooks:  ## Install the repo's git hooks (idempotent)
	git config core.hooksPath .githooks
	@chmod +x .githooks/* 2>/dev/null || true
	@echo "core.hooksPath -> .githooks"

check: lint test  ## The commit gate: lint then the full suite

lint:  ## ruff check and a formatting check. Reports; never rewrites.
	$(RUFF) check .
	$(RUFF) format --check .

format:  ## Apply ruff's formatting
	$(RUFF) format .

# PR= is optional; without it the script infers the PR from the current branch.
preflight:  ## Everything checked before a merge, without merging. PR=<n>
	@scripts/merge-pr.sh --preflight $(PR)

merge:  ## Preflight, merge with a merge commit, then re-run the gate on the base. PR=<n>
	@scripts/merge-pr.sh $(PR)

test: infra  ## Full suite. Needs Postgres and Redis up.
	$(PY) -m pytest -q

up:  ## Start Postgres (5433) and Redis (6380)
	$(COMPOSE) up -d
	@$(MAKE) --no-print-directory infra

down:  ## Stop them, keeping the volume. Never `down -v` here.
	$(COMPOSE) down

# The invocation used to live only in main.py's module docstring, so the first
# thing anybody wants to do was the one thing `make help` did not mention.
#
# `/ops` is on here and off everywhere else by default. That is not a
# contradiction: the page shows every tenant's spend in one table, which is a
# deliberate act on a machine somebody is sitting in front of and a data leak on
# a shared one. The default protects the second case; this target serves the first.
# The same reasoning covers the published JWT secret: allowed here, refused
# everywhere that does not ask for it.
run: config infra  ## Start the gateway with /ops enabled
	@LCP_OPS_DASHBOARD_ENABLED=true $(PY) -c 'from llm_control_plane.config import get_settings as g; s = g(); base = f"http://{s.host}:{s.port}"; print(f"ops      {base}/ops"); print(f"metrics  {base}/metrics"); print(f"docs     {base}/docs")'
	@LCP_OPS_DASHBOARD_ENABLED=true LCP_ALLOW_DEV_JWT_SECRET=true $(PY) -m llm_control_plane.main

run-stub: config infra  ## Same gateway, fake backend: no GPU and no models needed
	@$(PY) scripts/stub_serve.py

# The committed spec is what a client imports without having to start anything
# first. It is a copy, so a test fails when it and the app disagree -- run this
# in the same commit as any change to the published API.
openapi:  ## Regenerate api/openapi.json from the app
	@$(PY) scripts/export_openapi.py

# Behind a compose profile, so `make up` and the suite never start these.
observe:  ## Prometheus (9390) and Grafana (3300), preloaded with the dashboard
	$(COMPOSE) --profile observe up -d
	@echo
	@echo "grafana     http://localhost:3300  (no login; the dashboard is the home page)"
	@echo "prometheus  http://localhost:9390"
	@echo "It scrapes the gateway on the host — 'make run' in another terminal."

observe-down:  ## Stop them. The gateway and its data are untouched.
	$(COMPOSE) --profile observe stop prometheus grafana

# Drives whatever is already running on :8080, so it does not care whether that
# is `make run` or `make run-stub`. A demonstration, never a measurement -- see
# the script's docstring and rules/measurement.md.
demo:  ## Provoke one of everything -- a cache hit, a refusal, a burst -- for the dashboards
	@$(PY) scripts/demo.py

# pg_isready is NOT installed on this host, so CI's `until pg_isready -h
# localhost` spins forever and reads as a hung test run rather than a failure.
# Ask the container instead, and fail fast with a fixable message.
infra:
	@$(COMPOSE) exec -T postgres pg_isready -U lcp -d lcp >/dev/null 2>&1 \
		|| { echo "Postgres (lcp-postgres:5433) is not accepting connections. Run: make up"; exit 1; }
	@$(COMPOSE) exec -T redis redis-cli ping >/dev/null 2>&1 \
		|| { echo "Redis (lcp-redis:6380) is not answering. Run: make up"; exit 1; }

warm:  ## Load the load-test models before measuring anything
	@for model in $(WARM_MODELS); do \
		printf 'warming %s ... ' "$$model"; \
		curl -s $(OLLAMA)/v1/chat/completions \
			-H 'content-type: application/json' \
			-d "{\"model\":\"$$model\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":1}" \
			-o /dev/null -w 'took %{time_total}s\n'; \
	done
	@$(MAKE) --no-print-directory gpu

gpu:  ## What is resident on the card right now, and what is left
	@nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader
	@curl -s $(OLLAMA)/api/ps | $(PY) -c 'import json, sys; \
models = json.load(sys.stdin).get("models", []); \
print("\n".join("  %-24s %5d MiB" % (m["name"], m["size_vram"] // 2**20) for m in models) \
      or "  (ollama holds nothing)")'
