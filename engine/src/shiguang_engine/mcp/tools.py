from base64 import b64encode, urlsafe_b64decode, urlsafe_b64encode
from bisect import bisect_right
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import hmac
from hashlib import sha256
from heapq import heappush, heappushpop
from io import BytesIO
import json
import math
from secrets import token_bytes
import sqlite3
from time import time_ns

from PIL import Image

from .policy import is_excluded, redact_record_fields, redact_text
from .vision import VisionFailure
from .exposure import ExposureBudget, short_title
from ..storage.crypto import MediaCryptoError
from ..storage.media import Media


@dataclass(frozen=True)
class ToolImageContent:
    meta: dict
    mime_type: str
    data: str

HOUR_MS = 3_600_000
DATASETS = {"shiguang-local-capture-v1", "shiguang-synthetic-v1"}
SOURCE = "full_screen_ocr"
MAX_OCR_HITS = 500
MAX_TIMELINE_GAPS = 25
MAX_INTERVAL_FRAMES = 20


def _sample_frames(frames):
    if len(frames) <= MAX_INTERVAL_FRAMES:
        return frames
    slots = MAX_INTERVAL_FRAMES - 2
    interior = list(enumerate(frames[1:-1], start=1))
    preferred = [item for item in interior if item[1]["ocr_status"] == "done"]
    if len(preferred) < slots:
        candidates = [item for item in interior if item[1]["ocr_status"] != "done"]
        slots -= len(preferred)
    else:
        candidates, preferred = preferred, []
    selected = [candidates[(2 * index + 1) * len(candidates) // (2 * slots)] for index in range(slots)]
    return [frames[0], *(frame for _, frame in sorted(preferred + selected)), frames[-1]]


def iso(value):
    return None if value is None else datetime.fromtimestamp(value / 1000, UTC).isoformat(timespec="milliseconds")


def _timestamp(value):
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("Expected a timestamp with UTC offset")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Expected a timestamp with UTC offset")
    delta = parsed - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000


@dataclass(frozen=True)
class Scope:
    dataset: str
    fixed: tuple[int, int] | None = None
    hours: float | None = None
    text: bool = False
    allow_titles: bool | None = None
    allow_uia: bool | None = None
    allow_ocr: bool | None = None
    allow_ocr_lines: bool | None = None
    allow_visual: bool = False
    max_excerpt_chars: int = 800
    excluded_apps: tuple[str, ...] = ()
    excluded_title_keywords: tuple[str, ...] = ()
    redacted_keywords: tuple[str, ...] = ()
    use_default_exclusions: bool = True
    redact_sensitive: bool = True

    allowed_apps: tuple[str, ...] = ()
    max_excerpt_lines: int = 3
    unrestricted: bool = False

    @property
    def budget(self):
        if self.unrestricted:
            return ExposureBudget(
                max(self.max_excerpt_lines, 500),
                max(self.max_excerpt_chars, 50_000),
                max_title_chars=512,
                max_summary_chars=200_000,
            )
        return ExposureBudget(self.max_excerpt_lines, min(600, self.max_excerpt_chars))

    def __post_init__(self):
        if self.dataset not in DATASETS or (self.fixed is None) == (self.hours is None):
            raise ValueError("Select a dataset and a single time window")
        if self.fixed is not None and not 0 <= self.fixed[0] < self.fixed[1]:
            raise ValueError("Invalid static window")
        if self.hours is not None and not 1 / 60 <= self.hours <= 24 * 365:
            raise ValueError("Invalid sliding window")
        if type(self.max_excerpt_chars) is not int or not 1 <= self.max_excerpt_chars <= 100_000:
            raise ValueError("Invalid excerpt limit")
        if type(self.max_excerpt_lines) is not int or not 1 <= self.max_excerpt_lines <= 2_000:
            raise ValueError("Invalid excerpt line limit")
        for name in ("allow_titles", "allow_uia", "allow_ocr", "allow_ocr_lines", "allow_visual"):
            value = getattr(self, name)
            if value is not None and type(value) is not bool:
                raise ValueError("Invalid permission flag")
        for name in ("excluded_apps", "excluded_title_keywords", "redacted_keywords"):
            value = getattr(self, name)
            if not isinstance(value, tuple) or any(not isinstance(item, str) for item in value):
                raise ValueError("Invalid privacy exclusion list")
        for name in ("use_default_exclusions", "redact_sensitive", "unrestricted"):
            if type(getattr(self, name)) is not bool:
                raise ValueError("Invalid privacy flag")

    @property
    def effective_allow_titles(self) -> bool:
        return self.text if self.allow_titles is None else self.allow_titles

    @property
    def effective_allow_uia(self) -> bool:
        return self.text if self.allow_uia is None else self.allow_uia

    @property
    def effective_allow_ocr(self) -> bool:
        return self.text if self.allow_ocr is None else self.allow_ocr

    @property
    def effective_allow_ocr_lines(self) -> bool:
        return self.effective_allow_ocr if self.allow_ocr_lines is None else self.allow_ocr_lines

    def permissions(self) -> dict:
        return {
            "titles": self.effective_allow_titles,
            "uia": self.effective_allow_uia,
            "ocr": self.effective_allow_ocr,
            "ocr_lines": self.effective_allow_ocr_lines,
            "visual": self.allow_visual,
        }

    def bounds(self, now):
        return self.fixed if self.fixed is not None else (now - int(self.hours * HOUR_MS), now)

    def query(self, now, start, end):
        low, high = _timestamp(start), _timestamp(end)
        first, last = self.bounds(now)
        if not low < high <= last or high - low > 24 * HOUR_MS:
            raise ValueError("Query must end inside the window and span at most 24 hours")
        if self.hours is not None:
            low = max(first, low)
        if not first <= low < high:
            raise ValueError("Query is outside the authorized window")
        return low, high


def _lines(record):
    if record.status != "done":
        return []
    result = []
    for order, line in enumerate(json.loads(record.result).get("lines", []), 1):
        text, box = line["text"], line["box"]
        confidence = line.get("confidence", line.get("score"))
        if (
            not isinstance(text, str) or len(box) != 4
            or any(len(point) != 2 or not all(math.isfinite(coord) for coord in point) for point in box)
            or not math.isfinite(confidence)
        ):
            raise ValueError("Invalid stored OCR data")
        result.append({"line_order": order, "text": text, "box": box, "confidence": confidence})
    return result


def _region(region, width, height):
    if region is None:
        return None
    unit = region.get("unit", "pixels")
    if unit not in ("pixels", "normalized") or region.keys() - {"left", "top", "right", "bottom", "unit"}:
        raise ValueError("Invalid OCR region")
    left, top, right, bottom = (region[key] for key in ("left", "top", "right", "bottom"))
    if not all(type(value) in (float, int) for value in (left, top, right, bottom)):
        raise ValueError("Invalid OCR region")
    if unit == "normalized":
        left, right, top, bottom = left * width, right * width, top * height, bottom * height
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        raise ValueError("Invalid OCR region")
    return left, top, right, bottom


def _overlaps(box, bounds):
    xs, ys = zip(*box)
    left, top, right, bottom = bounds
    return max(xs) > left and min(xs) < right and max(ys) > top and min(ys) < bottom


def _display_summary(intervals):
    counts = {}
    for interval in intervals:
        for frame in interval.frames:
            display = frame["display"]
            item = counts.setdefault(display, {
                "display": display, "label": f"屏幕 {display}", "frames": 0, "frame_only": 0,
            })
            item["frames"] += 1
            item["frame_only"] += int(frame["frame_only"])
    return list(counts.values())


def _partition(intervals, low, high):
    result = []
    for interval in sorted(intervals, key=lambda item: (item.start, item.end, item.identifier)):
        previous = result[-1] if result else None
        start = max(low, interval.start, previous.end if previous else low)
        end = min(high, interval.end)
        if start >= end:
            continue
        frames = [frame for frame in interval.frames if start <= _timestamp(frame["at"]) < end]
        if previous and previous.end == start and previous.display == interval.display and (previous.app, previous.title) == (interval.app, interval.title):
            previous.end = end
            previous.frames.extend(frames)
        else:
            result.append(_Interval(interval.identifier, start, end, interval.app, interval.title, interval.display))
            result[-1].frames.extend(frames)
    return result


def _anchor_score(frame, start, end):
    distance = abs(2 * _timestamp(frame["at"]) - start - end)
    closeness = max(0, 1000 - distance * 1000 // (end - start))
    return {"done": 2, "pending": 1}.get(frame["ocr_status"], 0) * 1000 + closeness


class Tools:
    def __init__(self, storage, *, vision=None, clock=lambda: time_ns() // 1_000_000 + 1,
                 personal_terms=()):
        self.storage = storage
        self.vision = vision
        self.clock = clock
        self.cursor_key = token_bytes(32)
        self.personal_terms = tuple(dict.fromkeys(
            term.strip() for term in (personal_terms or ())
            if isinstance(term, str) and term.strip()
        ))

    def _keywords(self, scope):
        return (*tuple(scope.redacted_keywords or ()), *self.personal_terms)

    def call(self, name, args, scope, check):
        check()
        operations = {
            "data_range": self.data_range, "timeline": self.timeline, "search": self.search,
            "evidence": self.evidence, "ocr_lines": self.ocr_lines, "visual_review": self.visual_review,
            "get_image": self.get_image,
            "activity_summary": self.activity_summary, "recent_context": self.recent_context,
        }
        if name not in operations:
            raise ValueError("Unknown tool")
        if name == "recent_context" and args.get("include_snippets") is True and not (
                scope.effective_allow_ocr or scope.effective_allow_uia):
            raise PermissionError
        result = operations[name](scope, check, **args)
        budget = getattr(getattr(check, "grant", None), "budget", scope.budget)
        if isinstance(result, ToolImageContent):
            meta = dict(result.meta)
            budget.apply(name, meta)
            check()
            return ToolImageContent(
                meta={"schema_version": 1, "dataset": scope.dataset, "dataset_label_source": "operator", **meta},
                mime_type=result.mime_type,
                data=result.data,
            )
        budget.apply(name, result)
        if hasattr(check, "grant") and not any(scope.permissions().values()):
            result.pop("recent_anchors", None)
            result.pop("anchors", None)
            for item in result.get("items", []):
                item.pop("frame_evidence", None)
                item.pop("foreground_evidence", None)
        check()
        return {"schema_version": 1, "dataset": scope.dataset, "dataset_label_source": "operator", **result}

    def _page(self, rows, key, limit, cursor, check, budget=None, *, max_limit=25):
        if type(limit) is not int or not 1 <= limit <= max_limit or not isinstance(cursor, str) or len(cursor) > 128:
            raise ValueError("Invalid pagination")
        grant = getattr(check, "grant", None)
        identity = (getattr(grant, "agent_id", None), getattr(grant, "revision", None))
        digest = sha256(json.dumps([identity, key, limit], sort_keys=True).encode())
        for row in rows:
            digest.update(json.dumps(row, sort_keys=True).encode())
        state = digest.digest()
        offset = 0
        if cursor:
            try:
                raw = urlsafe_b64decode(cursor.encode("ascii") + b"=" * (-len(cursor) % 4))
                offset = int.from_bytes(raw[:8], "big")
                valid = hmac.compare_digest(raw[8:], hmac.digest(self.cursor_key, raw[:8] + state, "sha256"))
                if not valid or not 0 < offset < len(rows):
                    raise ValueError
            except ValueError:
                raise ValueError("Invalid or stale cursor") from None
        following = offset + limit
        if budget:
            remaining = budget.max_excerpt_chars
            following = offset
            for row in rows[offset:offset + min(limit, budget.max_excerpt_lines)]:
                if remaining <= 0:
                    break
                remaining -= len(row["text"])
                following += 1
        token = None
        if following < len(rows):
            index = following.to_bytes(8, "big")
            token = urlsafe_b64encode(index + hmac.digest(self.cursor_key, index + state, "sha256")).decode().rstrip("=")
        return {"items": rows[offset:following], "next_cursor": token}

    def data_range(self, scope, check):
        low, high = scope.bounds(self.clock())
        first = last = None
        try:
            with closing(self.storage._connect(read=True)) as connection:
                rows = connection.execute(
                    "SELECT id, start_ms, app_name, window_title FROM observations "
                    "WHERE start_ms >= ? AND start_ms < ? ORDER BY start_ms, id",
                    (low, high),
                ).fetchall()
            visible = [row for row in rows if not is_excluded(row, scope)]
            if visible:
                first, last = visible[0]["start_ms"], visible[-1]["start_ms"]
            status = "ok" if first is not None else "no_observations"
        except sqlite3.Error:
            status = "database_unavailable"
        return {"window_mode": "static" if scope.fixed is not None else "sliding",
                "window_start": iso(low), "window_end": iso(high), "window_hours": scope.hours,
                "max_query_hours": 24, "text_enabled": scope.text, "images_enabled": bool(scope.allow_visual),
                "first_frame_at": iso(first), "last_frame_at": iso(last),
                "latest_observed_at": iso(last), "permissions": scope.permissions(), "status": status}

    def _record(self, scope, identifier):
        if type(identifier) is not int or not 0 < identifier < 2**63:
            raise ValueError("Invalid record ID")
        record = self.storage.get_observation(identifier)
        low, high = scope.bounds(self.clock())
        if not record or not low <= record.start_ms < high or is_excluded(record, scope):
            raise ValueError("Record unavailable in the authorized window")
        return record

    def _pauses(self, low, high, scope, check):
        # A pause may begin before the grant. Only report its intersection.
        policy = replace(scope, use_default_exclusions=True)
        result = []
        pending = None
        privacy_open = {}
        privacy_intervals = []

        def finish(end, active=False):
            nonlocal pending
            if pending is None:
                return
            _, start, reason, app = pending
            pending = None
            start = max(low, start)
            end = min(high, end)
            if start >= end:
                return
            if not isinstance(app, str) or is_excluded({"app_name": app}, policy):
                app = None
            result.append({"start": iso(start), "end": iso(end), "duration_sec": (end - start) // 1000,
                           "reason": reason, "app": app, "active": active})

        with closing(self.storage._connect(read=True)) as connection:
            rows = connection.execute(
                "SELECT at_ms, kind, detail FROM events WHERE at_ms <= ? AND kind IN "
                "('capture_started','capture_paused','capture_resumed','capture_stopped',"
                "'privacy_protected','privacy_protected_end') ORDER BY at_ms, id",
                (high,),
            )
            for index, (at, kind, raw) in enumerate(rows):
                if index % 256 == 0:
                    check()
                try:
                    detail = json.loads(raw)
                except (ValueError, TypeError, RecursionError):
                    continue
                if not isinstance(detail, dict):
                    continue
                session = detail.get("session")
                if kind == "privacy_protected":
                    if detail.get("display") is not None:
                        continue
                    start = detail.get("start_ms", at)
                    if isinstance(start, int):
                        privacy_open[(session, detail.get("display"))] = start
                    continue
                elif kind == "privacy_protected_end":
                    if detail.get("display") is not None:
                        continue
                    start = detail.get("start_ms", at)
                    end = detail.get("end_ms", at)
                    privacy_open.pop((session, detail.get("display")), None)
                    if isinstance(start, int) and isinstance(end, int):
                        privacy_intervals.append((start, end, False))
                    continue
                elif kind == "capture_paused":
                    reason = detail.get("reason")
                    if reason in ("manual", "game", "privacy"):
                        finish(at)
                        pending = session, at, reason, detail.get("app")
                elif pending and (kind == "capture_started" or session == pending[0]):
                    finish(at)
                    pending = None
        finish(high, active=True)
        for start in privacy_open.values():
            if isinstance(start, int):
                privacy_intervals.append((start, high, True))
        for start, end, active in privacy_intervals:
            start = max(low, start)
            end = min(high, end)
            if start >= end:
                continue
            result.append({"start": iso(start), "end": iso(end),
                           "duration_sec": (end - start) // 1000,
                           "reason": "privacy", "app": None, "active": active})
        result.sort(key=lambda item: (item["start"], item["end"], item["reason"]))
        return result

    def _intervals(self, low, high, check, scope, *, query=None):
        def title_for(value, app):
            if not scope.effective_allow_titles:
                return None
            value, _ = redact_text(value, self._keywords(scope), redact_sensitive=scope.redact_sensitive)
            return short_title(value, app, scope.budget.max_title_chars)

        legacy, legacy_ids = self.storage.legacy_timeline(low, high)
        legacy_rows = [_Interval(segment.id, segment.start_ms, segment.end_ms, segment.app_name,
                                 title_for(segment.window_title, segment.app_name)) for segment in legacy
                        if not is_excluded(segment, scope)]
        legacy_starts = [item.start for item in legacy_rows]
        modern, ocr_hits = [], []
        ocr_count = 0
        with self.storage.scoped_observations(low, high, query=query, permissions=scope.permissions()) as frames:
            for index, frame in enumerate(frames):
                if index % 256 == 0:
                    check()
                if is_excluded(frame, scope):
                    continue
                identifier, at = frame["id"], frame["start_ms"]
                if identifier in legacy_ids:
                    index = bisect_right(legacy_starts, at) - 1
                    interval = legacy_rows[index] if index >= 0 and at < legacy_rows[index].end else None
                else:
                    start, end = max(low, at), min(high, frame["end_ms"])
                    app, title = frame["app_name"], frame["window_title"]
                    title = title_for(title, app)
                    interval = modern[-1] if modern else None
                    if (interval is None or interval.end < start
                            or (interval.app, interval.title, interval.display) != (app, title, frame["display"])):
                        interval = _Interval(str(identifier), start, end, app, title, frame["display"])
                        modern.append(interval)
                    else:
                        interval.end = max(interval.end, end)
                if at < low:
                    continue
                if interval is not None:
                    interval.frames.append({"id": identifier, "at": iso(at), "ocr_status": frame["status"],
                                            "display": frame["display"], "frame_only": not frame["app_name"],
                                            "source": SOURCE})
                    if query is not None:
                        interval.add_text_hit(frame, scope, query)
                if (query is not None and frame["status"] == "done" and frame["hit_text"]
                        and scope.effective_allow_ocr):
                    ocr_count += 1
                    if len(ocr_hits) < MAX_OCR_HITS:
                        heappush(ocr_hits, (identifier, at, frame["display"], not frame["app_name"]))
                    else:
                        heappushpop(ocr_hits, (identifier, at, frame["display"], not frame["app_name"]))
        intervals = sorted([*modern, *legacy_rows], key=lambda item: (item.start, item.identifier))
        return intervals, sorted(ocr_hits, reverse=True), ocr_count > MAX_OCR_HITS

    @staticmethod
    def _coverage(intervals, low, high):
        gaps = []
        covered = low
        unknown = False
        for interval in intervals:
            unknown |= not interval.app
            if interval.start > covered:
                gaps.append({"start": iso(covered), "end": iso(interval.start), "reason": "no_observed_interval"})
            covered = max(covered, interval.end)
        if covered < high:
            gaps.append({"start": iso(covered), "end": iso(high), "reason": "no_observed_interval"})
        state = ("none" if not intervals else "partial") if gaps or unknown else "full"
        return state, gaps

    @staticmethod
    def _coverage_seconds(low, high, foreground, gaps):
        gap_seconds = sum(_timestamp(gap["end"]) - _timestamp(gap["start"]) for gap in gaps) // 1000
        foreground_seconds = foreground // 1000
        return {
            "foreground_seconds": foreground_seconds,
            "gap_seconds": gap_seconds,
            "unknown_seconds": (high - low) // 1000 - gap_seconds - foreground_seconds,
        }

    def coverage_seconds(self, low, high, scope=None):
        if scope is None:
            scope = Scope(DATASET, fixed=(max(0, low), max(low + 1, high)))
        raw, _, _ = self._intervals(low, high, lambda: None, scope)
        intervals = _partition(raw, low, high)
        _, gaps = self._coverage(intervals, low, high)
        foreground = sum(item.end - item.start for item in intervals if item.app)
        return self._coverage_seconds(low, high, foreground, gaps)

    def activity_summary(self, scope, check, *, start, end, max_segments=12, max_anchors=8):
        if type(max_segments) is not int or not 1 <= max_segments <= 25:
            raise ValueError("Invalid segment limit")
        if type(max_anchors) is not int or not 1 <= max_anchors <= 20:
            raise ValueError("Invalid anchor limit")
        low, high = scope.query(self.clock(), start, end)
        raw, _, _ = self._intervals(low, high, check, scope)
        intervals = _partition(raw, low, high)
        state, gaps = self._coverage(intervals, low, high)
        unknown = []
        apps = {}
        for interval in intervals:
            if interval.app:
                duration, count = apps.get(interval.app, (0, 0))
                apps[interval.app] = duration + interval.end - interval.start, count + 1
            else:
                unknown.append({"start": iso(interval.start), "end": iso(interval.end)})
        foreground = sum(duration for duration, _ in apps.values())
        applications = [
            {"app": app, "seconds": duration // 1000, "share": duration / foreground, "interval_count": count}
            for app, (duration, count) in sorted(apps.items(), key=lambda item: (-item[1][0], item[0]))[:8]
        ]
        selected = sorted(intervals, key=lambda item: (item.start - item.end, item.start, item.identifier))[:max_segments]
        anchors = []
        segments = []
        for index, interval in enumerate(sorted(selected, key=lambda item: (item.start, item.identifier)), 1):
            segment_id = f"s{index}"
            title, _ = redact_text(
                interval.title, self._keywords(scope), redact_sensitive=scope.redact_sensitive,
            )
            segments.append({**interval.fields(), "segment_id": segment_id,
                             "seconds": (interval.end - interval.start) // 1000,
                             "title": title if scope.effective_allow_titles else None})
            if interval.frames and len(anchors) < max_anchors:
                frame = min(interval.frames, key=lambda frame: (
                    -_anchor_score(frame, interval.start, interval.end), frame["at"], frame["id"],
                ))
                anchors.append({**frame, "anchor_id": f"a{len(anchors) + 1}", "segment_id": segment_id})
        check()
        fetch_excerpts = scope.effective_allow_ocr and (scope.unrestricted or not hasattr(check, "grant"))
        excerpt_limit = (
            min(2000, scope.budget.max_excerpt_chars)
            if scope.unrestricted else min(320, scope.max_excerpt_chars)
        )
        excerpts = self.storage.observation_excerpts(
            (anchor["id"] for anchor in anchors if anchor["ocr_status"] == "done"),
            length=excerpt_limit,
        ) if fetch_excerpts else {}
        for anchor in anchors:
            length, text = excerpts.get(anchor["id"], (None, None))
            if text is not None:
                text, _ = redact_text(
                    text, self._keywords(scope), redact_sensitive=scope.redact_sensitive,
                )
            anchor.update(text_length=length, text_excerpt=text, text_truncated=length is not None and length > excerpt_limit)
        window = (high - low) // 1000
        coverage_seconds = self._coverage_seconds(low, high, foreground, gaps)
        covered = window - coverage_seconds["gap_seconds"]
        return {
            "effective_start": iso(low), "effective_end": iso(high), "database_verified": True,
            "no_data_reason": None if intervals else "no_observations",
            "coverage": {"state": state, "window_seconds": window, "covered_seconds": covered,
                         **coverage_seconds,
                         "unknown_ranges": unknown[:max_segments], "total_unknown_ranges": len(unknown),
                         "unknown_ranges_truncated": len(unknown) > max_segments},
            "gaps": gaps[:max_segments], "total_gaps": len(gaps), "gaps_truncated": len(gaps) > max_segments,
            "pause_intervals": self._pauses(low, high, scope, check), "displays": _display_summary(raw),
            "applications": applications, "total_applications": len(apps), "applications_truncated": len(apps) > 8,
            "segments": segments, "anchors": anchors,
            "selection": {"max_segments": max_segments, "max_anchors": max_anchors,
                          "total_segments": len(intervals), "segments_truncated": len(intervals) > max_segments,
                          "anchors_truncated": sum(bool(item.frames) for item in selected) > max_anchors},
        }

    def timeline(self, scope, check, *, start, end, limit=10, cursor=""):
        low, high = scope.query(self.clock(), start, end)
        intervals, _, _ = self._intervals(low, high, check, scope)
        rows = [interval.timeline(scope.effective_allow_titles, self._keywords(scope), scope.redact_sensitive)
                for interval in intervals]
        coverage, gaps = self._coverage(intervals, low, high)
        limits = {}
        if len(gaps) > MAX_TIMELINE_GAPS:
            limits.update(gaps_truncated=True, total_gaps=len(gaps))
            gaps = sorted(gaps, key=lambda gap: _timestamp(gap["start"]) - _timestamp(gap["end"]))
            gaps = sorted(gaps[:MAX_TIMELINE_GAPS], key=lambda gap: gap["start"])
        for row in rows:
            frames = row["frame_evidence"]
            if len(frames) > MAX_INTERVAL_FRAMES:
                row["frame_evidence"] = _sample_frames(frames)
                limits["frame_evidence_truncated"] = True
        return {"pause_intervals": self._pauses(low, high, scope, check),
                "coverage": coverage, "gaps": gaps, "effective_start": iso(low), "effective_end": iso(high),
                "coverage_limits": limits, "no_data_reason": None if rows else "no_observations",
                "database_verified": True,
                **self._page(rows, ["timeline", start, end, low, high, scope.dataset, scope.permissions()],
                             limit, cursor, check)}

    def search(self, scope, check, *, query, start, end, limit=10, cursor=""):
        if not (scope.effective_allow_titles or scope.effective_allow_uia or scope.effective_allow_ocr):
            raise PermissionError
        if not isinstance(query, str) or not 1 <= len(query) <= 100 or not query.strip():
            raise ValueError("Search requires 1 to 100 characters")
        low, high = scope.query(self.clock(), start, end)
        intervals, frames, truncated = self._intervals(low, high, check, scope, query=query.strip())
        needle = query.strip().casefold()
        rows = []
        limits = {"frame_hit_limit": truncated}
        for interval in intervals:
            interval_row_start = len(rows)
            match = interval.fields()
            if needle in (interval.app or "").casefold():
                rows.append({**match, "match": "app", "frame_ids": [frame["id"] for frame in interval.frames]})
            for source, identifiers in interval.text_hits.items():
                rows.append({**match, "match": source, "frame_ids": identifiers})
            by_id = {frame["id"]: frame for frame in interval.frames}
            for row in rows[interval_row_start:]:
                identifiers = row["frame_ids"]
                if len(identifiers) > MAX_INTERVAL_FRAMES:
                    row["frame_ids"] = [frame["id"] for frame in _sample_frames([by_id[item] for item in identifiers])]
                    limits["frame_ids_truncated"] = True
        for identifier, timestamp, display, frame_only in frames:
            at = iso(timestamp)
            rows.append({"interval_id": None, "start": at, "end": at, "state": "frame_only",
                         "display": display, "frame_only": frame_only,
                         "foreground_app": None, "match": "frame_text", "frame_ids": [identifier]})
        rows.sort(key=lambda row: (row["start"], row["interval_id"] or "", row["frame_ids"]))
        coverage, _ = self._coverage(intervals, low, high)
        return {"coverage": coverage, "effective_start": iso(low), "effective_end": iso(high),
                "coverage_limits": limits, "text_search_status": "ok",
                **self._page(rows, ["search", query, start, end, low, high, scope.dataset, scope.permissions()],
                             limit, cursor, check)}

    def evidence(self, scope, check, *, record_id, source="ocr", query=None, max_chars=None):
        if source not in ("ocr", "uia", "auto"):
            raise ValueError("Invalid evidence source")
        if query is not None and (not isinstance(query, str) or not 1 <= len(query) <= 100 or not query.strip()):
            raise ValueError("Evidence query must be 1 to 100 characters")
        if max_chars is not None and (type(max_chars) is not int or not 100 <= max_chars <= 50_000):
            raise ValueError("Evidence max_chars must be 100 to 50000")
        record = self._record(scope, record_id)
        ocr_available = scope.effective_allow_ocr and record.status == "done"
        uia_available = scope.effective_allow_uia and bool(record.ui_text)
        ocr_text = record.text if ocr_available else None
        uia_text = record.ui_text if uia_available else None
        chosen = None
        if source == "ocr":
            if query is not None and not scope.effective_allow_ocr:
                raise PermissionError
            chosen = "ocr" if ocr_text is not None else None
        elif source == "uia":
            if not scope.effective_allow_uia:
                raise PermissionError
            chosen = "uia" if uia_text is not None else None
        else:
            if not (scope.effective_allow_ocr or scope.effective_allow_uia):
                raise PermissionError
            if query is not None:
                needle = query.casefold()
                if ocr_text is not None and needle in ocr_text.casefold():
                    chosen = "ocr"
                elif uia_text is not None and needle in uia_text.casefold():
                    chosen = "uia"
            if chosen is None:
                if ocr_text is not None:
                    chosen = "ocr"
                elif uia_text is not None:
                    chosen = "uia"
        raw_text = ocr_text if chosen == "ocr" else uia_text if chosen == "uia" else None
        original_text = raw_text
        if raw_text is not None:
            raw_text, _ = redact_text(
                raw_text, self._keywords(scope), redact_sensitive=scope.redact_sensitive,
            )
        redacted = raw_text is not None and raw_text != original_text
        if raw_text and query is not None and hasattr(check, "grant") and not scope.unrestricted:
            needle = query.casefold()
            raw_text = "\n".join(line for line in raw_text.splitlines() if needle in line.casefold())
        legacy_default = query is None and max_chars is None and source == "ocr" and not scope.unrestricted
        default_chars = scope.budget.max_excerpt_chars if scope.unrestricted else scope.max_excerpt_chars
        limit = min(320 if legacy_default else max_chars or default_chars, scope.budget.max_excerpt_chars)
        matched = None
        excerpt = raw_text
        truncated_before = False
        truncated_after = False
        if raw_text is not None:
            start_index = 0
            if query is not None:
                position = raw_text.casefold().find(query.casefold())
                matched = position >= 0
                if matched:
                    if hasattr(check, "grant") and not scope.unrestricted:
                        start_index = max(raw_text.rfind("\n", 0, position) + 1, position - limit // 3)
                    elif len(raw_text) <= limit:
                        start_index = 0
                    else:
                        start_index = max(0, position - limit // 3)
                        if start_index + limit > len(raw_text):
                            start_index = max(0, len(raw_text) - limit)
                else:
                    start_index = 0
            end_index = min(len(raw_text), start_index + limit)
            excerpt = raw_text[start_index:end_index]
            truncated_before = start_index > 0
            truncated_after = end_index < len(raw_text)
        truncated = truncated_before or truncated_after
        return {
            "record_id": record_id, "at": iso(record.start_ms), "ocr_status": record.status,
            "display": record.display, "frame_only": not record.app_name,
            "source": SOURCE, "width": record.width, "height": record.height,
            "text_length": len(raw_text) if raw_text is not None else None,
            "text_excerpt": excerpt,
            "line_count": len(_lines(record)) if ocr_available else None,
            "truncated": truncated, "text_enabled": scope.effective_allow_ocr,
            "continuation": "Use ocr_lines for stored lines." if truncated and scope.effective_allow_ocr_lines else None,
            "excerpt_source": chosen, "has_uia": bool(record.ui_text), "has_ocr": record.status == "done",
            "matched": matched, "truncated_before": truncated_before, "truncated_after": truncated_after,
            "redacted": redacted,
        }

    def ocr_lines(self, scope, check, *, record_id, region=None, limit=None, cursor=""):
        if not scope.effective_allow_ocr_lines:
            raise PermissionError
        effective_limit = (200 if scope.unrestricted else 10) if limit is None else limit
        record = self._record(scope, record_id)
        bounds = _region(region, record.width, record.height)
        lines = []
        for line in _lines(record):
            if bounds is not None and not _overlaps(line["box"], bounds):
                continue
            redacted_text, redacted = redact_text(
                line["text"], self._keywords(scope), redact_sensitive=scope.redact_sensitive,
            )
            lines.append({**line, "text": redacted_text, "redacted": redacted})
        return {"record_id": record_id, "source": SOURCE, "ocr_status": record.status,
                "width": record.width, "height": record.height, "matching_line_count": len(lines),
                **self._page(lines, ["ocr_lines", record_id, bounds, scope.dataset, scope.permissions()],
                             effective_limit, cursor, check, scope.budget, max_limit=200)}

    def visual_review(self, scope, check, *, record_id):
        if not scope.allow_visual:
            raise PermissionError
        record = self._record(scope, record_id)
        result = {"record_id": record_id, "at": iso(record.start_ms)}
        if self.vision is None:
            return {**result, "status": "unconfigured", "reason": "Vision is not configured"}

        def guard():
            check()
            self._record(scope, record_id)

        try:
            guard.attach = getattr(check, "attach", None)
            summary = self.vision.review(self.storage.root, record, guard)
        except VisionFailure as error:
            return {**result, "status": error.status, "reason": str(error)}
        summary, redacted = redact_text(
            summary, self._keywords(scope), redact_sensitive=scope.redact_sensitive,
        )
        return {**result, "status": "ok", "summary": summary, "redacted": redacted}

    def get_image(self, scope, check, *, record_id, max_edge=1600, quality=82):
        if not scope.allow_visual:
            raise PermissionError
        if type(max_edge) is not int or not 320 <= max_edge <= 3840:
            raise ValueError("max_edge must be 320 to 3840")
        if type(quality) is not int or not 40 <= quality <= 95:
            raise ValueError("quality must be 40 to 95")
        record = self._record(scope, record_id)
        title = None
        if scope.effective_allow_titles and record.window_title is not None:
            title, _ = redact_text(
                record.window_title, self._keywords(scope), redact_sensitive=scope.redact_sensitive,
            )
        meta = {
            "record_id": record_id,
            "at": iso(record.start_ms),
            "display": record.display,
            "app": record.app_name,
            "window_title": title,
            "width": record.width,
            "height": record.height,
            "media_state": getattr(record, "media_state", None),
        }
        if not record.image:
            return {**meta, "status": "no_image", "reason": "Observation has no saved image"}
        check()
        try:
            _mime, body = Media(self.storage.root).original(record.image)
            with Image.open(BytesIO(body)) as opened:
                image = opened.convert("RGB")
                if max(image.size) > max_edge:
                    image.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                buffer = BytesIO()
                image.save(buffer, "JPEG", quality=quality)
                encoded_width, encoded_height = image.size
            raw = buffer.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError, MediaCryptoError):
            return {**meta, "status": "no_image", "reason": "Screenshot image is unavailable"}
        check()
        return ToolImageContent(
            meta={
                **meta,
                "status": "ok",
                "mime_type": "image/jpeg",
                "encoded_width": encoded_width,
                "encoded_height": encoded_height,
                "bytes": len(raw),
            },
            mime_type="image/jpeg",
            data=b64encode(raw).decode("ascii"),
        )

    def recent_context(self, scope, check, *, minutes=30, max_segments=8, include_snippets=False):
        if type(minutes) is not int or not 5 <= minutes <= 180:
            raise ValueError("minutes must be 5 to 180")
        if type(max_segments) is not int or not 1 <= max_segments <= 20:
            raise ValueError("max_segments must be 1 to 20")
        if type(include_snippets) is not bool:
            raise ValueError("include_snippets must be boolean")
        now = self.clock()
        authorized_low, authorized_high = scope.bounds(now)
        requested_low = now - minutes * 60_000
        low, high = max(authorized_low, requested_low), min(authorized_high, now)
        if low >= high:
            raise ValueError("Recent window is outside the authorized window")
        raw, _, _ = self._intervals(low, high, check, scope)
        intervals = _partition(raw, low, high)
        state, gaps = self._coverage(intervals, low, high)
        apps = {}
        for interval in intervals:
            if interval.app:
                duration, count = apps.get(interval.app, (0, 0))
                apps[interval.app] = duration + interval.end - interval.start, count + 1
        foreground = sum(duration for duration, _ in apps.values())
        applications = [
            {"app": app, "seconds": duration // 1000, "share": duration / foreground, "interval_count": count}
            for app, (duration, count) in sorted(apps.items(), key=lambda item: (-item[1][0], item[0]))[:8]
        ]
        chosen = sorted(
            sorted(intervals, key=lambda item: (item.end, item.start, item.identifier), reverse=True)[:max_segments],
            key=lambda item: (item.start, item.identifier),
        )
        segments = []
        anchors = []
        for interval in chosen:
            title, _ = redact_text(
                interval.title, self._keywords(scope), redact_sensitive=scope.redact_sensitive,
            )
            segment = {
                **interval.fields(),
                "seconds": (interval.end - interval.start) // 1000,
                "window_title": title if scope.effective_allow_titles else None,
            }
            segments.append(segment)
            if interval.frames:
                frame = interval.frames[-1]
                anchors.append({
                    "record_id": frame["id"], "at": frame["at"], "app": interval.app,
                    "display": frame["display"], "frame_only": frame["frame_only"],
                    "window_title": title if scope.effective_allow_titles else None,
                    "ocr_status": frame["ocr_status"], "has_uia": False,
                })
        if include_snippets and (scope.effective_allow_uia or scope.effective_allow_ocr):
            identifiers = [anchor["record_id"] for anchor in anchors]
            records = {}
            if identifiers:
                with closing(self.storage._connect(read=True)) as connection:
                    placeholders = ", ".join("?" for _ in identifiers)
                    uia = "ui_text" if scope.effective_allow_uia else "NULL AS ui_text"
                    ocr = "text" if scope.effective_allow_ocr else "NULL AS text"
                    rows = connection.execute(
                        f"SELECT id, app_name, window_title, {uia}, {ocr}, status FROM observations "
                        f"WHERE id IN ({placeholders})",
                        identifiers,
                    )
                    for row in rows:
                        if is_excluded(row, scope):
                            continue
                        records[row["id"]] = row
            for anchor in anchors:
                row = records.get(anchor["record_id"])
                if not row:
                    continue
                anchor["has_uia"] = bool(row["ui_text"])
                snippet_source = None
                snippet = None
                if scope.effective_allow_uia and row["ui_text"]:
                    snippet_source, snippet = "uia", row["ui_text"]
                elif scope.effective_allow_ocr and row["status"] == "done" and row["text"]:
                    snippet_source, snippet = "ocr", row["text"]
                if snippet is not None:
                    original_snippet = snippet
                    snippet, _ = redact_text(
                        snippet, self._keywords(scope), redact_sensitive=scope.redact_sensitive,
                    )
                    limit = (
                        min(2000, scope.budget.max_excerpt_chars)
                        if scope.unrestricted else min(160, scope.max_excerpt_chars)
                    )
                    snippet = snippet[:limit]
                    anchor["excerpt"] = snippet
                    anchor["excerpt_source"] = snippet_source
                    anchor["redacted"] = snippet != (original_snippet or "")[:limit]
        latest_ms = max((_timestamp(frame["at"]) for interval in intervals for frame in interval.frames), default=None)
        latest = iso(latest_ms)
        freshness = max(0, (now - latest_ms) // 1000) if latest_ms is not None else None
        window = (high - low) // 1000
        coverage_seconds = self._coverage_seconds(low, high, foreground, gaps)
        return {
            "effective_start": iso(low), "effective_end": iso(high),
            "latest_observed_at": latest, "freshness_seconds": freshness,
            "coverage": {"state": state, "window_seconds": window, **coverage_seconds},
            "pause_intervals": self._pauses(low, high, scope, check), "displays": _display_summary(raw),
            "applications": applications, "latest_segments": segments, "recent_anchors": anchors,
            "permissions": scope.permissions(),
        }


class _Interval:
    def __init__(self, identifier, start, end, app, title, display=None):
        self.display = display
        self.identifier, self.start, self.end = identifier, start, end
        self.app, self.title = app, title
        self.frames = []
        self.text_hits = {}

    def fields(self):
        displays = {frame["display"] for frame in self.frames}
        display = self.display or (next(iter(displays)) if len(displays) == 1 else None)
        return {"display": display, "frame_only": not self.app,
                "interval_id": self.identifier, "start": iso(self.start), "end": iso(self.end),
                "state": "foreground" if self.app else "unknown", "foreground_app": self.app}

    def timeline(self, text_allowed, redacted_keywords=(), redact_sensitive=True):
        title, _ = redact_text(self.title, redacted_keywords, redact_sensitive=redact_sensitive)
        return {**self.fields(), "foreground_evidence": {"window_title": title if text_allowed else None},
                "frame_evidence": self.frames}

    def add_text_hit(self, frame, scope=None, query=None):
        allow_title = True if scope is None else scope.effective_allow_titles
        allow_uia = True if scope is None else scope.effective_allow_uia
        for source, field, allowed in (
            ("title", "hit_window_title", allow_title),
            ("uia", "hit_ui_text", allow_uia),
        ):
            if source == "title" and query is not None:
                # Only searchable after redaction and suffix removal.
                if allowed and query.casefold() in (self.title or "").casefold():
                    self.text_hits.setdefault(source, []).append(frame["id"])
            elif allowed and frame[field]:
                self.text_hits.setdefault(source, []).append(frame["id"])
