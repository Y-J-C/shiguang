"""Time-interval based coverage summaries for a local calendar day."""

from contextlib import closing
from datetime import date as Date
from datetime import datetime, time, timedelta
import json
from time import time_ns
from zoneinfo import ZoneInfo

from .database import day_bounds

POINT_OBSERVATION_MS = 1_000


def _now_ms():
    return time_ns() // 1_000_000


def _local_zone(now_ms):
    return datetime.fromtimestamp(now_ms / 1000).astimezone().tzinfo


def _date_for_zone(date_text, timezone, now_ms):
    if date_text is not None:
        if not isinstance(date_text, str):
            raise ValueError("Invalid date")
        day = Date.fromisoformat(date_text)
    elif timezone is not None:
        if not isinstance(timezone, str) or not timezone:
            raise ValueError("Invalid timezone")
        day = datetime.fromtimestamp(now_ms / 1000, ZoneInfo(timezone)).date()
    else:
        zone = _local_zone(now_ms) or ZoneInfo("UTC")
        day = datetime.fromtimestamp(now_ms / 1000, zone).date()
    return day


def _window(date_text, timezone, now_ms):
    day = _date_for_zone(date_text, timezone, now_ms)
    if timezone is not None:
        if not isinstance(timezone, str) or not timezone:
            raise ValueError("Invalid timezone")
        zone = ZoneInfo(timezone)
        start_ms, next_ms = day_bounds(day.isoformat(), timezone)
        today = datetime.fromtimestamp(now_ms / 1000, zone).date()
    else:
        zone = _local_zone(now_ms) or ZoneInfo("UTC")
        start = datetime.combine(day, time.min, zone)
        end = datetime.combine(day + timedelta(days=1), time.min, zone)
        start_ms, next_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
        today = datetime.fromtimestamp(now_ms / 1000, zone).date()
    if day < today:
        high = next_ms
    elif day > today:
        high = start_ms
    else:
        high = max(start_ms, min(now_ms, next_ms))
    return day.isoformat(), start_ms, high


def _merge(intervals):
    merged = []
    for start, end in sorted((start, end) for start, end in intervals if end > start):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def _clip(intervals, low, high):
    return _merge(
        (max(low, start), min(high, end))
        for start, end in intervals
        if end > low and start < high
    )


def _subtract(intervals, cuts):
    cuts = _merge(cuts)
    result = []
    cut_index = 0
    for start, end in _merge(intervals):
        position = start
        while cut_index < len(cuts) and cuts[cut_index][1] <= position:
            cut_index += 1
        index = cut_index
        while index < len(cuts) and cuts[index][0] < end:
            cut_start, cut_end = cuts[index]
            if cut_start > position:
                result.append((position, min(cut_start, end)))
            position = max(position, cut_end)
            if position >= end:
                break
            index += 1
        if position < end:
            result.append((position, end))
        while cut_index < len(cuts) and cuts[cut_index][1] <= end:
            cut_index += 1
    return _merge(result)


def _length_ms(intervals):
    return sum(end - start for start, end in intervals)


def _observations(connection, low, high):
    foreground, unknown = [], []
    rows = connection.execute(
        """SELECT start_ms, end_ms, app_name FROM observations
           WHERE start_ms < ? AND (end_ms > ? OR start_ms >= ?)
           ORDER BY start_ms, id""",
        (high, low, max(0, low - POINT_OBSERVATION_MS)),
    )
    for row in rows:
        start = max(low, row["start_ms"])
        end_value = row["end_ms"]
        if end_value <= row["start_ms"]:
            end_value = row["start_ms"] + POINT_OBSERVATION_MS
        end = min(high, end_value)
        if start >= end:
            continue
        app = row["app_name"]
        if isinstance(app, str) and app.strip():
            foreground.append((start, end))
        else:
            unknown.append((start, end))
    return _merge(foreground), _merge(unknown)


