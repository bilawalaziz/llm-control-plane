"""Entry point.

.venv/bin/python -m llm_control_plane.main
.venv/bin/uvicorn llm_control_plane.main:app

Either needs LCP_JWT_SECRET, or LCP_ALLOW_DEV_JWT_SECRET=true for a local run.
"""

from __future__ import annotations

import logging

from .app import create_app
from .config import get_settings

logging.basicConfig(
    level=get_settings().log_level.upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

app = create_app()


def run() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "llm_control_plane.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
    )


if __name__ == "__main__":
    run()
