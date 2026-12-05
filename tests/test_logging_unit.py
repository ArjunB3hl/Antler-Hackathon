"""Unit tests for app.logging_setup (stdlib only, no running stack needed).

Markers are random per test; assertions reduce to booleans so failure output
never needs to show them.
"""

from __future__ import annotations

import logging
import uuid

from app.logging_setup import DriverLogFilter, RedactFilter, SafeFormatter, access_line, safe_label


def marker() -> str:
    return "MARK" + uuid.uuid4().hex


def render(msg: str, *args, exc_info=None, **extra) -> str:
    record = logging.LogRecord("gatehouse.test", logging.ERROR, __file__, 1, msg, args, exc_info)
    for key, value in extra.items():
        setattr(record, key, value)
    RedactFilter().filter(record)
    return SafeFormatter().format(record)


def raise_and_capture(message: str):
    def inner():
        raise ValueError(message)

    try:
        try:
            inner()
        except ValueError as exc:
            raise RuntimeError(message) from exc
    except RuntimeError:
        import sys

        return sys.exc_info()


def test_exception_message_never_appears_and_output_is_one_line():
    secret = marker()
    line = render("request failed", exc_info=raise_and_capture(f"{secret}\nTraceback (most recent call last):"), error_id="abcd1234")
    leaked = secret in line
    assert not leaked
    assert "\n" not in line and "\r" not in line
    assert "exception=RuntimeError" in line
    assert "caused_by=ValueError" in line
    assert "error_id=abcd1234" in line
    assert "tests/test_logging_unit.py:" in line and ":raise_and_capture]" in line
    assert "Traceback" not in line


def test_cr_lf_and_escape_in_values_are_escaped():
    line = render("user said %s", "first\r\nFAKE 2026 INFO forged line\x1b[31m")
    assert "\n" not in line and "\r" not in line and "\x1b" not in line
    assert "\\x0d\\x0a" in line and "\\x1b" in line


def test_bearer_token_is_redacted():
    secret = marker()
    line = render("header was %s", f"Authorization: Bearer {secret}")
    leaked = secret in line
    assert not leaked
    assert "Bearer [REDACTED]" in line


def test_password_fragments_are_redacted():
    secrets = [marker() for _ in range(4)]
    line = render(
        "dsn host=db password=%s user=x; json {\"password\": \"%s\"}; form password:%s; quoted password='%s'",
        *secrets,
    )
    leaked = any(s in line for s in secrets)
    assert not leaked
    assert "\n" not in line


def test_access_line_shows_route_template_method_status_duration():
    line = access_line("GET", "/api/orgs/{org_id}", 200, 1.234)
    assert line == "GET /api/orgs/{org_id} 200 1.2ms"


def test_access_line_for_unmatched_route_uses_constant_label():
    from app.logging_setup import access_line as line_for

    assert line_for("POST", "<unmatched>", 404, 0.05) == "POST <unmatched> 404 0.1ms"


def test_access_line_allow_lists_method_and_escapes_label():
    line = access_line("BREW\n", "/x\né" + "a" * 500, None, 0.0)
    assert line.startswith("OTHER /x\\x0a\\u00e9")
    assert line.endswith(" - 0.0ms")
    assert "\n" not in line
    assert len(safe_label("/" + "a" * 500)) == 203  # 200 characters plus "..."


def test_formatted_access_line_is_one_line():
    line = render("%s", access_line("GET", "<unmatched>", 404, 0.1))
    assert line.endswith("gatehouse.test: GET <unmatched> 404 0.1ms")


class OperationalError(Exception):
    """Stands in for psycopg.OperationalError: only the type name matters."""


def render_driver(name: str, msg: str, *args, exc_info=None, level=logging.WARNING) -> str:
    record = logging.LogRecord(name, level, __file__, 1, msg, args, exc_info)
    for f in (DriverLogFilter(), DriverLogFilter(), RedactFilter()):  # twice: idempotent
        f.filter(record)
    return SafeFormatter().format(record)


def test_pool_record_is_replaced_by_fixed_message_with_exception_type():
    secret = marker()
    error = OperationalError(
        f'connection to server at "db" (172.18.0.2), port 5432 failed: user {secret} host=db dbname=gatehouse'
    )
    line = render_driver("psycopg.pool", "error connecting in %r: %s", "pool-1", error)
    leaked = any(t in line for t in (secret, "172.18", "host=", "dbname", "pool-1", '"db"'))
    assert not leaked
    assert line.endswith("psycopg.pool: database pool: connection attempt failed (OperationalError)")


def test_pool_record_with_connection_object_drops_its_repr():
    secret = marker()

    class Conn:
        def __repr__(self) -> str:
            return f"<AsyncConnection [IDLE] (host=db user={secret} database=gatehouse)>"

    line = render_driver("psycopg.pool", "discarding closed connection: %s", Conn())
    assert secret not in line and "host=" not in line
    assert line.endswith("psycopg.pool: database pool: discarding a connection")


def test_driver_record_with_exc_info_keeps_only_the_type():
    secret = marker()
    line = render_driver("psycopg", "something %s", secret, exc_info=raise_and_capture(secret))
    assert secret not in line
    assert "frames=" not in line and "Traceback" not in line
    assert line.endswith("psycopg: database driver: warning event (RuntimeError)")


def test_driver_child_logger_is_covered_and_other_loggers_are_untouched():
    secret = marker()
    line = render_driver("psycopg.pq.notice", "server said %s", secret)
    assert secret not in line
    assert "database driver: warning event" in line
    plain = render_driver("gatehouse.test", "kept %s", "value")
    assert plain.endswith("gatehouse.test: kept value")
