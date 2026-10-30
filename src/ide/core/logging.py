"""Structured logging that redacts sensitive values."""

import json
import logging
from datetime import UTC, datetime

from ide.core.correlation import current_request_id, current_request_path
from ide.core.security import redact_sensitive_text

_HANDLER_FLAG = "_ide_json_handler"
_ORIGINAL_HANDLE: object | None = None


class SensitiveDataFilter(logging.Filter):
    """Redact secrets on a log record before any handler formats it."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_sensitive_text(record.msg)
        if record.args:
            record.args = _redact_args(record.args)
        if record.exc_info:
            formatted = logging.Formatter().formatException(record.exc_info)
            record.exc_text = redact_sensitive_text(formatted)
        return True


class JsonFormatter(logging.Formatter):
    """Emit one JSON object per log line."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        payload: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": message if isinstance(message, str) else str(message),
            "request_id": current_request_id(),
            "path": current_request_path(),
        }
        if record.exc_text:
            payload["exception"] = record.exc_text
        elif record.exc_info:
            payload["exception"] = redact_sensitive_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str) -> None:
    """Attach a redacting JSON handler to the root logger once.

    Redaction is installed on ``Logger.handle`` because logger filters are not
    inherited by child loggers, and foreign handlers would otherwise format the
    original record.
    """
    _install_redaction()
    root = logging.getLogger()
    root.setLevel(level)
    if not any(getattr(handler, _HANDLER_FLAG, False) for handler in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        setattr(handler, _HANDLER_FLAG, True)
        root.addHandler(handler)
    logging.getLogger("sqlalchemy").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _install_redaction() -> None:
    global _ORIGINAL_HANDLE
    if _ORIGINAL_HANDLE is not None:
        return
    original = logging.Logger.handle
    redactor = SensitiveDataFilter()

    def handle(self: logging.Logger, record: logging.LogRecord) -> None:
        if not getattr(record, "_ide_redacted", False):
            redactor.filter(record)
            record._ide_redacted = True
        original(self, record)

    logging.Logger.handle = handle  # type: ignore[method-assign]
    _ORIGINAL_HANDLE = original


def _redact_args(args: object) -> object:
    if isinstance(args, tuple):
        return tuple(_redact_value(item) for item in args)
    if isinstance(args, dict):
        return {key: _redact_value(value) for key, value in args.items()}
    return args


def _redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value
