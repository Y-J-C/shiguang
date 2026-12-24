"""Persistent metadata-only access audit for authenticated MCP calls."""

from __future__ import annotations

import csv
from contextlib import closing
from datetime import UTC, datetime
from io import StringIO
import json
import re
import sqlite3
from time import time_ns
from uuid import uuid4

from ..storage.database import day_bounds

STATUSES = ("in_progress", "ok", "denied", "error", "cancelled", "interrupted")
FINAL_STATUSES = frozenset(STATUSES[1:])
FIELDS = (
    "request_id", "agent_id", "agent_name", "at_ms", "tool",
    "requested_start_ms", "requested_end_ms", "effective_start_ms", "effective_end_ms",
    "returned_items", "returned_lines", "returned_chars", "response_bytes",
    "status", "error_code", "duration_ms",
)
CSV_FIELDS = (
    "request_id", "agent_id", "agent_name", "at", "at_ms", "tool",
    "requested_start_ms", "requested_end_ms", "effective_start_ms", "effective_end_ms",
    "returned_items", "returned_lines", "returned_chars", "response_bytes",
    "status", "error_code", "duration_ms",
)
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:/+-]{1,128}$")
_SAFE_ERROR = re.compile(r"^[a-z0-9_]{1,64}$")


def _now_ms():
    return time_ns() // 1_000_000


def iso_time(at_ms):
    if at_ms is None:
        return None
    return datetime.fromtimestamp(at_ms / 1000, UTC).isoformat(timespec="milliseconds")


class AuditUnavailable(RuntimeError):
    """Raised when the persistent audit store cannot be written or updated."""


def _error_code(value):
    if value is None:
        return None
    if isinstance(value, str) and _SAFE_ERROR.fullmatch(value):
        return value
    return "error"


def _tool_name(value):
    if isinstance(value, str) and _SAFE_TOKEN.fullmatch(value):
        return value
    return "unknown"


def _agent_name(value):
    if value is None:
        return None
    return str(value).strip()[:128] or None


def _record(row):
    item = {field: row[field] for field in FIELDS}
    item["at"] = iso_time(item["at_ms"])
    return item


def measure_payload(value):
    """Count returned items and approved text without retaining any content."""

    items = 0
    lines = 0
    characters = 0
    seen_text = set()

    def add_text(text):
        nonlocal lines, characters
        if not isinstance(text, str) or not text:
            return
        marker = id(text)
        if marker in seen_text:
            return
        seen_text.add(marker)
        lines += max(1, len(text.splitlines()))
        characters += len(text)

    def visit(item, *, top=False):
        nonlocal items
        if isinstance(item, dict):
            for key, child in item.items():
                if key in {"text", "text_excerpt", "excerpt", "summary"}:
                    add_text(child)
                elif key in {"items", "segments", "latest_segments", "recent_anchors", "anchors"} \
                        and isinstance(child, list):
                    if top:
                        items = max(items, len(child))
                    for entry in child:
                        visit(entry)
                elif isinstance(child, (dict, list)):
                    visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value, top=True)
    if items == 0 and isinstance(value, dict):
        if value.get("record_id") is not None or value.get("text_excerpt") is not None:
            items = 1
        elif value.get("status") == "ok" and "summary" in value:
            items = 1
    return {"returned_items": items, "returned_lines": lines, "returned_chars": characters}


def _csv_cell(value):
    if value is None or value == "":
        return ""
    text = str(value)
    stripped = text.lstrip()
    if text[0] in "=+-@\t\r" or stripped.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def export_csv(records):
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(CSV_FIELDS)
    for record in records:
        writer.writerow([_csv_cell(record.get(field)) for field in CSV_FIELDS])
    return output.getvalue().encode("utf-8")


def export_json(records):
    return json.dumps(records, ensure_ascii=False, indent=2).encode("utf-8")


