"""Structured logging and secret redaction."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
import structlog

from app.core.config import LoggingSection
from app.core.logging import REDACTED, configure_logging, redact_secrets

KEYS = ["password", "token", "api_key", "authorization", "set-cookie"]


def run(event: dict[str, Any], keys: list[str] | None = None) -> dict[str, Any]:
    result = redact_secrets(KEYS if keys is None else keys)(None, "info", event)
    assert isinstance(result, Mapping)
    return dict(result)


def test_redacts_configured_keys() -> None:
    out = run({"event": "login", "password": "hunter2", "user": "alice"})
    assert out == {"event": "login", "password": REDACTED, "user": "alice"}


def test_match_is_case_insensitive_substring() -> None:
    out = run({"X-Api_Key": "k", "refresh_TOKEN_value": "t", "Authorization": "Bearer x", "ok": 1})
    assert out == {
        "X-Api_Key": REDACTED,
        "refresh_TOKEN_value": REDACTED,
        "Authorization": REDACTED,
        "ok": 1,
    }


def test_redacts_nested_mappings_and_sequences() -> None:
    out = run(
        {
            "event": "request",
            "headers": {"Authorization": "Bearer abc", "Accept": "json"},
            "attempts": [{"token": "t1"}, {"note": "fine"}],
            "deep": {"a": {"b": {"password": "p"}}},
            "pair": ({"api_key": "k"},),
        }
    )
    assert out["headers"] == {"Authorization": REDACTED, "Accept": "json"}
    assert out["attempts"] == [{"token": REDACTED}, {"note": "fine"}]
    assert out["deep"]["a"]["b"]["password"] == REDACTED
    assert out["pair"] == ({"api_key": REDACTED},)


def test_does_not_mutate_the_input() -> None:
    original = {"token": "t", "nested": {"password": "p"}}
    run(original)
    assert original == {"token": "t", "nested": {"password": "p"}}


def test_values_are_never_inspected_only_keys() -> None:
    assert run({"detail": "a password was mentioned"}) == {"detail": "a password was mentioned"}


def test_empty_key_list_redacts_nothing_and_blank_entries_are_ignored() -> None:
    assert run({"password": "x"}, keys=[]) == {"password": "x"}
    assert run({"password": "x"}, keys=[""]) == {"password": "x"}


def test_survives_self_referencing_structures() -> None:
    loop: dict[str, Any] = {"name": "x"}
    loop["self"] = loop
    run({"loop": loop})  # must terminate


@pytest.fixture
def isolated_logging() -> Iterator[io.StringIO]:
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    stream = io.StringIO()
    yield stream
    root.handlers[:], root.level = saved[0], saved[1]
    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()
    logging.getLogger("httpx").setLevel(logging.NOTSET)
    logging.getLogger("httpcore").setLevel(logging.NOTSET)


def section(**overrides: Any) -> LoggingSection:
    data: dict[str, Any] = {"level": "INFO", "format": "json", "redact_keys": KEYS}
    data.update(overrides)
    return LoggingSection(**data)


def lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_json_output_with_context_and_redaction(isolated_logging: io.StringIO) -> None:
    configure_logging(section(), stream=isolated_logging)
    structlog.contextvars.bind_contextvars(investigation_id="inv-1", collector="dns_records")

    structlog.get_logger("test").info(
        "collector_run", status="success", number_of_findings=3, api_key="sk-live-123"
    )

    (record,) = lines(isolated_logging)
    assert record["event"] == "collector_run"
    assert record["level"] == "info"
    assert record["investigation_id"] == "inv-1"
    assert record["collector"] == "dns_records"
    assert record["number_of_findings"] == 3
    assert record["api_key"] == REDACTED
    assert record["timestamp"].endswith("Z")
    assert "sk-live-123" not in isolated_logging.getvalue()


def test_level_filters_records(isolated_logging: io.StringIO) -> None:
    configure_logging(section(level="WARNING"), stream=isolated_logging)
    log = structlog.get_logger("test")

    log.info("hidden")
    log.warning("shown")

    assert [r["event"] for r in lines(isolated_logging)] == ["shown"]


def test_stdlib_loggers_share_format_and_redaction(isolated_logging: io.StringIO) -> None:
    configure_logging(section(), stream=isolated_logging)

    logging.getLogger("uvicorn.error").warning("started", extra={"password": "hunter2"})

    (record,) = lines(isolated_logging)
    assert record["event"] == "started"
    assert record["logger"] == "uvicorn.error"
    assert record["password"] == REDACTED


def test_http_client_libraries_are_quiet_even_at_debug(isolated_logging: io.StringIO) -> None:
    configure_logging(section(level="DEBUG"), stream=isolated_logging)

    logging.getLogger("httpx").info("HTTP Request: GET https://api.example.com/?key=SECRET")

    assert isolated_logging.getvalue() == ""


def test_exceptions_are_rendered(isolated_logging: io.StringIO) -> None:
    configure_logging(section(), stream=isolated_logging)
    log = structlog.get_logger("test")

    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("failed")

    (record,) = lines(isolated_logging)
    assert "ValueError: boom" in record["exception"]


def test_console_format_is_not_json(isolated_logging: io.StringIO) -> None:
    configure_logging(section(format="console"), stream=isolated_logging)

    structlog.get_logger("test").info("hello", token="abc")

    output = isolated_logging.getvalue()
    assert "hello" in output
    assert REDACTED in output
    assert "abc" not in output


def test_configure_is_idempotent(isolated_logging: io.StringIO) -> None:
    configure_logging(section(), stream=isolated_logging)
    configure_logging(section(), stream=isolated_logging)

    structlog.get_logger("test").info("once")

    assert len(lines(isolated_logging)) == 1
