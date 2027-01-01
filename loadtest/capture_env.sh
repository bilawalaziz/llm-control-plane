#!/usr/bin/env bash
# Record the state of the machine at the moment a measurement is taken.
#
# This exists because of a mistake worth keeping: the first baseline in this
# repo was taken while the GPU was still recovering from having a 4.6 GB model
# resident, and ran ~2.6x slower than the same test does on a settled machine.
# Nothing in the captured environment file said so, and the only reason it was
# caught was that a later run through the gateway came out *faster* than the
# no-gateway baseline -- an impossible result that turned out to be a real one
# about the machine rather than the code.
#
# So: residency and clocks get written down next to every number now.
#   usage: capture_env.sh <label> <output-file>
#
# It checks its own output before returning. Every command below falls back to
# "unknown" rather than failing, which is right -- a missing nvidia-smi should not
# abort a campaign midway -- but it means a file full of "unknown" is
# indistinguishable, to `ls` and to git, from a real capture. Six committed
# captures for the noisy-neighbour campaign held nothing but this script's usage
# message and nobody noticed until the campaign was long over. So the last thing
# it does is read back what it wrote.
set -uo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/redact.sh"

LABEL="${1:?label required}"
OUT="${2:?output file required}"

{
  echo "--- ${LABEL} @ $(date -Is) ---"
  echo "gpu: $(nvidia-smi --query-gpu=name,memory.total,memory.used,clocks.sm,temperature.gpu,utilization.gpu --format=csv,noheader 2>/dev/null || echo unknown)"
  echo "gpu processes:"
  nvidia-smi --query-compute-apps=pid,used_memory,name --format=csv,noheader 2>/dev/null | sed 's/^/  /' || echo "  unknown"
  echo "ollama resident models (name, vram bytes):"
  curl -s http://localhost:11434/api/ps \
    | python3 -c "import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    print('  unavailable'); raise SystemExit
for m in d.get('models',[]):
    print(f\"  {m['name']} total={m['size']} vram={m.get('size_vram')}\")
if not d.get('models'):
    print('  none resident')" 2>/dev/null || echo "  unavailable"
  echo "llama-server args: $(pgrep -a llama-server | head -1 || echo none)"
} | redact >> "$OUT"

# The point of the file is GPU residency next to the number. A capture whose gpu
# line reads "unknown" records the machine state of a machine it could not see,
# and the campaign that writes it should stop rather than publish a figure with a
# blank beside it. `tests/test_repo_hygiene.py` holds the committed files to the
# same shape.
if ! grep -Fq -- "--- ${LABEL} @" "$OUT"; then
  echo "capture_env.sh: wrote no header to ${OUT}" >&2
  exit 1
fi
if grep -q '^gpu: unknown$' "$OUT"; then
  echo "capture_env.sh: nvidia-smi told us nothing; ${OUT} records no GPU state" >&2
  exit 1
fi
