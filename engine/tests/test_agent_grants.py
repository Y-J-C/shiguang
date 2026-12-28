from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
from threading import Event, Thread

import pytest
from PIL import Image

from shiguang_engine.api.server import LocalServer
from shiguang_engine.mcp.agents import LEGACY, SERVICE
from shiguang_engine.mcp.server import Service
from shiguang_engine.mcp.tools import HOUR_MS, Tools, Scope, iso
from shiguang_engine.mcp_config import McpConfig
from shiguang_engine.storage.database import Storage


class Vault:
    def __init__(self):
        self.data = {}
        self.offline = False

    def get(self, service, account):
        if self.offline:
            raise OSError
        return self.data.get((service, account))

    def set(self, service, account, value):
        if self.offline:
            raise OSError
        self.data[service, account] = value

    def delete(self, service, account):
        if self.offline:
            raise OSError
        self.data.pop((service, account), None)


def request(port, token, method, path, body=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
        conn.request(method, path, None if body is None else json.dumps(body),
                     {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"{}")


NOW = 200 * HOUR_MS
BOUNDS = {"start": iso(NOW - 60000), "end": iso(NOW)}
PATH = "/v1/mcp/agents"


@pytest.fixture
def setup(tmp_path):
    store = Storage(tmp_path)
    store.add_session("test", NOW - 60000, "test", 1)
    lines = [{"text": "Body" + str(n) + "x" * 245, "score": 1,
              "box": [[0, 0], [2, 0], [2, 2], [0, 2]]} for n in range(6)]
    for i in range(6):
        at = NOW - 60000 + i * 1000
        store.record_frame(Image.new("RGB", (8, 8)), session="test", display="fixture",
                           start_ms=at, end_ms=at + 500, app_name="Editor", window_title="Notes - Editor",
                           status="done", ui_text="PrivateUI" + "x" * 190,
                           text="\n".join(line["text"] for line in lines), result=json.dumps({"lines": lines}))
    vault = Vault()
    scope = Scope("shiguang-synthetic-v1", hours=6, text=True, allow_uia=False,
                  allow_ocr=False, allow_ocr_lines=False, allow_visual=False)
    service = Service(Tools(store, clock=lambda: NOW), lambda: scope, vault=vault,
                      token_provider=lambda: vault.get(SERVICE, "default"))
    with LocalServer(store, mcp=service, mcp_config=McpConfig(scope, vault_token=True),
                     service_config_path=tmp_path / "service-config.json") as api:
        worker = Thread(target=api.serve_forever, daemon=True)
        worker.start()

        def manage(method="GET", suffix="", payload=None, status=200):
            code, result = request(api.server_port, api.token, method, PATH + suffix, payload)
            assert code == status
            return result

        def rpc(token, name=None, status=200, **args):
            code, response = request(service.server.server_port, token, "POST", "/mcp", {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call" if name else "tools/list",
                "params": {"name": name, "arguments": args} if name else {},
            })
            assert code == status
            if code == 200:
                result = response["result"]
                if not name:
                    return {tool["name"] for tool in result["tools"]}
                if result["isError"]:
                    return None
                return json.loads(result["content"][0]["text"])

        try:
            code, result = request(api.server_port, api.token, "PUT", "/v1/mcp", {"enabled": True})
            assert code == 200 and "generated_token" not in result
            assert request(api.server_port, "invalid", "GET", PATH)[0] == 401
            manage.api = api
            yield service, vault, manage, rpc
        finally:
            api.shutdown()
            worker.join()


def test_parallel_scopes_search_and_budget(setup):
    service, vault, manage, rpc = setup
    a = manage("POST", "", {"display_name": "Muse"})
    b = manage("POST", "", {"display_name": "Codex", "window_hours": 168, "preset": "excerpts"})
    assert a["window_hours"] == 24 and a["preset"] == "titles"
    assert b["allow_ocr"] and not b["allow_visual"] and not b["allow_ocr_lines"]
    assert a["token"].startswith("sg1." + a["agent_id"] + ".")
    assert set(vault.data) == {(SERVICE, "agents/" + row["agent_id"]) for row in (a, b)}
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda row: rpc(row["token"], "search", query="Body", **BOUNDS), [a, b]))
    assert results[0]["items"] == [] and results[1]["items"]
    token = a["token"]
    assert rpc(token) == {"data_range", "timeline", "activity_summary", "recent_context", "search"}
    assert rpc(token, "search", query="Notes", **BOUNDS)["items"]
    assert not rpc(token, "search", query="PrivateUI", **BOUNDS)["items"]
    for name in ("recent_context", "activity_summary", "timeline"):
        data = rpc(token, name, **({} if name == "recent_context" else BOUNDS))
        assert "Notes" in str(data) and "Notes - Editor" not in str(data)
        assert "Body" not in str(data) and "PrivateUI" not in str(data)
    assert rpc(token, "recent_context", include_snippets=True) is None
    assert rpc(token, "evidence", record_id=1) is None
    assert rpc(token, "ocr_lines", record_id=1) is None
    token = b["token"]
    assert rpc(token, "timeline", start=iso(NOW - 25 * HOUR_MS), end=iso(NOW)) is None
    assert rpc(token, "timeline", start=iso(NOW - 48 * HOUR_MS), end=iso(NOW - 24 * HOUR_MS))
    assert "Body" not in str(rpc(token, "activity_summary", **BOUNDS))
    anchors = rpc(token, "recent_context", include_snippets=True)["recent_anchors"]
    assert sum(bool(a.get("excerpt")) for a in anchors) == 3
    evidence = rpc(token, "evidence", record_id=1, query="Body5", max_chars=2000)
    assert "Body1" not in rpc(token, "evidence", record_id=1, query="Body0")["text_excerpt"]
    assert not rpc(token, "evidence", record_id=1, query="missing")["privacy"]["excerpt_included"]
    assert "Body5" in evidence["text_excerpt"] and evidence["privacy"]["excerpt_included"]
    manage("PUT", "/" + b["agent_id"], {"allow_ocr_lines": True})
    page = rpc(token, "ocr_lines", record_id=1)
    assert len(page["items"]) == 3 and sum(len(r["text"]) for r in page["items"]) == 600
    assert page["next_cursor"] and page["privacy"] == {"excerpt_included": True, "redacted": False}
    assert all("token" not in row and row["last_used_ms"] for row in manage()["agents"])
    with closing(service.tools.storage._connect(read=True)) as db:
        saved = str([dict(row) for row in db.execute("SELECT * FROM agent_grants")])
    for row in (a, b):
        assert row["token"] not in saved + str(service.recent_calls())
        assert row["token"] not in (service.tools.storage.root / "service-config.json").read_text()