class AccessAudit:
    """SQLite-backed two-phase access audit."""

    def __init__(self, storage, *, clock=_now_ms):
        self.storage = storage
        self.clock = clock

    def start(
        self,
        *,
        agent_id=None,
        agent_name=None,
        tool,
        requested_start_ms=None,
        requested_end_ms=None,
        effective_start_ms=None,
        effective_end_ms=None,
        request_id=None,
        at_ms=None,
    ):
        request_id = request_id or uuid4().hex
        timestamp = int(self.clock() if at_ms is None else at_ms)
        try:
            with self.storage.write() as connection:
                connection.execute(
                    """INSERT INTO access_audit(
                           request_id, agent_id, agent_name, at_ms, tool,
                           requested_start_ms, requested_end_ms,
                           effective_start_ms, effective_end_ms, status
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'in_progress')""",
                    (
                        request_id,
                        agent_id if isinstance(agent_id, str) and len(agent_id) <= 128 else None,
                        _agent_name(agent_name),
                        timestamp,
                        _tool_name(tool),
                        requested_start_ms,
                        requested_end_ms,
                        effective_start_ms,
                        effective_end_ms,
                    ),
                )
        except (sqlite3.Error, OSError, TypeError, ValueError) as error:
            raise AuditUnavailable("audit_storage_unavailable") from error
        return request_id

    def finish(
        self,
        request_id,
        *,
        status,
        error_code=None,
        duration_ms=None,
        returned_items=0,
        returned_lines=0,
        returned_chars=0,
        response_bytes=0,
        effective_start_ms=None,
        effective_end_ms=None,
    ):
        if status not in FINAL_STATUSES:
            raise ValueError("Invalid audit status")
        values = (
            max(0, int(returned_items)),
            max(0, int(returned_lines)),
            max(0, int(returned_chars)),
            max(0, int(response_bytes)),
            status,
            _error_code(error_code),
            None if duration_ms is None else max(0, int(duration_ms)),
            effective_start_ms,
            effective_end_ms,
            request_id,
        )
        try:
            with self.storage.write() as connection:
                cursor = connection.execute(
                    """UPDATE access_audit
                       SET returned_items=?, returned_lines=?, returned_chars=?, response_bytes=?,
                           status=?, error_code=?, duration_ms=?,
                           effective_start_ms=COALESCE(?, effective_start_ms),
                           effective_end_ms=COALESCE(?, effective_end_ms)
                       WHERE request_id=? AND status='in_progress'""",
                    values,
                )
                if cursor.rowcount != 1:
                    raise AuditUnavailable("audit_record_missing")
        except AuditUnavailable:
            raise
        except (sqlite3.Error, OSError, TypeError, ValueError) as error:
            raise AuditUnavailable("audit_storage_unavailable") from error

    def mark_interrupted(self):
        try:
            with self.storage.write() as connection:
                return connection.execute(
                    """UPDATE access_audit
                       SET status='interrupted', error_code=COALESCE(error_code, 'engine_restarted')
                       WHERE status='in_progress'"""
                ).rowcount
        except (sqlite3.Error, OSError) as error:
            raise AuditUnavailable("audit_storage_unavailable") from error

    def select(
        self,
        *,
        agent_id=None,
        status=None,
        tool=None,
        date=None,
        start_ms=None,
        end_ms=None,
        timezone="UTC",
        limit=50,
        offset=0,
        newest_first=True,
    ):
        filters, parameters = [], []
        if agent_id:
            filters.append("agent_id = ?")
            parameters.append(agent_id)
        if status:
            if status not in STATUSES:
                raise ValueError("Invalid audit status")
            filters.append("status = ?")
            parameters.append(status)
        if tool:
            filters.append("tool = ?")
            parameters.append(tool)
        if date is not None:
            if start_ms is not None or end_ms is not None:
                raise ValueError("Specify either a date or time bounds")
            start_ms, end_ms = day_bounds(date, timezone or "UTC")
        if start_ms is not None:
            filters.append("at_ms >= ?")
            parameters.append(start_ms)
        if end_ms is not None:
            filters.append("at_ms < ?")
            parameters.append(end_ms)
        if start_ms is not None and end_ms is not None and start_ms >= end_ms:
            raise ValueError("Invalid audit time range")
        where = " WHERE " + " AND ".join(filters) if filters else ""
        order = "DESC" if newest_first else "ASC"
        query = f"SELECT * FROM access_audit{where} ORDER BY at_ms {order}, rowid {order}"
        query_parameters = list(parameters)
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            query_parameters.extend((int(limit), int(offset)))
        try:
            with closing(self.storage._connect(read=True)) as connection:
                rows = connection.execute(query, query_parameters).fetchall()
                total = connection.execute(
                    f"SELECT count(*) FROM access_audit{where}", parameters
                ).fetchone()[0]
        except (sqlite3.Error, OSError) as error:
            raise AuditUnavailable("audit_storage_unavailable") from error
        records = [_record(row) for row in rows]
        return records, total

    def query(self, filters=None):
        filters = dict(filters or {})
        limit = filters.pop("limit", 50)
        offset = filters.pop("offset", 0)
        limit = 50 if limit is None else int(limit)
        offset = max(0, int(offset))
        if not 1 <= limit <= 200:
            raise ValueError("Invalid audit limit")
        records, total = self.select(**filters, limit=limit, offset=offset)
        return {
            "items": records,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(records) < total,
        }

    def export(self, filters=None, *, format="json"):
        filters = dict(filters or {})
        filters.pop("limit", None)
        filters.pop("offset", None)
        if format not in {"json", "csv"}:
            raise ValueError("Invalid audit export format")
        records, _total = self.select(**filters, limit=None, offset=0)
        return records, (export_json(records) if format == "json" else export_csv(records))

    def recent_calls(self, limit=20):
        records, _total = self.select(limit=limit, offset=0, newest_first=False)
        for record in records:
            record.setdefault("at", iso_time(record["at_ms"]))
        return records
