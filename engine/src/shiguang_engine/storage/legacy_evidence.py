import json
from pathlib import PurePosixPath

from ..contracts import Segment

REPORT = "migration-v1.json"


def records(content):
    for line in content.splitlines():
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(record, dict):
            yield record


def session_associations(relative, content, sessions):
    parts = PurePosixPath(relative.replace("\\", "/")).parts
    directory_sessions = {
        parts[index + 1] for index, part in enumerate(parts[:-2])
        if part.lower() == "images" and parts[index + 1] in sessions
    }
    explicit = {record["session"] for record in records(content) if isinstance(record.get("session"), str)}
    return sorted(explicit or directory_sessions)


def interval_evidence(files, events):
    evidence = []
    for identifier, kind, detail in events:
        if isinstance(kind, str) and isinstance(detail, str) and kind.lower() in {"foreground", "foreground_interval", "gap"}:
            for record in records(detail.encode("utf-8")):
                evidence.append((f"event:{identifier}", kind.lower(), record))
    for relative, content in files.items():
        name = PurePosixPath(relative).name.lower()
        for index, record in enumerate(records(content), start=1):
            kind = record.get("kind", record.get("state"))
            if kind == "gap" or (name in {"foreground-events.jsonl", "context-samples.jsonl"}
                                 and kind in (None, "foreground", "foreground_interval")):
                evidence.append((f"{relative}:{index}", kind, record))
    segments = []
    for identifier, kind, record in evidence:
        start, end = record.get("start_ms"), record.get("end_ms")
        if type(start) is not int or type(end) is not int or end <= start:
            continue
        app = record.get("app_name")
        title = record.get("window_title")
        foreground = kind != "gap" and isinstance(app, str) and bool(app)
        segments.append(Segment(identifier, start, end, app if foreground else None,
                                title if foreground and isinstance(title, str) else None,
                                "foreground" if foreground else "unknown"))
    return sorted(segments, key=lambda segment: (segment.start_ms, segment.end_ms, segment.id))


def project_intervals(segments, start_ms, end_ms):
    if start_ms >= end_ms:
        raise ValueError("Timeline requires a nonempty bounded interval")
    changes = {start_ms: ([], []), end_ms: ([], [])}
    for segment in segments:
        start, end = max(start_ms, segment.start_ms), min(end_ms, segment.end_ms)
        if start < end:
            changes.setdefault(start, ([], []))[0].append(segment)
            changes.setdefault(end, ([], []))[1].append(segment)
    boundaries = sorted(changes)
    active = {}
    result = []
    for start, end in zip(boundaries, boundaries[1:]):
        opening, closing = changes[start]
        for segment in closing:
            active.pop(segment.id, None)
        for segment in opening:
            active[segment.id] = segment
        apps = {segment.app_name for segment in active.values()}
        titles = {segment.window_title for segment in active.values() if segment.window_title is not None}
        app = next(iter(apps)) if len(apps) == 1 else None
        title = next(iter(titles)) if app and len(titles) == 1 else None
        state = "foreground" if app else "unknown"
        if result and (result[-1].app_name, result[-1].window_title) == (app, title):
            previous = result[-1]
            result[-1] = Segment(previous.id, previous.start_ms, end, app, title, state)
        else:
            result.append(Segment(f"legacy:{start}", start, end, app, title, state))
    return result