def test_cursor_rotation_and_revocation_during_call(setup):
    service, vault, manage, rpc = setup
    a, b = [manage("POST", "", {"display_name": name}) for name in ("A", "B")]
    path = "/" + a["agent_id"]
    token = a["token"]
    args = {**BOUNDS, "limit": 1}
    cursor = rpc(token, "timeline", **args)["next_cursor"]
    assert rpc(token, "timeline", cursor=cursor, **args)
    assert rpc(b["token"], "timeline", cursor=cursor, **args) is None
    updated = manage("PUT", path, {"window_hours": 168})
    assert updated["preset"] == "titles" and updated["revision"] == 2
    assert rpc(token, "timeline", cursor=cursor, **args) is None
    rotated = manage("POST", path + "/rotate", {})
    rpc(token, status=401)
    token = rotated["token"]
    manage("PUT", path, {"preset": "overview"})
    assert "Notes" not in str(rpc(token, "timeline", **BOUNDS))
    assert "search" not in rpc(token)
    manage("PUT", path, {"allow_visual": True})
    started, cancelled = Event(), Event()

    class Vision:
        def review(self, root, record, check):
            detach = check.attach(cancelled.set)
            started.set()
            try:
                assert cancelled.wait(4)
                return "withheld"
            finally:
                detach()

    service.tools.vision = Vision()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(rpc, token, "visual_review", 403, record_id=1)
        assert started.wait(3)
        assert rpc(b["token"], "data_range")
        revoked = manage("POST", path + "/revoke", {})
        assert cancelled.is_set() and revoked["status"] == "revoked"
        future.result()
    assert (SERVICE, "agents/" + a["agent_id"]) not in vault.data
    rpc(token, status=401)
    assert rpc(b["token"], "timeline", **args)


