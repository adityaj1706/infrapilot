"""One JSON object per log line, so run_id and status can be filtered on.

Callers pass context with `extra={"run_id": ..., "status": ...}`. Only the
keys in CONTEXT_KEYS are copied into the line: an accidental extra (a
settings object, a URL) never reaches the output.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

CONTEXT_KEYS = ("run_id", "status", "worker", "error_class", "event")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key in CONTEXT_KEYS:
            value = getattr(record, key, None)
            if value is not None:
                line[key] = str(value)
        if record.exc_info:
            line["exc"] = self.formatException(record.exc_info)
        return json.dumps(line)


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
