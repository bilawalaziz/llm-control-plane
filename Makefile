# Project tasks. `make check` is the gate: it runs exactly what a commit must pass.
#
# There is deliberately **no `format` target**. This repo has never been
# `ruff format`ted -- it is hand-formatted with line grouping chosen to keep
# related arguments together -- and running the formatter would rewrite nearly
# every file, burying real changes in reflow. `make lint` checks; nothing here
# rewrites your source.

PY := .venv/bin/python
RUFF := .venv/bin/ruff
COMPOSE := docker compose

# Models the committed load tests name. Warmed together because a cold Ollama
# call measured 54.5s on this host, and an unwarmed arm reports the model load
# as its own latency.
WARM_MODELS := qwen3.5:0.8b llama3.2:1b
OLLAMA := http://localhost:11434

.DEFAULT_GOAL := help
.PHONY: help setup check lint test up down infra warm hooks gpu

help:  ## Show this help
	@grep -hE '^[a-z-]+:.*?##' $(MAKEFILE_LIST) \
		| sed 's/:.*##/\t/' | awk -F'\t' '{printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup:  ## Create the venv, install deps, point git at .githooks
	# --allow-existing, never --clear: re-running setup must not delete a venv
	# somebody has already installed into.
	uv venv --python 3.12 --allow-existing .venv
	uv pip install --python $(PY) -e ".[dev]"
	$(MAKE) hooks
	@echo
	@echo "Ready. 'make up' starts Postgres and Redis; 'make check' runs the gate."

hooks:  ## Install the repo's git hooks (idempotent)
	git config core.hooksPath .githooks
	@chmod +x .githooks/* 2>/dev/null || true
	@echo "core.hooksPath -> .githooks"

check: lint test  ## The commit gate: lint then the full suite

lint:  ## ruff check only. Never ruff format -- see the note at the top.
	$(RUFF) check .

test: infra  ## Full suite. Needs Postgres and Redis up.
	$(PY) -m pytest -q

up:  ## Start Postgres (5433) and Redis (6380)
	$(COMPOSE) up -d
	@$(MAKE) --no-print-directory infra

down:  ## Stop them, keeping the volume. Never `down -v` here.
	$(COMPOSE) down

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