def test_legacy_tombstone_and_unavailable_vault(setup):
    service, vault, manage, rpc = setup
    old = "legacy-fixture"
    vault.set(SERVICE, "default", old)
    legacy, = manage()["agents"]
    assert legacy["agent_id"] == LEGACY and legacy["window_hours"] == 6
    assert not legacy["allow_ocr"] and not legacy["allow_uia"] and "evidence" not in rpc(old)
    current = manage("POST", "/" + LEGACY + "/rotate", {})["token"]
    rpc(old, status=401)
    assert rpc(current, "data_range")
    vault.offline = True
    rpc(current, status=403)
    manage("POST", "", {"display_name": "offline"}, 503)
    revoked = manage("POST", "/" + LEGACY + "/revoke", {})
    assert revoked["cleanup_pending"] and revoked["status"] == "revoked"
    vault.offline = False
    service.agents.migrate(service.authorization(), enabled=True)
    rpc(current, status=401)
    assert manage()["agents"][0]["status"] == "revoked"


def test_app_filter_and_limits(setup):
    _, _, manage, rpc = setup
    agent = manage("POST", "", {"allowed_apps": ["Browser"], "preset": "excerpts"})
    token = agent["token"]
    assert not rpc(token, "timeline", **BOUNDS)["items"]
    assert rpc(token, "evidence", record_id=1) is None
    path = "/" + agent["agent_id"]
    manage("PUT", path, {"allowed_apps": ["Editor"], "max_excerpt_chars": 50, "max_excerpt_lines": 1})
    assert len(rpc(token, "evidence", record_id=1)["text_excerpt"]) == 50
    manage("PUT", path, {"excluded_apps": ["Editor"]})
    assert not rpc(token, "search", query="Body", **BOUNDS)["items"]
    for invalid in ({"window_hours": True}, {"window_hours": 48}, {"max_excerpt_lines": 4},
                    {"allow_ocr": None}, {"preset": "titles", "allow_ocr": True}):
        manage("PUT", path, invalid, 400)


def test_legacy_edits_survive_upgrades_and_old_config_patches(setup):
    service, vault, manage, rpc = setup
    vault.set(SERVICE, "default", "old-fixture")
    manage()
    manage("PUT", "/" + LEGACY, {"preset": "overview", "allowed_apps": ["Editor"]})
    api = manage.api
    code, state = request(api.server_port, api.token, "PUT", "/v1/mcp", {"window_hours": 24})
    assert code == 200 and not state["config"]["allow_titles"]
    legacy, = manage()["agents"]
    assert legacy["allowed_apps"] == ["Editor"] and legacy["preset"] == "overview"
    assert "search" not in rpc("old-fixture")
    assert service.agents.legacy_scope().hours == 24


@pytest.mark.parametrize("version", [3, 4])
def test_additive_migration_and_restart(tmp_path, version):
    storage = Storage(tmp_path)
    storage.add_session("fixture", 1, "test", 1)
    with storage.write() as db:
        db.execute("DROP TABLE agent_grants")
        db.execute(f"PRAGMA user_version={version}")
    scope = Scope("shiguang-synthetic-v1", hours=24)
    vault = Vault()
    service = Service(Tools(Storage(tmp_path)), lambda: scope, vault=vault)
    agent = service.agents.create({})
    restored = Service(Tools(Storage(tmp_path)), lambda: scope, vault=vault)
    assert restored.agents.list()[0]["agent_id"] == agent["agent_id"]
    with closing(restored.tools.storage._connect(read=True)) as db:
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
    try:
        restored.set_enabled(True)
        assert restored.authenticate(agent["token"].encode()).agent_id == agent["agent_id"]
    finally:
        restored.close()


