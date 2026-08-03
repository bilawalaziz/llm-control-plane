"""Write `api/openapi.json` from the running app's own schema.

    .venv/bin/python scripts/export_openapi.py     # or: make openapi

The committed file exists so a client — Postman, Insomnia, a generator — can be
pointed at a file rather than at a gateway that has to be running first. That
makes it a copy, and a copy with no owner goes stale: `test_demo_surfaces.py`
fails when the file and the app disagree, so the only way to change the API is to
regenerate it in the same commit.

The export does not depend on configuration. `/ops` and `/admin` are registered
with `include_in_schema=False`, so a gateway with every surface enabled publishes
exactly what a gateway with none of them enabled publishes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from llm_control_plane.app import create_app  # noqa: E402

OUTPUT = ROOT / "api" / "openapi.json"


def schema() -> dict:
    """The published schema. Imported by the drift test as well as by main()."""
    return create_app().openapi()


def main() -> int:
    document = schema()
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
    paths = ", ".join(sorted(document["paths"]))
    print(f"wrote {OUTPUT.relative_to(ROOT)}: {paths}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
