"""Structured logging (structlog) with secret redaction (ADR-013).

* JSON (or console) output; stdlib loggers (uvicorn, arq, sqlalchemy) go through the same chain.
* `redact_secrets` replaces the value of every key listed in `logging.redact_keys`
  (case-insensitive substring match, nested structures included) with "[REDACTED]".
* Context (`investigation_id`, `collector`, `target`) travels in contextvars.
* Never log HTTP bodies or headers: that is a rule for callers, enforced by review, because
  redaction by key name cannot recognise a secret embedded in free text.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, MutableMapping
from typing import Any, TextIO

import structlog
from structlog.types import Processor

from app.core.config import LoggingSection

REDACTED = "[REDACTED]"

#: Recursion guard for self-referencing structures.
_MAX_DEPTH = 10

#: Libraries whose INFO records include full URLs (query strings may carry credentials).
_QUIET_LOGGERS = ("httpx", "httpcore")


def redact_secrets(redact_keys: Iterable[str]) -> Processor:
    """Build a structlog processor that masks values whose key contains any of `redact_keys`."""
    needles = tuple(k.lower() for k in redact_keys if k)

    def is_secret(key: object) -> bool:
        return isinstance(key, str) and any(needle in key.lower() for needle in needles)

    def scrub(value: Any, depth: int) -> Any:
        if depth > _MAX_DEPTH:
            return value
        if isinstance(value, Mapping):
            return {k: REDACTED if is_secret(k) else scrub(v, depth + 1) for k, v in value.items()}
        if isinstance(value, list | tuple | set | frozenset):
            return type(value)(scrub(item, depth + 1) for item in value)
        return value

    def processor(
        logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
    ) -> MutableMapping[str, Any]:
        scrubbed: MutableMapping[str, Any] = scrub(event_dict, 0)
        return scrubbed

    return processor


def configure_logging(config: LoggingSection, stream: TextIO | None = None) -> None:
    """Configure structlog and the stdlib root logger. Idempotent; call once per process."""
    level = logging.getLevelNamesMapping()[config.level]
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact_secrets(config.redact_keys),
    ]
    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if config.format == "json"
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=False,
    )
    handler = logging.StreamHandler(stream)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=[structlog.stdlib.ExtraAdder(), *shared],
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.format_exc_info,
                renderer,
            ],
        )
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))
