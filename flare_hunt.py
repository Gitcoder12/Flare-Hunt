"""Transparent experimental fire-flare screening from time-series sensor CSV.

This is a research prototype, not a certified fire alarm or life-safety system.
Thresholds must be calibrated against labelled data for the intended sensors,
environment and deployment. Never use it as the sole emergency warning channel.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

__version__ = "0.1.0"

REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {
        "sensor_id",
        "timestamp",
        "temperature_c",
        "smoke_index",
        "co_ppm",
        "flame_signal",
    }
)

_COMPACT_OFFSET_RE = re.compile(r"(?<=\d)([+-]\d{2})(\d{2})$")
_FRACTIONAL_SECONDS_RE = re.compile(r"\.(\d+)(?=[+-]\d{2}:\d{2}$)")

_CLI_EPILOG = """required CSV columns:
  sensor_id      non-empty sensor identifier (e.g. SYNTH-01)
  timestamp      ISO-8601 timestamp with timezone offset (e.g. 2026-01-01T00:00:00Z)
  temperature_c  finite temperature in degrees Celsius
  smoke_index    finite smoke index between 0 and 1
  co_ppm         finite non-negative carbon-monoxide concentration (ppm)
  flame_signal   boolean indicator: 0, 1, true, or false

screening levels:
  normal (<25), watch (25-44), elevated (45-69, alert), critical (>=70, alert)

examples:
  flare-hunt data/sample_readings.csv
  flare-hunt --format summary data/sample_readings.csv
  flare-hunt --alerts-only data/sample_readings.csv

