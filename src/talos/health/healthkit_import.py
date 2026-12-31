"""Validate and atomically import versioned HealthKit batches into Talos SQLite."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import re
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


class BatchError(ValueError):
    """A batch is invalid or cannot yet be applied, without exposing health data."""


class MissingPredecessor(BatchError):
    """The preceding file has not arrived, or the stream history conflicts."""


class MissingReference(BatchError):
    """An acknowledged sample is absent, changed or deleted."""


_METRICS = {
    "steps": "count",
    "walking-running-distance": "m",
    "blood-oxygen": "fraction",
    "sleep": None,
    "mindful-session": None,
    "state-of-mind": "valence",
    "heart-rate": "bpm",
    "resting-heart-rate": "bpm",
    "heart-rate-variability": "ms",
    "workout": None,
}


def _identifier(value: Any) -> str:
    if not isinstance(value, str):
        raise BatchError("Invalid identifier")
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise BatchError("Invalid identifier") from exc


def _date(value: Any) -> datetime:
    if not isinstance(value, str):
        raise BatchError("Invalid timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.utcoffset() is None:
            raise ValueError
        return result
    except (ValueError, OverflowError) as exc:
        raise BatchError("Invalid timestamp") from exc


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise BatchError("Invalid metadata")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise BatchError("Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise BatchError("Invalid JSON number")


def _parse(raw: bytes) -> dict[str, Any]:
    if len(raw) > 64 * 1024 * 1024:
        raise BatchError("Batch exceeds size limit")
    try:
        obj = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
        if not isinstance(obj, dict) or type(obj.get("version")) is not int or obj["version"] not in (1, 2):
            raise BatchError("Unsupported batch version")
        obj["batch_id"] = _identifier(obj.get("batch_id"))
        obj["stream_id"] = _identifier(obj.get("stream_id"))
        previous = obj.get("previous_batch_id")
        obj["previous_batch_id"] = _identifier(previous) if previous is not None else None
        sequence = obj.get("sequence")
        if type(sequence) is not int or sequence < 1 or (sequence == 1) != (previous is None):
            raise BatchError("Invalid stream sequence")
        _date(obj.get("created_at"))
        metric = obj.get("metric")
        if not isinstance(metric, str) or metric not in _METRICS:
            raise BatchError("Unsupported metric")
        if type(obj.get("reconciliation_incomplete", False)) is not bool:
            raise BatchError("Invalid reconciliation status")
        samples, deletions = obj.get("samples"), obj.get("deleted_ids")
        if not isinstance(samples, list) or not isinstance(deletions, list):
            raise BatchError("Invalid batch contents")
        range_start = range_end = None
        if "range_start" in obj or "range_end_exclusive" in obj:
            range_start = _date(obj.get("range_start"))
            range_end = _date(obj.get("range_end_exclusive"))
            if range_end <= range_start or deletions:
                raise BatchError("Invalid date-range export")
        if type(obj.get("sample_count")) is not int or obj["sample_count"] != len(samples):
            raise BatchError("Invalid sample count")
        if type(obj.get("deleted_count")) is not int or obj["deleted_count"] != len(deletions):
            raise BatchError("Invalid deletion count")
        ids = set()
        for sample in samples:
            if not isinstance(sample, dict):
                raise BatchError("Invalid sample")
            sample["id"] = _identifier(sample.get("id"))
            if sample["id"] in ids:
                raise BatchError("Duplicate sample")
            ids.add(sample["id"])
            sample_start = _date(sample.get("start"))
            sample_end = _date(sample.get("end"))
            if sample_end < sample_start:
                raise BatchError("Invalid sample interval")
            if (
                range_start is not None
                and range_end is not None
                and not (sample_end >= range_start and sample_start < range_end)
            ):
                raise BatchError("Sample falls outside the export range")
            _text(sample.get("source_name"))
            _text(sample.get("source_bundle_id"))
            if sample.get("timezone") is not None:
                _text(sample["timezone"])
            unit = _METRICS[metric]
            if metric == "workout":
                if (
                    type(sample.get("activity_type")) is not int
                    or sample["activity_type"] < 0
                    or sample.get("value") is not None
                    or sample.get("category") is not None
                    or sample.get("unit") is not None
                ):
                    raise BatchError("Invalid workout sample")
                for key in ("duration_seconds", "active_duration_seconds", "distance_m", "active_energy_kcal"):
                    value = sample.get(key)
                    if (key == "duration_seconds" or value is not None) and (
                        type(value) not in (int, float) or not math.isfinite(value) or value < 0
                    ):
                        raise BatchError("Invalid workout summary")
                metadata = sample.get("metadata", {})
                if not isinstance(metadata, dict) or len(metadata) > 128:
                    raise BatchError("Invalid workout metadata")
                for key, value in metadata.items():
                    if (
                        not isinstance(key, str)
                        or not key.strip()
                        or len(key) > 256
                        or type(value) not in (str, int, float, bool)
                        or (isinstance(value, str) and len(value) > 4096)
                        or (type(value) is float and not math.isfinite(value))
                    ):
                        raise BatchError("Invalid workout metadata")
            elif metric == "state-of-mind":
                value = sample.get("value")
                labels = sample.get("labels")
                associations = sample.get("associations")
                if (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or not -1 <= value <= 1
                    or type(sample.get("category")) is not int
                    or sample["category"] not in (1, 2)
                    or sample.get("unit") != "valence"
                    or not isinstance(labels, list)
                    or not isinstance(associations, list)
                    or len(labels) > 128
                    or len(associations) > 128
                    or any(type(x) is not int or x < 1 for x in labels + associations)
                ):
                    raise BatchError("Invalid state of mind sample")
            elif unit is None:
                if (
                    type(sample.get("category")) is not int
                    or sample.get("value") is not None
                    or sample.get("unit") is not None
                ):
                    raise BatchError("Invalid category sample")
            else:
                value = sample.get("value")
                if (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or value < 0
                    or sample.get("unit") != unit
                    or sample.get("category") is not None
                ):
                    raise BatchError("Invalid quantity sample")
        references = obj.get("references", [])
        if not isinstance(references, list) or (obj["version"] == 1 and references):
            raise BatchError("Invalid references")
        reference_ids = set()
        for reference in references:
            if not isinstance(reference, dict) or set(reference) != {"id", "fingerprint"}:
                raise BatchError("Invalid reference")
            reference["id"] = _identifier(reference["id"])
            fingerprint = reference["fingerprint"]
            if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                raise BatchError("Invalid reference fingerprint")
            if reference["id"] in reference_ids or reference["id"] in ids:
                raise BatchError("Duplicate reference")
            reference_ids.add(reference["id"])
        obj["deleted_ids"] = [_identifier(item) for item in deletions]
        if len(set(obj["deleted_ids"])) != len(deletions):
            raise BatchError("Duplicate deletion")
        return obj
    except (UnicodeError, json.JSONDecodeError, TypeError, RecursionError, OverflowError) as exc:
        raise BatchError("Invalid batch encoding") from exc


class HealthKitImporter:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS health_batches (
                    batch_id TEXT PRIMARY KEY, stream_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                    previous_batch_id TEXT, metric TEXT NOT NULL, content_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL, imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(stream_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS health_samples (
                    sample_id TEXT PRIMARY KEY, metric TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
                    value REAL, category INTEGER, unit TEXT, source_name TEXT NOT NULL,
                    source_bundle_id TEXT NOT NULL, timezone TEXT, sample_json TEXT NOT NULL,
                    first_batch_id TEXT NOT NULL, deleted INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS health_deletions (
                    sample_id TEXT NOT NULL, batch_id TEXT NOT NULL, metric TEXT NOT NULL,
                    PRIMARY KEY (sample_id, batch_id)
                );
                CREATE TABLE IF NOT EXISTS health_legacy_files (
                    content_hash TEXT PRIMARY KEY, timezone TEXT NOT NULL,
                    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS health_legacy_samples (
                    content_hash TEXT NOT NULL, row_number INTEGER NOT NULL,
                    metric TEXT NOT NULL, start_local TEXT NOT NULL, end_local TEXT NOT NULL,
                    value TEXT NOT NULL, unit TEXT, timezone TEXT NOT NULL, precision TEXT NOT NULL,
                    identity_quality TEXT NOT NULL DEFAULT 'inferred', raw TEXT NOT NULL,
                    PRIMARY KEY (content_hash, row_number)
                );
                CREATE TABLE IF NOT EXISTS health_reconciliation (
                    metric TEXT PRIMARY KEY, first_batch_id TEXT NOT NULL
                );
                CREATE VIEW IF NOT EXISTS health_records AS
                SELECT sample_id AS record_id, metric, start AS start_time, end AS end_time,
                       value, category, unit, source_name, source_bundle_id,
                       timezone, 'healthkit' AS provenance, 'healthkit_uuid' AS identity_quality,
                       deleted, 'timestamp' AS precision,
                       EXISTS(SELECT 1 FROM health_reconciliation)
                           AS reconciliation_incomplete
                FROM health_samples
                UNION ALL
                SELECT content_hash || ':' || row_number, metric, start_local, end_local,
                       value, NULL, unit, NULL, NULL, timezone, 'shortcut', identity_quality,
                       0, precision, NULL
                FROM health_legacy_samples;
            """)

    def sample_fingerprints(self, raw: bytes, batch: dict[str, Any]) -> dict[str, str]:
        """Return fingerprints only if this exact batch is committed in the current database."""
        with contextlib.closing(sqlite3.connect(Path(self.db_path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            stored = conn.execute(
                "SELECT content_hash FROM health_batches WHERE batch_id = ?", (batch["batch_id"],)
            ).fetchone()
            if not stored or stored[0] != hashlib.sha256(raw).hexdigest():
                raise BatchError("Batch acknowledgement is unavailable")
            result = {}
            for sample in batch["samples"]:
                row = conn.execute(
                    "SELECT metric, sample_json FROM health_samples WHERE sample_id = ?", (sample["id"],)
                ).fetchone()
                normalized = json.dumps(sample, sort_keys=True, separators=(",", ":"), allow_nan=False)
                if row != (batch["metric"], normalized):
                    raise BatchError("Sample acknowledgement is unavailable")
                result[sample["id"]] = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            return result

    def import_batch(self, raw: bytes) -> bool:
        batch = _parse(raw)
        digest = hashlib.sha256(raw).hexdigest()
        with contextlib.closing(sqlite3.connect(self.db_path, timeout=10)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT content_hash FROM health_batches WHERE batch_id = ?", (batch["batch_id"],)
            ).fetchone()
            if existing:
                if existing[0] != digest:
                    raise BatchError("Batch identifier conflicts with an existing batch")
                return False
            for reference in batch.get("references", []):
                known = conn.execute(
                    "SELECT metric, sample_json, deleted FROM health_samples WHERE sample_id = ?", (reference["id"],)
                ).fetchone()
                if (
                    known is None
                    or known[0] != batch["metric"]
                    or known[2]
                    or hashlib.sha256(known[1].encode("utf-8")).hexdigest() != reference["fingerprint"]
                ):
                    raise MissingReference("Referenced sample is unavailable")
            previous = conn.execute(
                "SELECT batch_id, sequence, metric FROM health_batches WHERE stream_id = ? ORDER BY sequence DESC LIMIT 1",
                (batch["stream_id"],),
            ).fetchone()
            if previous is None:
                if batch["sequence"] != 1:
                    raise MissingPredecessor("Missing stream predecessor")
            elif (batch["previous_batch_id"], batch["sequence"], batch["metric"]) != (
                previous[0],
                previous[1] + 1,
                previous[2],
            ):
                raise MissingPredecessor("Missing or conflicting stream predecessor")
            conn.execute(
                "INSERT INTO health_batches (batch_id, stream_id, sequence, previous_batch_id, metric, content_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    batch["batch_id"],
                    batch["stream_id"],
                    batch["sequence"],
                    batch["previous_batch_id"],
                    batch["metric"],
                    digest,
                    batch["created_at"],
                ),
            )
            if batch.get("reconciliation_incomplete", False):
                conn.execute(
                    "INSERT OR IGNORE INTO health_reconciliation (metric, first_batch_id) VALUES (?, ?)",
                    (batch["metric"], batch["batch_id"]),
                )
            for sample in batch["samples"]:
                normalized = json.dumps(sample, sort_keys=True, separators=(",", ":"), allow_nan=False)
                existing_sample = conn.execute(
                    "SELECT metric, sample_json FROM health_samples WHERE sample_id = ?", (sample["id"],)
                ).fetchone()
                if existing_sample:
                    if existing_sample != (batch["metric"], normalized):
                        raise BatchError("Sample identifier conflicts with an existing sample")
                    continue
                deletion = conn.execute(
                    "SELECT metric FROM health_deletions WHERE sample_id = ? LIMIT 1", (sample["id"],)
                ).fetchone()
                if deletion and deletion[0] != batch["metric"]:
                    raise BatchError("Sample identifier conflicts with an existing deletion")
                deleted = deletion is not None
                conn.execute(
                    "INSERT INTO health_samples (sample_id, metric, start, end, value, category, unit, source_name, source_bundle_id, timezone, sample_json, first_batch_id, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sample["id"],
                        batch["metric"],
                        sample["start"],
                        sample["end"],
                        sample.get("value"),
                        sample.get("category"),
                        sample.get("unit"),
                        sample["source_name"],
                        sample["source_bundle_id"],
                        sample.get("timezone"),
                        normalized,
                        batch["batch_id"],
                        int(deleted),
                    ),
                )
            for sample_id in batch["deleted_ids"]:
                existing_sample = conn.execute(
                    "SELECT metric FROM health_samples WHERE sample_id = ?", (sample_id,)
                ).fetchone()
                if existing_sample and existing_sample[0] != batch["metric"]:
                    raise BatchError("Deletion conflicts with an existing sample")
                existing_deletion = conn.execute(
                    "SELECT metric FROM health_deletions WHERE sample_id = ? LIMIT 1", (sample_id,)
                ).fetchone()
                if existing_deletion and existing_deletion[0] != batch["metric"]:
                    raise BatchError("Deletion conflicts with an existing deletion")
                conn.execute(
                    "INSERT INTO health_deletions (sample_id, batch_id, metric) VALUES (?, ?, ?)",
                    (sample_id, batch["batch_id"], batch["metric"]),
                )
                conn.execute("UPDATE health_samples SET deleted = 1 WHERE sample_id = ?", (sample_id,))
        return True
