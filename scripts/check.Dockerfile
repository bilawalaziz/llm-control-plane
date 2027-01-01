FROM python:3.12-slim
RUN apt-get update -qq && apt-get install -y -qq git redis-tools >/dev/null
# The suite clears its cache with `docker exec lcp-redis ...`. Here Redis shares
# the network, so the same command runs in place.
RUN printf '#!/bin/sh\nshift 2\nexec "$@"\n' > /usr/local/bin/docker \
 && printf '#!/bin/sh\nexec /usr/bin/redis-cli -p 6380 "$@"\n' > /usr/local/bin/redis-cli \
 && chmod +x /usr/local/bin/docker /usr/local/bin/redis-cli
WORKDIR /src
COPY pyproject.toml .github/workflows/ci.yml /deps/
RUN mkdir -p /deps/src && cd /deps \
 && pip install -q --root-user-action=ignore ".[dev,mcp]" "$(grep -o 'ruff==[0-9.]*' ci.yml)" \
 && pip uninstall -q -y --root-user-action=ignore llm-control-plane \
 && python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"
COPY . .
RUN pip install -q --root-user-action=ignore --no-deps -e . \
 && git init -q && git add -A && git -c user.name=check -c user.email=check@localhost commit -qm check
