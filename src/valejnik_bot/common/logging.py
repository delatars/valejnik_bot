"""Stdlib logging setup, configured once from `app.run()`.

Takes the level as an argument so it need not import `config`, and imports nothing from
`valejnik_bot` at all. `stdout`, never `stderr`: the container collects stdout and Docker's
json-file driver is configured in `compose.yaml`. No file handlers, no rotation, no
third-party logging library.
"""

from __future__ import annotations

import logging.config
from typing import Any


def setup_logging(level: str) -> None:
    """Install the single stdout handler and set the root level."""
    config: dict[str, Any] = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "std": {"format": "%(asctime)s %(levelname)-8s %(name)s %(message)s"},
        },
        "handlers": {
            "stdout": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "formatter": "std",
            },
        },
        "root": {"level": level.upper(), "handlers": ["stdout"]},
        "loggers": {
            # aiogram logs one line per update at INFO; keep it but never below the root level
            "aiogram.event": {"level": "WARNING"},
            "aiogram.middlewares": {"level": "WARNING"},
        },
    }
    logging.config.dictConfig(config)
