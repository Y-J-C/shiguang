from http.client import HTTPConnection
import json
from threading import Thread

from shiguang_engine.api.server import LocalServer
from shiguang_engine.storage.coverage import coverage_for_day
from shiguang_engine.storage.database import Storage

HOUR_MS = 3_600_000


def _seed(store, observations=(), events=()):
    store.add_session("s1", 0, "synthetic", 1)
    with store.write() as connection:
        for index, (start, end, app_name, display) in enumerate(observations, 1):
            connection.execute(
                """INSERT INTO observations(
                       session, display, image, start_ms, end_ms, width, height,
                       app_name, window_title, status, text
                   ) VALUES ('s1', ?, ?, ?, ?, 20, 15, ?, 'Synthetic', 'skipped', '')""",
                (display, f"image-{index}", start, end, app_name),
            )
    for at_ms, kind, detail in events:
        store.add_event(at_ms, kind, json.dumps(detail))


def test_coverage_partitions_overlapping_displays_foreground_and_pauses(tmp_path):
    store = Storage(tmp_path)
    _seed(
        store,
        observations=[
            (0, 2 * HOUR_MS, "Editor", "display-1"),
            (HOUR_MS, 2 * HOUR_MS, "Browser", "display-2"),
            (2.5 * HOUR_MS, 3 * HOUR_MS, "Editor", "display-1"),
            (1.5 * HOUR_MS, 4 * HOUR_MS, None, "display-2"),
        ],
        events=[
            (2 * HOUR_MS, "capture_paused", {"session": "s1", "reason": "game"}),
            (2.5 * HOUR_MS, "capture_resumed", {"session": "s1"}),
            (3 * HOUR_MS, "capture_paused", {"session": "s1", "reason": "manual"}),
            (3.5 * HOUR_MS, "capture_resumed", {"session": "s1"}),
        ],
    )
    result = coverage_for_day(store, date="1970-01-01", timezone="UTC", now_ms=2_000_000_000_000)
    assert result["date"] == "1970-01-01" and result["timezone"] == "UTC"
    assert result["elapsed_sec"] == 86_400
    assert result["foreground_sec"] == 9_000
    assert result["unknown_sec"] == 1_800
    assert result["paused_sec"] == 3_600
    assert result["paused_game_sec"] == 1_800
    assert result["paused_manual_sec"] == 1_800
    assert result["gap_sec"] == 72_000
    assert (
        result["foreground_sec"]
        + result["unknown_sec"]
        + result["paused_sec"]
        + result["gap_sec"]
    ) == result["elapsed_sec"]
    assert result["coverage_ratio"] == 9_000 / 86_400
    assert result["recordable_coverage_ratio"] == 9_000 / (86_400 - 3_600)


def test_single_frame_observation_does_not_expand_into_unbounded_activity(tmp_path):
    store = Storage(tmp_path)
    _seed(
        store,
        observations=[
            (HOUR_MS, HOUR_MS, "Editor", "display-1"),
            (2 * HOUR_MS, 2 * HOUR_MS, "Editor", "display-1"),
        ],
    )
    result = coverage_for_day(store, date="1970-01-01", timezone="UTC")
    assert result["foreground_sec"] == 2
    assert result["gap_sec"] == 86_398


def test_empty_or_future_day_has_zero_elapsed_and_null_ratios(tmp_path):
    store = Storage(tmp_path)
    result = coverage_for_day(store, date="2999-01-01", timezone="UTC", now_ms=2_000_000_000_000)
    assert result["elapsed_sec"] == 0
    assert result["foreground_sec"] == 0
    assert result["unknown_sec"] == 0
    assert result["paused_sec"] == 0
    assert result["gap_sec"] == 0
    assert result["coverage_ratio"] is None
    assert result["recordable_coverage_ratio"] is None


def test_coverage_api_returns_and_validates_day_summary(tmp_path):
    store = Storage(tmp_path)
    _seed(store, observations=[(0, HOUR_MS, "Editor", "display-1")])
    with LocalServer(store) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {"Authorization": f"Bearer {server.token}"}
            try:
                connection.request(
                    "GET", "/v1/capture/coverage?date=1970-01-01&timezone=UTC", headers=headers,
                )
                response = connection.getresponse()
                payload = json.loads(response.read())
                assert response.status == 200
                assert payload["foreground_sec"] == 3_600
                assert (
                    payload["foreground_sec"]
                    + payload["unknown_sec"]
                    + payload["paused_sec"]
                    + payload["gap_sec"]
                ) == payload["elapsed_sec"]
                for path in (
                    "/v1/capture/coverage",
                    "/v1/coverage/today?date=1970-01-01&timezone=UTC",
                    "/v1/coverage/day?date=1970-01-01&timezone=UTC",
                ):
                    connection.request("GET", path, headers=headers)
                    response = connection.getresponse()
                    response.read()
                    assert response.status == 200
                for path in (
                    "/v1/capture/coverage?date=bad&timezone=UTC",
                    "/v1/capture/coverage?date=1970-01-01&timezone=Not/AZone",
                    "/v1/capture/coverage?date=1970-01-01&extra=1",
                ):
                    connection.request("GET", path, headers=headers)
                    response = connection.getresponse()
                    response.read()
                    assert response.status == 400
            finally:
                connection.close()
        finally:
            server.shutdown()
            thread.join()
