"""Deterministic synthetic activity scenarios for read-only MCP tools."""

import json
from pathlib import Path

from shiguang_engine.storage.database import Storage
from shiguang_engine.storage.legacy_evidence import REPORT

SCENARIOS = {
    "FX-LOCAL": [(0, 2000, "Editor", "Draft", "done"), (2000, 5000, "Browser", "Review", "pending")],
    "FX-MIXED": [(1000, 6000, "Editor", "Draft", "done"), (6000, 7000, None, None, "failed")],
    "FX-DEGRADED": [(500, 1500, None, None, "failed"), (2500, 3500, "Editor", None, "pending")],
    "FX-EDGE": [(999, 1999, "Editor", None, "done"), (2000, 3001, "Browser", None, "done")],
    "FX-LEGACY-ONLY": [],
}


def activity_store(root, scenario):
    store = Storage(root)
    store.add_session("synthetic", 0, "synthetic", 1)
    with store.write() as connection:
        connection.executemany(
            """INSERT INTO observations(session, display, image, start_ms, end_ms, width, height,
                                        app_name, window_title, status, text)
               VALUES ('synthetic', 'synthetic', ?, ?, ?, 20, 15, ?, ?, ?, ?)""",
            [(str(index), start, end, app, title, status, "甲" * 321 if status == "done" else "")
             for index, (start, end, app, title, status) in enumerate(SCENARIOS[scenario], 1)],
        )
    if scenario in ("FX-MIXED", "FX-LEGACY-ONLY"):
        report = Path(root) / REPORT
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps({
            "timeline_bounds": [0, 4000],
            "timeline_evidence": [{"id": "legacy-a", "start_ms": 0, "end_ms": 4000,
                                   "app_name": "Legacy", "window_title": "Imported", "state": "foreground"}],
        }), encoding="utf-8")
    return store