def _pauses(connection, low, high):
    game, manual = [], []
    pending = None
    privacy_open = {}
    privacy = []

    def finish(end):
        nonlocal pending
        if pending is None:
            return
        _, start, reason = pending
        pending = None
        start = max(low, start)
        end = min(high, end)
        if start >= end:
            return
        (game if reason == "game" else manual).append((start, end))

    rows = connection.execute(
        """SELECT at_ms, kind, detail FROM events
           WHERE at_ms <= ? AND kind IN
                 ('capture_started','capture_paused','capture_resumed','capture_stopped')
           ORDER BY at_ms, id""",
        (high,),
    )
    for at_ms, kind, raw in rows:
        try:
            detail = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(detail, dict):
            continue
        session = detail.get("session")
        if kind == "capture_paused":
            reason = detail.get("reason")
            if reason in {"game", "manual"}:
                finish(at_ms)
                pending = (session, at_ms, reason)
        elif pending is not None and (
            kind == "capture_started"
            or session is None
            or session == pending[0]
        ):
            finish(at_ms)
    finish(high)
    privacy_rows = connection.execute(
        """SELECT at_ms, kind, detail FROM events
           WHERE at_ms <= ? AND kind IN ('privacy_protected','privacy_protected_end')
           ORDER BY at_ms, id""",
        (high,),
    )
    for at_ms, kind, raw in privacy_rows:
        try:
            detail = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(detail, dict):
            continue
        if detail.get("display") is not None:
            continue
        key = (detail.get("session"), detail.get("display"))
        start = detail.get("start_ms", at_ms)
        if kind == "privacy_protected":
            if isinstance(start, int):
                privacy_open[key] = start
            continue
        end = detail.get("end_ms")
        if isinstance(end, int) and isinstance(start, int):
            privacy.append((start, end))
            privacy_open.pop(key, None)
    for start in privacy_open.values():
        privacy.append((start, high))
    return _merge(game), _merge(manual), _merge(privacy)


def coverage_for_day(storage, *, date=None, timezone=None, now_ms=None):
    """Return interval coverage for one local calendar day.

    Foreground evidence takes precedence over anonymous secondary-screen
    observations, pauses take precedence over both, and all durations are
    computed from merged UTC millisecond intervals.
    """

    now_ms = _now_ms() if now_ms is None else now_ms
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("Invalid current time")
    day, low, high = _window(date, timezone, now_ms)
    elapsed_ms = max(0, high - low)
    if elapsed_ms == 0:
        return {
            "date": day,
            "timezone": timezone or "local",
            "elapsed_sec": 0,
            "foreground_sec": 0,
            "unknown_sec": 0,
            "paused_sec": 0,
            "paused_game_sec": 0,
            "paused_manual_sec": 0,
            "paused_privacy_sec": 0,
            "gap_sec": 0,
            "coverage_ratio": None,
            "recordable_coverage_ratio": None,
        }

    with closing(storage._connect(read=True)) as connection:
        foreground, unknown = _observations(connection, low, high)
        game_pauses, manual_pauses, privacy_pauses = _pauses(connection, low, high)

    game_pauses = _clip(game_pauses, low, high)
    manual_pauses = _clip(manual_pauses, low, high)
    privacy_pauses = _clip(privacy_pauses, low, high)
    all_pauses = _merge(game_pauses + manual_pauses + privacy_pauses)
    foreground = _subtract(_clip(foreground, low, high), all_pauses)
    unknown = _subtract(_clip(unknown, low, high), all_pauses + foreground)

    foreground_ms = _length_ms(foreground)
    unknown_ms = _length_ms(unknown)
    paused_ms = _length_ms(all_pauses)
    game_ms = _length_ms(game_pauses)
    manual_ms = _length_ms(manual_pauses)
    privacy_ms = _length_ms(privacy_pauses)
    gap_ms = max(0, elapsed_ms - foreground_ms - unknown_ms - paused_ms)

    elapsed_sec = elapsed_ms // 1000
    foreground_sec = foreground_ms // 1000
    unknown_sec = unknown_ms // 1000
    paused_sec = paused_ms // 1000
    gap_sec = elapsed_sec - foreground_sec - unknown_sec - paused_sec

    return {
        "date": day,
        "timezone": timezone or "local",
        "elapsed_sec": elapsed_sec,
        "foreground_sec": foreground_sec,
        "unknown_sec": unknown_sec,
        "paused_sec": paused_sec,
        "paused_game_sec": game_ms // 1000,
        "paused_manual_sec": manual_ms // 1000,
        "paused_privacy_sec": privacy_ms // 1000,
        "gap_sec": gap_sec,
        "coverage_ratio": foreground_sec / elapsed_sec if elapsed_sec > 0 else None,
        "recordable_coverage_ratio": (
            foreground_sec / (elapsed_sec - paused_sec)
            if elapsed_sec - paused_sec > 0 else None
        ),
    }
