"""Start Agnes:  python -m agnes.server"""

from __future__ import annotations

import logging
import sys

import uvicorn

from .app import build_app
from .config import load_config


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per poll is noise
    cfg = load_config()
    if not cfg.api_key:
        sys.exit("AGNES_API_KEY is not set. Agnes holds personal data and will not start without a key.")
    uvicorn.run(
        build_app(cfg),
        host=cfg.server.host,
        port=cfg.server.port,
        log_level="warning",
        proxy_headers=False,  # the app decides for itself whose X-Forwarded-For to believe
    )


if __name__ == "__main__":
    main()