note: experimental screening prototype only; not a certified fire alarm.
"""


@dataclass(frozen=True)
class Reading:
    sensor_id: str
    timestamp: datetime
    temperature_c: float
    smoke_index: float
    co_ppm: float
    flame_signal: bool


@dataclass(frozen=True)
class FlareAssessment:
    sensor_id: str
    timestamp: str
    score: int
    level: str
    alert: bool
    rate_of_rise_c_per_min: float | None
    signals: tuple[str, ...]
    explanation: str


def _finite_number(
    value: str, field: str, line_number: int | None = None
) -> float:
    prefix = f"CSV line {line_number}: " if line_number is not None else ""
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{prefix}{field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{prefix}{field} must be finite")
    return number


def _normalize_timestamp(timestamp: datetime) -> datetime:
    """Require an explicit timezone and normalize timestamps to UTC."""
    if not isinstance(timestamp, datetime):
        raise TypeError("timestamp must be a datetime with timezone information")
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("timestamp must include a timezone offset")
    return timestamp.astimezone(timezone.utc)


def _parse_iso_timestamp(raw_value: str) -> datetime:
    """Parse an ISO-8601 timestamp string with timezone offset into UTC."""
    raw_timestamp = raw_value.strip()
    if not raw_timestamp:
        raise ValueError("timestamp cannot be empty")
    if raw_timestamp.endswith(("Z", "z")):
        raw_timestamp = raw_timestamp[:-1] + "+00:00"
    else:
        raw_timestamp = _COMPACT_OFFSET_RE.sub(r"\1:\2", raw_timestamp)
    raw_timestamp = _FRACTIONAL_SECONDS_RE.sub(
        lambda match: "." + match.group(1)[:6].ljust(6, "0"),
        raw_timestamp,
    )
    return _normalize_timestamp(datetime.fromisoformat(raw_timestamp))


def _validate_reading(reading: Reading) -> Reading:
    """Validate and normalize a Reading object for consistent scoring."""
    if not isinstance(reading.sensor_id, str):
        raise TypeError("sensor_id must be a string")
    sensor_id = reading.sensor_id.strip()
    if not sensor_id:
        raise ValueError("sensor_id cannot be empty")
    timestamp = _normalize_timestamp(reading.timestamp)
    numeric_values = (
        reading.temperature_c,
        reading.smoke_index,
        reading.co_ppm,
    )
    for value in numeric_values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("sensor values must be numeric")
        if not math.isfinite(value):
            raise ValueError("sensor values must be finite")
    if not 0 <= reading.smoke_index <= 1 or reading.co_ppm < 0:
        raise ValueError("smoke_index must be 0..1 and co_ppm must be non-negative")
    if not isinstance(reading.flame_signal, bool):
        raise TypeError("flame_signal must be a boolean")
    return replace(
        reading,
        sensor_id=sensor_id,
        timestamp=timestamp,
        temperature_c=float(reading.temperature_c),
        smoke_index=float(reading.smoke_index),
        co_ppm=float(reading.co_ppm),
    )


def _parse_reading(row: dict[str | None, object], line_number: int) -> Reading:
    if None in row:
        raise ValueError(
            f"CSV line {line_number}: row has extra columns beyond the header"
        )
    missing = [
        column
        for column in REQUIRED_COLUMNS
        if column not in row or row[column] is None
    ]
    if missing:
        raise ValueError(
            f"CSV line {line_number}: missing columns {', '.join(sorted(missing))}"
        )

    sensor_id = str(row["sensor_id"]).strip()
    if not sensor_id:
        raise ValueError(f"CSV line {line_number}: sensor_id cannot be empty")
    try:
        timestamp = _parse_iso_timestamp(str(row["timestamp"]))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"CSV line {line_number}: timestamp must be ISO-8601 with a timezone offset"
        ) from exc

    temperature = _finite_number(
        str(row["temperature_c"]), "temperature_c", line_number
    )
    smoke = _finite_number(str(row["smoke_index"]), "smoke_index", line_number)
    co_ppm = _finite_number(str(row["co_ppm"]), "co_ppm", line_number)
    if not 0 <= smoke <= 1:
        raise ValueError(
            f"CSV line {line_number}: smoke_index must be between 0 and 1"
        )
    if co_ppm < 0:
        raise ValueError(f"CSV line {line_number}: co_ppm cannot be negative")
    flame = str(row["flame_signal"]).strip().casefold()
    if flame not in {"0", "1", "true", "false"}:
        raise ValueError(
            f"CSV line {line_number}: flame_signal must be 0/1/true/false"
        )
    return Reading(
        sensor_id, timestamp, temperature, smoke, co_ppm, flame in {"1", "true"}
    )


def _calculate_rate_of_rise(previous: Reading, current: Reading) -> float:
    """Calculate exact temperature rate-of-rise (C/min) without float drift."""
    delta = current.timestamp - previous.timestamp
    delta_us = (
        (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    )
    if delta_us <= 0:
        raise ValueError(
            f"sensor {current.sensor_id} has duplicate or non-increasing timestamps"
        )
    temp_delta = Decimal(str(current.temperature_c)) - Decimal(
        str(previous.temperature_c)
    )
    rate = float((temp_delta * Decimal(60_000_000)) / Decimal(delta_us))
    return 0.0 if rate == 0 else rate


def score_reading(
    reading: Reading, rate_of_rise_c_per_min: float | None
) -> FlareAssessment:
    """Apply documented threshold rules; the score is not a probability."""
    normalized = _validate_reading(reading)
    if rate_of_rise_c_per_min is not None:
        if isinstance(rate_of_rise_c_per_min, bool) or not isinstance(
            rate_of_rise_c_per_min, (int, float)
        ):
            raise TypeError("rate_of_rise_c_per_min must be numeric or None")
        if not math.isfinite(rate_of_rise_c_per_min):
            raise ValueError("rate_of_rise_c_per_min must be finite")
    score = 0
    signals: list[str] = []

    if normalized.temperature_c >= 70:
        score += 35
        signals.append("very_high_temperature")
    elif normalized.temperature_c >= 55:
        score += 20
        signals.append("high_temperature")

    if rate_of_rise_c_per_min is not None:
        if rate_of_rise_c_per_min >= 8:
            score += 30
            signals.append("rapid_temperature_rise")
        elif rate_of_rise_c_per_min >= 4:
            score += 20
            signals.append("elevated_temperature_rise")

    if normalized.smoke_index >= 0.65:
        score += 25
        signals.append("high_smoke_index")
    elif normalized.smoke_index >= 0.35:
        score += 15
        signals.append("smoke_signal")

    if normalized.co_ppm >= 50:
        score += 20
        signals.append("high_co")
    elif normalized.co_ppm >= 25:
        score += 10
        signals.append("co_signal")

    if normalized.flame_signal:
        score += 30
        signals.append("flame_sensor_active")

    score = min(score, 100)
    if score >= 70:
        level = "critical"
    elif score >= 45:
        level = "elevated"
    elif score >= 25:
        level = "watch"
    else:
        level = "normal"

    rounded_rate: float | None = None
    if rate_of_rise_c_per_min is not None:
        rounded = round(float(rate_of_rise_c_per_min), 3)
        rounded_rate = 0.0 if rounded == 0 else rounded

    return FlareAssessment(
        sensor_id=normalized.sensor_id,
        timestamp=normalized.timestamp.isoformat(),
        score=score,
        level=level,
        alert=level in {"elevated", "critical"},
        rate_of_rise_c_per_min=rounded_rate,
        signals=tuple(signals),
        explanation=(
            "Rule-based screening result only; confirm with independent sensors "
            "and an approved fire-safety system."
        ),
    )


def analyze_readings(readings: list[Reading]) -> list[FlareAssessment]:
    """Analyze each sensor independently and calculate its temperature rise."""
    by_sensor: dict[str, list[Reading]] = defaultdict(list)
    for reading in readings:
        normalized = _validate_reading(reading)
        by_sensor[normalized.sensor_id].append(normalized)

    output: list[tuple[datetime, str, FlareAssessment]] = []
    for sensor_id in sorted(by_sensor):
        series = sorted(by_sensor[sensor_id], key=lambda item: item.timestamp)
        previous: Reading | None = None
        for current in series:
            rate = (
                _calculate_rate_of_rise(previous, current)
                if previous is not None
                else None
            )
            output.append(
                (current.timestamp, current.sensor_id, score_reading(current, rate))
            )
            previous = current
    output.sort(key=lambda item: (item[0], item[1]))
    return [assessment for _, _, assessment in output]


def analyze_csv(path: Path) -> list[FlareAssessment]:
    """Read CSV data and return assessments."""
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if reader.fieldnames is None:
                raise ValueError("CSV file must have a header row")
            fieldnames = [name.strip() for name in reader.fieldnames]
            if any(not name for name in fieldnames):
                raise ValueError("CSV header contains an empty column name")
            seen: set[str] = set()
            duplicates: set[str] = set()
            for name in fieldnames:
                if name in seen:
                    duplicates.add(name)
                seen.add(name)
            if duplicates:
                raise ValueError(
                    "CSV header contains duplicate columns: "
                    f"{', '.join(sorted(duplicates))}"
                )
            reader.fieldnames = fieldnames
            missing = REQUIRED_COLUMNS - set(fieldnames)
            if missing:
                raise ValueError(
                    f"CSV is missing columns: {', '.join(sorted(missing))}"
                )
            readings = [_parse_reading(row, reader.line_num) for row in reader]
    except UnicodeDecodeError as exc:
        raise ValueError(f"CSV file must be UTF-8 encoded: {exc}") from exc
    if not readings:
        raise ValueError("CSV contains no sensor readings")
    return analyze_readings(readings)


def format_summary(
    assessments: list[FlareAssessment], *, total_screened: int | None = None
) -> str:
    """Render assessments as a compact human-readable table."""
    screened = len(assessments) if total_screened is None else total_screened
    if not assessments:
        return (
            f"No matching assessments ({screened} readings screened).\n"
            "Note: Rule-based screening result only; not a certified fire alarm."
        )

    headers = ("TIMESTAMP", "SENSOR", "LEVEL", "SCORE", "ALERT", "RISE(C/m)", "SIGNALS")
    rows = [
        (
            item.timestamp,
            item.sensor_id,
            item.level.upper(),
            str(item.score),
            "YES" if item.alert else "no",
            "-"
            if item.rate_of_rise_c_per_min is None
            else f"{item.rate_of_rise_c_per_min:+.3f}",
            ", ".join(item.signals) if item.signals else "-",
        )
        for item in assessments
    ]
    widths = [
        max(len(headers[idx]), *(len(row[idx]) for row in rows))
        for idx in range(len(headers))
    ]
    lines = [
        "  ".join(
            headers[idx].ljust(widths[idx]) for idx in range(len(headers))
        ).rstrip(),
        "  ".join("-" * widths[idx] for idx in range(len(headers))),
    ]
    lines.extend(
        "  ".join(
            row[idx].ljust(widths[idx]) for idx in range(len(headers))
        ).rstrip()
        for row in rows
    )

    alert_count = sum(1 for item in assessments if item.alert)
    critical_count = sum(1 for item in assessments if item.level == "critical")
    elevated_count = sum(1 for item in assessments if item.level == "elevated")
    lines.append("")
    lines.append(
        f"Screened {screened} reading(s): {alert_count} alert(s) "
        f"({critical_count} critical, {elevated_count} elevated)."
    )
    lines.append(
        "Note: Rule-based screening result only; confirm with independent sensors "
        "and an approved fire-safety system."
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="flare-hunt",
        description="Experimental fire-flare sensor screening from CSV time series.",
        epilog=_CLI_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("csv_file", type=Path, help="Path to sensor CSV file")
    parser.add_argument(
        "--format",
        choices=("json", "summary"),
        default="json",
        help="Output format (default: json)",
    )
    parser.add_argument(
        "--alerts-only",
        action="store_true",
        help="Only output assessments with alert=true (elevated or critical)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    args = parser.parse_args(argv)
    try:
        results = analyze_csv(args.csv_file)
    except (OSError, TypeError, ValueError) as exc:
        print(f"flare-hunt: {exc}", file=sys.stderr)
        return 2

    total_screened = len(results)
    if args.alerts_only:
        results = [item for item in results if item.alert]
    if args.format == "summary":
        print(format_summary(results, total_screened=total_screened))
    else:
        print(json.dumps([asdict(item) for item in results], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
