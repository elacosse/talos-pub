"""Read bounded daily health measurements for the dashboard."""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from .overview import _ASLEEP, _boundary, _instant, _intervals, _merged_seconds

_QUANTITIES = {
    "steps": "count",
    "walking-running-distance": "m",
    "blood-oxygen": "fraction",
    "heart-rate": "bpm",
    "resting-heart-rate": "bpm",
    "heart-rate-variability": "ms",
}
_METRICS = (*_QUANTITIES, "sleep", "mindful-session", "workout")


def _source_rank(source: tuple[str, str]) -> tuple[int, str, str]:
    name, bundle = source
    name = name.casefold()
    if name in {"health", "apple health"}:
        rank = 0
    elif "watch" in name:
        rank = 1
    elif "iphone" in name or "ipad" in name:
        rank = 2
    else:
        rank = 3
    return rank, name, bundle


def _movement_estimate(rows: list[tuple[Any, ...]], start: datetime, end: datetime) -> tuple[float | None, str]:
    events: dict[datetime, list[tuple[int, int]]] = {}
    timed = []
    points: dict[datetime, list[tuple[tuple[str, str], float]]] = {}
    estimated = False
    for row in rows:
        _, a, b, value, _, _, name, bundle = row
        source = (name, bundle)
        if a == b and start <= a < end:
            points.setdefault(a, []).append((source, value))
        elif a < end and b > start:
            estimated |= a < start or b > end
            i = len(timed)
            timed.append((source, value / (b - a).total_seconds()))
            events.setdefault(max(a, start), []).append((1, i))
            events.setdefault(min(b, end), []).append((0, i))
    if not events and not points:
        return None, "no data"
    active: dict[int, tuple[tuple[str, str], float]] = {}
    total = 0.0
    previous = start
    for instant, changes in sorted(events.items()):
        if active:
            estimated |= len(active) > 1
            _, rate = min(active.values(), key=lambda item: _source_rank(item[0]))
            total += rate * (instant - previous).total_seconds()
        for kind, index in sorted(changes):
            if not kind:
                del active[index]
            else:
                source, rate = timed[index]
                if any(item[0] == source for item in active.values()):
                    return None, "overlapping samples"
                active[index] = (source, rate)
        previous = instant
    for values in points.values():
        source = min((item[0] for item in values), key=_source_rank)
        estimated |= len({item[0] for item in values}) > 1
        total += sum(value for item_source, value in values if item_source == source)
    return total, "estimated" if estimated else "recorded"


