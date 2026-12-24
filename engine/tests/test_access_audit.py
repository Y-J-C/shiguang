from contextlib import closing
import csv
from datetime import UTC, datetime
from http.client import HTTPConnection
from io import StringIO
import json
from threading import Event, Thread

from PIL import Image

from shiguang_engine.api.server import LocalServer
from shiguang_engine.mcp.audit import AccessAudit, AuditUnavailable
from shiguang_engine.mcp.server import Service
from shiguang_engine.mcp.tools import Scope, Tools, iso
from shiguang_engine.mcp_config import StoragePolicy
from shiguang_engine.storage.database import Storage
from shiguang_engine.storage.retention import DAY_MS, RetentionManager


class Vault:
    def __init__(self):
        self.data = {}

    def get(self, service, account):
        return self.data.get((service, account))

    def set(self, service, account, value):
        self.data[(service, account)] = value

    def delete(self, service, account):
        self.data.pop((service, account), None)


BASE = int(datetime(2026, 12, 23, 4, 0, tzinfo=UTC).timestamp() * 1000)


def _service(tmp_path):
    store = Storage(tmp_path)
    store.add_session("synthetic", BASE - 60_000, "test", 1)
    store.record_frame(
        Image.new("RGB", (8, 8)), session="synthetic", display="fixture",
        start_ms=BASE - 2_000, end_ms=BASE - 1_000,
        app_name="Editor", window_title="Canary Query Window", status="done",
        ui_text="Canary secret UI text", text="Canary secret OCR text",
    )
    scope = Scope(
        "shiguang-synthetic-v1", hours=24, text=True, allow_titles=True,
        allow_uia=True, allow_ocr=True, allow_ocr_lines=False, allow_visual=False,
    )
    vault = Vault()
    service = Service(
        Tools(store, clock=lambda: BASE), lambda: scope,
        vault=vault, token_provider=lambda: vault.get("Shiguang.MCP", "default"),
    )
    agent = service.agents.create({
        "display_name": "Muse", "preset": "excerpts", "window_hours": 24,
    })
    service.set_enabled(True)
    grant = service.authenticate(agent["token"].encode())
    return service, store, agent, grant


def _call(service, grant, name, **arguments):
    return service.dispatch({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }, grant)["result"]


def _audit_rows(store):
    with closing(store._connect(read=True)) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM access_audit ORDER BY at_ms, rowid"
        )]


def test_authenticated_calls_write_unique_metadata_only_audit(tmp_path):
    service, store, agent, grant = _service(tmp_path)
    ok = _call(
        service, grant, "recent_context", minutes=30, max_segments=8, include_snippets=True,
    )
    assert ok["isError"] is False

    evidence = _call(
        service, grant, "evidence", record_id=1, source="ocr",
        query="Canary secret", max_chars=1000,
    )
    assert evidence["isError"] is False

    denied_agent = service.agents.create({"display_name": "Overview", "preset": "overview"})
    denied_grant = service.authenticate(denied_agent["token"].encode())
    denied = _call(service, denied_grant, "evidence", record_id=1)
    assert denied["isError"] is True

    error = _call(service, grant, "timeline", start=iso(BASE), end=iso(BASE))
    assert error["isError"] is True

    started = Event()
    release = Event()
    original_call = service.tools.call

    def blocking_call(name, args, scope, check):
        started.set()
        while not release.wait(0.01):
            check()
        return original_call(name, args, scope, check)

    service.tools.call = blocking_call
    cancelled_result = []

    def run_cancelled():
        try:
            cancelled_result.append(_call(service, grant, "data_range"))
        except PermissionError:
            cancelled_result.append({"isError": True})

    worker = Thread(target=run_cancelled, daemon=True)
    worker.start()
    assert started.wait(2)
    service.cancel_agent(agent["agent_id"])
    worker.join(3)
    service.tools.call = original_call
    assert cancelled_result and cancelled_result[0]["isError"] is True

    rows = _audit_rows(store)
    assert {row["status"] for row in rows} >= {"ok", "denied", "error", "cancelled"}
    assert len({row["request_id"] for row in rows}) == len(rows)
    assert all(row["agent_id"] == agent["agent_id"] or row["status"] == "denied" for row in rows)
    assert all(row["duration_ms"] is not None for row in rows)

    ok_rows = [row for row in rows if row["status"] == "ok"]
    assert any(row["returned_items"] >= 1 for row in ok_rows)
    assert any(row["returned_lines"] >= 1 and row["returned_chars"] > 0 for row in ok_rows)
    assert any(row["effective_start_ms"] is not None for row in ok_rows)

    serialized = json.dumps(rows, ensure_ascii=False)
    assert "Canary secret" not in serialized
    assert "Canary Query Window" not in serialized
    assert agent["token"] not in serialized
    assert '"query"' not in serialized and '"text"' not in serialized and '"token"' not in serialized

    restored = Service(Tools(Storage(tmp_path), clock=lambda: BASE), lambda: Scope(
        "shiguang-synthetic-v1", hours=24, text=True, allow_titles=True,
        allow_uia=True, allow_ocr=True,
    ))
    recent = restored.recent_calls()
    assert len(recent) == len(rows)
    assert recent[-1]["request_id"] == rows[-1]["request_id"]


