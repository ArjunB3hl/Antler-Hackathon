"""Start uvicorn with Gatehouse's logging. Run as `python -m app.serve` (see the Dockerfile).

uvicorn is started from Python rather than its CLI so that the logging
configuration (a dict owned by app.logging_setup) reaches the parent process and
every worker. uvicorn's own access log is off; app.main writes the access line.
"""

from __future__ import annotations

import uvicorn

from app.logging_setup import LOGGING_CONFIG

WORKERS = 4


def main() -> None:
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8080,
        workers=WORKERS,
        server_header=False,
        timeout_graceful_shutdown=5,
        access_log=False,
        log_config=LOGGING_CONFIG,
    )


if __name__ == "__main__":
    main()