def dashboard_data(db_path: str | Path, zone: tzinfo, now: datetime, days: int) -> dict[str, Any]:
    """Read a consistent snapshot; never create or mutate the database."""
    if days not in (7, 30, 90) or now.utcoffset() is None:
        raise ValueError("Invalid dashboard range or time")
    now = now.astimezone(UTC)
    today = now.astimezone(zone).date()
    first = today - timedelta(days=max(days, 31) - 1)
    display_first = today - timedelta(days=days - 1)
    start = _boundary(first - timedelta(days=1), 12, zone)
    with contextlib.closing(
        sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    ) as conn:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT metric, start, end, value, category, unit, sample_json, source_name, source_bundle_id FROM health_samples "
            "WHERE deleted=0 AND julianday(end) >= julianday(?) AND julianday(start) < julianday(?)",
            (start.isoformat(), now.isoformat()),
        ).fetchall()
        imported = conn.execute("SELECT max(imported_at) FROM health_batches").fetchone()[0]
        if imported:
            imported = datetime.fromisoformat(imported).replace(tzinfo=UTC).isoformat()
        imports = dict(conn.execute("SELECT metric, max(imported_at) FROM health_batches GROUP BY metric"))
        incomplete = {row[0] for row in conn.execute("SELECT metric FROM health_reconciliation")}

    grouped: dict[str, list[tuple[Any, ...]]] = {key: [] for key in _METRICS}
    invalid: set[str] = set()
    for metric, begin, end, value, category, unit, raw, source_name, source_bundle_id in rows:
        if metric not in grouped:
            continue
        try:
            begin, end = _instant(begin), _instant(end)
            if end < begin:
                raise ValueError("Invalid interval")
            if metric in _QUANTITIES and (
                unit != _QUANTITIES[metric]
                or type(value) not in (int, float)
                or not math.isfinite(value)
                or value < 0
                or (metric == "blood-oxygen" and value > 1)
            ):
                raise ValueError("Invalid quantity")
            if metric in ("sleep", "mindful-session") and type(category) is not int:
                raise ValueError("Invalid category")
            if metric == "workout":
                raw = json.loads(raw)
                if not isinstance(raw, dict) or (
                    type(raw.get("duration_seconds")) not in (int, float)
                    or not math.isfinite(raw["duration_seconds"])
                    or raw["duration_seconds"] < 0
                ):
                    raise ValueError("Invalid workout")
            grouped[metric].append((metric, begin, end, value, category, raw, source_name, source_bundle_id))
        except (ValueError, TypeError, OverflowError):
            invalid.add(metric)

    series: dict[str, dict[str, dict[str, Any]]] = {key: {} for key in _METRICS}
    workouts = []
    for offset in range(max(days, 31)):
        day = first + timedelta(days=offset)
        day_start = _boundary(day, 0, zone)
        day_end = min(_boundary(day + timedelta(days=1), 0, zone), now)
        for metric, samples in grouped.items():
            status = None
            value = None
            if metric in invalid:
                status = "invalid records"
            elif metric in ("steps", "walking-running-distance"):
                value, status = _movement_estimate(samples, day_start, day_end)
            elif metric in ("sleep", "mindful-session"):
                a = _boundary(day - timedelta(days=1), 12, zone) if metric == "sleep" else day_start
                b = min(_boundary(day, 12, zone), now) if metric == "sleep" else day_end
                relevant = [row for row in samples if metric != "sleep" or row[4] in _ASLEEP]
                intervals = _intervals(relevant, a, b)
                value = _merged_seconds(intervals) if intervals else None
            elif metric == "workout":
                matches = [r for r in samples if day_start <= r[1] < day_end]
                daily_workouts = [row[5] for row in matches]
                if day >= display_first:
                    workouts.extend(daily_workouts)
                value = sum(item["duration_seconds"] for item in daily_workouts) if matches else None
            else:
                matches = [r for r in samples if day_start <= r[2] < day_end]
                if matches:
                    value = (
                        max(matches, key=lambda row: row[2])[3]
                        if metric == "blood-oxygen"
                        else sum(r[3] for r in matches) / len(matches)
                    )
            series[metric][day.isoformat()] = {
                "value": value,
                "status": status or ("recorded" if value is not None else "no data"),
            }
    baseline = {}
    for metric, points in series.items():
        if metric == "workout":
            continue
        prior = [
            point["value"]
            for key, point in points.items()
            if (today - timedelta(days=30)).isoformat() <= key < today.isoformat() and point["value"] is not None
        ]
        baseline[metric] = {
            "value": sum(prior) / len(prior) if len(prior) >= 24 else None,
            "recorded_days": len(prior),
            "days": 30,
            "start": (today - timedelta(days=30)).isoformat(),
            "end": (today - timedelta(days=1)).isoformat(),
            "current_is_partial": metric in ("steps", "walking-running-distance", "mindful-session"),
            "estimated": any(
                point["status"] == "estimated"
                for key, point in points.items()
                if (today - timedelta(days=30)).isoformat() <= key < today.isoformat()
            ),
        }
    series = {
        metric: {day: point for day, point in points.items() if day >= display_first.isoformat()}
        for metric, points in series.items()
    }
    return {
        "as_of": now.isoformat(),
        "today": today.isoformat(),
        "last_import": imported,
        "metric_status": {
            metric: {
                "last_import": datetime.fromisoformat(imports[metric]).replace(tzinfo=UTC).isoformat()
                if imports.get(metric)
                else None,
                "reconciliation_incomplete": metric in incomplete,
            }
            for metric in _METRICS
        },
        "days": days,
        "series": series,
        "baseline": baseline,
        "workouts": workouts,
    }