def test_audit_failure_blocks_protected_tool_content(tmp_path):
    service, store, _agent, grant = _service(tmp_path)
    called = []
    original_call = service.tools.call
    service.tools.call = lambda *args, **kwargs: called.append(args[0])

    def fail_start(**_kwargs):
        raise AuditUnavailable("audit_storage_unavailable")

    service.audit.start = fail_start
    result = _call(service, grant, "data_range")
    assert result["isError"] is True
    assert "Audit storage unavailable" in result["content"][0]["text"]
    assert called == []
    service.tools.call = original_call

    vault = Vault()
    second = Service(
        Tools(store, clock=lambda: BASE), lambda: Scope(
            "shiguang-synthetic-v1", hours=24, text=True, allow_titles=True,
            allow_uia=True, allow_ocr=True,
        ),
        vault=vault, token_provider=lambda: vault.get("Shiguang.MCP", "default"),
    )
    agent = second.agents.create({"display_name": "Muse", "preset": "excerpts"})
    second.set_enabled(True)
    second_grant = second.authenticate(agent["token"].encode())

    second.audit.finish = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AuditUnavailable("audit_storage_unavailable")
    )
    result = _call(second, second_grant, "recent_context", minutes=30)
    assert result["isError"] is True
    assert "Audit storage unavailable" in result["content"][0]["text"]


def test_startup_marks_in_progress_audit_interrupted(tmp_path):
    store = Storage(tmp_path)
    audit = AccessAudit(store, clock=lambda: BASE)
    request_id = audit.start(agent_id="agent", agent_name="Muse", tool="timeline", at_ms=BASE)
    scope = Scope("shiguang-synthetic-v1", hours=24)
    Service(Tools(store), lambda: scope)
    with closing(store._connect(read=True)) as connection:
        row = connection.execute(
            "SELECT status, error_code FROM access_audit WHERE request_id=?", (request_id,)
        ).fetchone()
    assert row["status"] == "interrupted" and row["error_code"] == "engine_restarted"


def test_audit_retention_expires_after_ninety_days(tmp_path):
    store = Storage(tmp_path)
    audit = AccessAudit(store)
    now = BASE + 100 * DAY_MS
    old = audit.start(tool="timeline", at_ms=now - 91 * DAY_MS)
    recent = audit.start(tool="timeline", at_ms=now - 89 * DAY_MS)
    audit.finish(old, status="ok")
    audit.finish(recent, status="ok")
    manager = RetentionManager(
        store, policy=StoragePolicy(image_retention_days=7), clock=lambda: now,
    )
    result = manager.run(now_ms=now)
    assert result["expired_audit"] == 1
    with closing(store._connect(read=True)) as connection:
        remaining = [row[0] for row in connection.execute("SELECT request_id FROM access_audit")]
    assert remaining == [recent]


def _raw_request(port, token, path):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        headers = {"Authorization": "Bearer " + token} if token else {}
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()


def test_audit_filters_and_json_csv_export(tmp_path):
    store = Storage(tmp_path)
    audit = AccessAudit(store)
    records = [
        audit.start(agent_id="a", agent_name="Muse", tool="recent_context", at_ms=BASE - 3000),
        audit.start(agent_id="b", agent_name="Codex", tool="evidence", at_ms=BASE - 2000),
        audit.start(agent_id="a", agent_name='=SUM(1,1),"quoted"', tool="search", at_ms=BASE - 1000),
        audit.start(agent_id="a", agent_name="Muse", tool="timeline", at_ms=BASE),
    ]
    audit.finish(
        records[0], status="ok", returned_items=8, duration_ms=12,
        effective_start_ms=BASE - 7_200_000, effective_end_ms=BASE,
    )
    audit.finish(
        records[1], status="error", error_code="invalid_parameters",
        returned_lines=2, returned_chars=126, duration_ms=7,
    )
    audit.finish(records[2], status="denied", error_code="permission_denied")
    audit.finish(records[3], status="cancelled", error_code="cancelled")

    with LocalServer(store) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            status, _headers, body = _raw_request(
                server.server_port, None, "/v1/audit",
            )
            assert status == 401

            def get_json(path):
                code, _headers, payload = _raw_request(server.server_port, server.token, path)
                assert code == 200
                return json.loads(payload)

            filtered = get_json("/v1/audit?agent_id=a&status=denied&limit=10&offset=0")
            assert filtered["total"] == 1
            assert filtered["items"][0]["request_id"] == records[2]

            by_tool = get_json("/v1/audit?tool=evidence")
            assert by_tool["total"] == 1 and by_tool["items"][0]["returned_lines"] == 2

            by_date = get_json("/v1/audit?date=2026-12-23&timezone=UTC")
            assert by_date["total"] == 4

            paged = get_json("/v1/audit?agent_id=a&limit=1&offset=1")
            assert paged["total"] == 3 and len(paged["items"]) == 1 and paged["has_more"] is True

            code, headers, payload = _raw_request(
                server.server_port, server.token,
                "/v1/audit/export?format=json&status=ok",
            )
            assert code == 200
            assert headers["Content-Type"].startswith("application/json")
            exported = json.loads(payload)
            assert isinstance(exported, list) and len(exported) == 1
            assert exported[0]["request_id"] == records[0]
            assert "query" not in exported[0] and "text" not in exported[0]

            code, headers, payload = _raw_request(
                server.server_port, server.token, "/v1/audit/export?format=csv",
            )
            assert code == 200
            assert headers["Content-Type"].startswith("text/csv")
            rows = list(csv.reader(StringIO(payload.decode("utf-8"))))
            header = rows[0]
            assert "request_id" in header and "returned_chars" in header
            agent_column = header.index("agent_name")
            formula_row = next(row for row in rows[1:] if row[0] == records[2])
            assert formula_row[agent_column].startswith("'=")
            assert formula_row[agent_column] == '\'=SUM(1,1),"quoted"'
        finally:
            server.shutdown()
            worker.join()