def test_full_unrestricted_preset_lifts_excerpt_and_privacy_caps(setup):
    service, _, manage, rpc = setup
    service.tools.storage.record_frame(
        Image.new("RGB", (8, 8)), session="test", display="fixture",
        start_ms=NOW - 5000, end_ms=NOW - 4500,
        app_name="1Password", window_title="Vault token=secret123",
        status="done", ui_text="ui token=secret123",
        text="line0 token=secret123\n" + "\n".join(f"extra{i} " + "z" * 180 for i in range(1, 8)),
        result=json.dumps({"lines": [
            {"text": f"line{i} token=secret123 " + "z" * 160, "score": 1,
             "box": [[0, 0], [2, 0], [2, 2], [0, 2]]} for i in range(8)
        ]}),
    )
    agent = manage("POST", "", {
        "display_name": "MuseFull", "preset": "full", "window_hours": 8760,
    })
    assert agent["preset"] == "full" and agent["unrestricted"] is True
    assert agent["allow_titles"] and agent["allow_uia"] and agent["allow_ocr"]
    assert agent["allow_ocr_lines"] and agent["allow_visual"]
    assert agent["redact_sensitive"] is False and agent["use_default_exclusions"] is False
    assert agent["window_hours"] == 8760
    assert agent["max_excerpt_lines"] == 2000 and agent["max_excerpt_chars"] == 50_000
    token = agent["token"]

    summary = rpc(token, "activity_summary", **BOUNDS)
    assert any(a["text_excerpt"] and "Body0" in a["text_excerpt"] for a in summary["anchors"])
    assert any(seg["foreground_app"] == "1Password" for seg in summary["segments"])

    ev = rpc(token, "evidence", record_id=1)
    assert ev["truncated"] is False
    assert "Body0" in ev["text_excerpt"] and "Body5" in ev["text_excerpt"]

    ev_query = rpc(token, "evidence", record_id=1, query="Body0")
    assert "Body1" in ev_query["text_excerpt"]

    ev_vault = rpc(token, "evidence", record_id=7)
    assert "token=secret123" in ev_vault["text_excerpt"] and ev_vault["redacted"] is False

    lines = rpc(token, "ocr_lines", record_id=1)
    assert len(lines["items"]) == 6 and lines["next_cursor"] is None

    downgraded = manage("PUT", "/" + agent["agent_id"], {"preset": "excerpts"})
    assert downgraded["preset"] == "excerpts" and downgraded["unrestricted"] is False
    assert downgraded["redact_sensitive"] is True and downgraded["use_default_exclusions"] is True
    assert downgraded["max_excerpt_lines"] == 3 and downgraded["max_excerpt_chars"] == 600


def test_get_image_requires_visual_permission_and_returns_mcp_image_content(setup):
    from base64 import b64decode
    from io import BytesIO

    service, _, manage, rpc = setup
    restricted = manage("POST", "", {"display_name": "TextOnly", "preset": "excerpts"})
    assert "get_image" not in rpc(restricted["token"])
    assert rpc(restricted["token"], "data_range")["images_enabled"] is False
    assert rpc(restricted["token"], "get_image", record_id=1) is None

    full = manage("POST", "", {"display_name": "MuseVisual", "preset": "full"})
    assert "get_image" in rpc(full["token"])
    assert rpc(full["token"], "data_range")["images_enabled"] is True

    code, response = request(service.server.server_port, full["token"], "POST", "/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_image", "arguments": {"record_id": 1, "max_edge": 640, "quality": 80}},
    })
    assert code == 200
    result = response["result"]
    assert result["isError"] is False and len(result["content"]) == 2
    meta = json.loads(result["content"][0]["text"])
    img_block = result["content"][1]
    assert meta["status"] == "ok" and meta["record_id"] == 1 and meta["mime_type"] == "image/jpeg"
    assert img_block["type"] == "image" and img_block["mimeType"] == "image/jpeg"
    decoded = Image.open(BytesIO(b64decode(img_block["data"])))
    assert decoded.size == (8, 8)
    assert img_block["data"] not in json.dumps(service.recent_calls())

    imageless = service.tools.storage.record_frame(
        None, session="test", display="fixture", start_ms=NOW - 2000, end_ms=NOW - 1500,
        app_name="Editor", window_title="NoImage", capture_level="usage", status="skipped",
    )
    missing = rpc(full["token"], "get_image", record_id=imageless)
    assert missing["status"] == "no_image" and missing["record_id"] == imageless


def test_grant_secret_redaction_and_legacy_target_order():
    from shiguang_engine.credentials import WindowsVault
    from shiguang_engine.mcp.policy import redact_text

    assert WindowsVault._targets(SERVICE, "agents/example") == ("Shiguang.MCP/agents/example",)
    assert WindowsVault._targets(SERVICE, "default") == (SERVICE, "default@" + SERVICE, SERVICE + "/default")
    synthetic = "sg1." + "a" * 32 + "." + "b" * 43
    assert redact_text(synthetic) == ("[密钥]", True)
