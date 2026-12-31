"""Build a bounded, read-only snapshot of recorded HealthKit data."""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any

_ASLEEP = frozenset((1, 3, 4, 5))

# HealthKit HKStateOfMind.h, iPhoneOS 26.2 SDK; new values remain unknown.
_KINDS = {1: "Momentary emotion", 2: "Daily mood"}
_LABELS = dict(
    enumerate(
        (
            "amazed",
            "amused",
            "angry",
            "anxious",
            "ashamed",
            "brave",
            "calm",
            "content",
            "disappointed",
            "discouraged",
            "disgusted",
            "embarrassed",
            "excited",
            "frustrated",
            "grateful",
            "guilty",
            "happy",
            "hopeless",
            "irritated",
            "jealous",
            "joyful",
            "lonely",
            "passionate",
            "peaceful",
            "proud",
            "relieved",
            "sad",
            "scared",
            "stressed",
            "surprised",
            "worried",
            "annoyed",
            "confident",
            "drained",
            "hopeful",
            "indifferent",
            "overwhelmed",
            "satisfied",
        ),
        1,
    )
)
_ASSOCIATIONS = dict(
    enumerate(
        (
            "community",
            "current events",
            "dating",
            "education",
            "family",
            "fitness",
            "friends",
            "health",
            "hobbies",
            "identity",
            "money",
            "partner",
            "self care",
            "spirituality",
            "tasks",
            "travel",
            "work",
            "weather",
        ),
        1,
    )
)


def _decode_codes(codes: list[int], names: dict[int, str]) -> str:
    return ", ".join(names.get(code, f"unknown code {code}") for code in codes) or "none recorded"


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Timestamp has no timezone")
    return parsed.astimezone(UTC)


def _merged_seconds(intervals: list[tuple[datetime, datetime]]) -> float:
    total = 0.0
    end = None
    for start, stop in sorted(intervals):
        if end is None or start > end:
            total += (stop - start).total_seconds()
            end = stop
        elif stop > end:
            total += (stop - end).total_seconds()
            end = stop
    return total


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes // 60}h {minutes % 60:02d}m"


def _boundary(day: date, hour: int, zone: tzinfo) -> datetime:
    return datetime.combine(day, time(hour), zone).astimezone(UTC)


def _intervals(rows: list[tuple[Any, ...]], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    return [(max(r[1], start), min(r[2], end)) for r in rows if r[1] < end and r[2] > start]


def _movement(rows: list[tuple[Any, ...]], start: datetime, end: datetime) -> tuple[float | None, str | None]:
    relevant = [r for r in rows if r[1] < end and (r[2] > start or r[1] == r[2] == start)]
    if not relevant:
        return None, "no data"
    # Values are aggregates over intervals: splitting or selecting overlapping
    # sources without HealthKit's source priority can manufacture precision.
    relevant.sort(key=lambda r: (r[1], r[2]))
    last_end = None
    for row in relevant:
        if row[1] < start or row[2] > end:
            return None, "unavailable (a sample crosses the reporting boundary)"
        if last_end is not None and row[1] < last_end:
            return None, "unavailable (overlapping samples)"
        last_end = max(last_end, row[2]) if last_end is not None else row[2]
    return sum(r[3] for r in relevant), None


def _local_time(value: datetime, zone: tzinfo) -> str:
    local = value.astimezone(zone)
    offset = local.strftime("%z")
    return f"{local:%Y-%m-%d %H:%M} {offset[:-2]}:{offset[-2:]}"


def _mood_entry(row: tuple[Any, ...], zone: tzinfo) -> str:
    _, start, _, value, category, sample_id, raw = row
    try:
        sample = json.loads(raw)
        if not isinstance(sample, dict):
            raise ValueError("Invalid State of Mind metadata")

        def codes(key: str, names: dict[int, str]) -> str:
            values = sample.get(key)
            if not isinstance(values, list) or any(type(v) is not int or v < 1 for v in values):
                return "unavailable"
            return _decode_codes(values, names)

        labels = codes("labels", _LABELS)
        associations = codes("associations", _ASSOCIATIONS)
    except (ValueError, TypeError):
        labels = associations = "unavailable"
    return (
        f"  {_local_time(start, zone)} | {_KINDS.get(category, f'unknown code {category}')} | Valence: {value:+.2f}\n"
        f"    Labels: {labels}\n    Associations: {associations}"
    )


def health_overview(db_path: str | Path, zone: tzinfo, now: datetime | None = None) -> str:
    """Return bounded, read-only health context; missing records are unknown."""
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    local_now = now.astimezone(zone)
    today = local_now.date()
    now_utc = now.astimezone(UTC)
    start = _boundary(today - timedelta(days=8), 0, zone)
    metrics = ("sleep", "walking-running-distance", "state-of-mind")
    try:
        with contextlib.closing(
            sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            data = conn.execute(
                "SELECT metric, start, end, value, category, unit, sample_id, sample_json FROM health_samples "
                "WHERE deleted=0 AND metric IN (?, ?, ?) AND julianday(start) < julianday(?)",
                (*metrics, now_utc.isoformat()),
            ).fetchall()
            imports = dict(conn.execute("SELECT metric, max(imported_at) FROM health_batches GROUP BY metric"))
            incomplete = {row[0] for row in conn.execute("SELECT metric FROM health_reconciliation")}
    except (sqlite3.Error, OSError):
        return "## Health overview\nHealth data is unavailable."
    grouped: dict[str, list[tuple[Any, ...]]] = {metric: [] for metric in metrics}
    invalid: set[str] = set()
    latest: dict[str, datetime] = {}
    for metric, a, b, value, category, unit, sample_id, raw in data:
        try:
            begin, finish = _instant(a), _instant(b)
            if finish < begin:
                raise ValueError("Invalid interval")
            if metric == "walking-running-distance" and (
                unit != "m" or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
            ):
                raise ValueError("Invalid distance")
            if metric == "state-of-mind" and (
                unit != "valence"
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not -1 <= value <= 1
                or type(category) is not int
            ):
                raise ValueError("Invalid State of Mind")
            if finish <= now_utc:
                latest[metric] = max(latest.get(metric, finish), finish)
            if finish >= start:
                grouped[metric].append((metric, begin, finish, value, category, sample_id, raw))
        except (ValueError, TypeError, OverflowError):
            invalid.add(metric)

    def metadata(metric: str) -> list[str]:
        observation = _local_time(latest[metric], zone) if metric in latest else "unknown"
        window_start = now_utc - timedelta(days=7) if metric == "state-of-mind" else start
        if metric in latest and latest[metric] < window_start:
            observation += " (outside reporting window)"
        imported = imports.get(metric)
        imported_text = (
            _local_time(datetime.fromisoformat(imported).replace(tzinfo=UTC), zone) if imported else "unknown"
        )
        history = "potentially incomplete" if metric in incomplete else "no known gap" if imported else "unknown"
        return [
            f"  Latest observation: {observation}",
            f"  Latest batch imported: {imported_text}",
            f"  Deletion history: {history}",
        ]

    def night(day: date) -> float | None:
        a, b = _boundary(day - timedelta(days=1), 12, zone), min(_boundary(day, 12, zone), now_utc)
        intervals = _intervals([r for r in grouped["sleep"] if r[4] in _ASLEEP], a, b)
        return _merged_seconds(intervals) if intervals else None

    last = night(today)
    nights = [v for n in range(1, 8) if (v := night(today - timedelta(days=n))) is not None]
    sleep_now = (
        "unavailable (invalid records)" if "sleep" in invalid else _duration(last) if last is not None else "no data"
    )
    sleep_prior = (
        f"{_duration(sum(nights) / len(nights))} average ({len(nights)}/7 nights recorded)" if nights else "no data"
    )
    if "sleep" in invalid:
        sleep_prior = "unavailable (invalid records)"
    distance = grouped["walking-running-distance"]
    day_start = _boundary(today, 0, zone)
    value, error = _movement(distance, day_start, now_utc)
    distance_now = error or (f"{value / 1000:.2f} km" if value is not None else "no data")
    days = []
    for n in range(1, 8):
        total, _ = _movement(
            distance, _boundary(today - timedelta(days=n), 0, zone), _boundary(today - timedelta(days=n - 1), 0, zone)
        )
        if total is not None:
            days.append(total)
    distance_prior = (
        f"{sum(days) / len(days) / 1000:.2f} km/day average ({len(days)}/7 days available)"
        if days
        else "no reliable daily totals"
    )
    if "walking-running-distance" in invalid:
        distance_now = distance_prior = "unavailable (invalid records)"

    zone_name = getattr(zone, "key", str(zone))
    lines = [
        "## Health overview",
        f"As of: {_local_time(now, zone)} ({zone_name})",
        "Data status: Latest phone data may not have arrived yet. No data means unknown, not zero.",
        "",
        "Sleep:",
        f"  Last night: {sleep_now}",
        f"  Prior 7 nights: {sleep_prior}",
        *metadata("sleep"),
        "",
        "Walking/running distance:",
        f"  Today so far: {distance_now}",
        f"  Prior 7 days: {distance_prior}",
        *metadata("walking-running-distance"),
        "",
    ]
    mood = [
        row for row in grouped["state-of-mind"] if now_utc - timedelta(days=7) <= row[1] < now_utc and row[2] <= now_utc
    ]
    mood.sort(key=lambda row: (row[1], row[5]), reverse=True)
    rendered: list[str] = []
    mood_status = []
    if not mood and "state-of-mind" not in invalid:
        mood_status.append("  No entries recorded in the last 7 days.")
    if "state-of-mind" in invalid:
        mood_status.append("  Some records unavailable (invalid records).")
    footer = metadata("state-of-mind")

    def render(entries: list[str]) -> str:
        count = len(entries)
        return "\n".join(
            [
                *lines,
                f"State of Mind (last 7 days; {count} entries shown; {len(mood) - count} omitted):",
                *entries,
                *mood_status,
                *footer,
            ]
        )

    for row in mood:
        if len(rendered) == 20:
            break
        candidate = _mood_entry(row, zone)
        if len(render([*rendered, candidate]).encode("utf-8")) <= 16 * 1024:
            rendered.append(candidate)
    return render(rendered)
