"""Tests for Flare-Hunt's transparent sensor screening prototype."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from flare_hunt import (
    Reading,
    analyze_csv,
    analyze_readings,
    format_summary,
    main,
    score_reading,
)


def reading(
    sensor_id: str = "A",
    minutes: float = 0,
    temp: float = 25.0,
    smoke: float = 0.0,
    co: float = 0.0,
    flame: bool = False,
) -> Reading:
    return Reading(
        sensor_id=sensor_id,
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc)
        + timedelta(minutes=minutes),
        temperature_c=temp,
        smoke_index=smoke,
        co_ppm=co,
        flame_signal=flame,
    )


def test_normal_readings_do_not_raise_alert() -> None:
    result = score_reading(reading(), None)

    assert result.level == "normal"
    assert result.alert is False
    assert result.score == 0
    assert result.signals == ()


def test_multiple_independent_signals_raise_critical_screening_level() -> None:
    result = score_reading(
        reading(temp=75, smoke=0.8, co=55, flame=True),
        rate_of_rise_c_per_min=9.0,
    )

    assert result.level == "critical"
    assert result.alert is True
    assert result.score == 100
    assert "flame_sensor_active" in result.signals


@pytest.mark.parametrize(
    ("kwargs", "rate", "expected_score", "expected_level", "expected_alert"),
    [
        ({"temp": 54.99}, None, 0, "normal", False),
        ({"temp": 55.0}, None, 20, "normal", False),
        ({"temp": 70.0}, None, 35, "watch", False),
        ({"smoke": 0.35, "co": 25.0}, None, 25, "watch", False),
        ({"temp": 55.0, "smoke": 0.65}, None, 45, "elevated", True),
        ({"temp": 70.0, "smoke": 0.65, "co": 25.0}, None, 70, "critical", True),
        ({"temp": 25.0}, 3.999, 0, "normal", False),
        ({"temp": 25.0}, 4.0, 20, "normal", False),
        ({"temp": 25.0}, 8.0, 30, "watch", False),
        ({"temp": 25.0}, -5.0, 0, "normal", False),
    ],
)
def test_scoring_threshold_boundaries(
    kwargs: dict[str, Any],
    rate: float | None,
    expected_score: int,
    expected_level: str,
    expected_alert: bool,
) -> None:
    result = score_reading(reading(**kwargs), rate)

    assert result.score == expected_score
    assert result.level == expected_level
    assert result.alert is expected_alert


def test_temperature_rate_of_rise_is_calculated_per_sensor() -> None:
    results = analyze_readings(
        [
            reading("A", 0, temp=30),
            reading("A", 1, temp=39),
            reading("B", 0, temp=20),
            reading("B", 1, temp=21),
        ]
    )

    a_last = next(
        item
        for item in results
        if item.sensor_id == "A" and item.rate_of_rise_c_per_min is not None
    )
    b_last = next(
        item
        for item in results
        if item.sensor_id == "B" and item.rate_of_rise_c_per_min is not None
    )

    assert a_last.rate_of_rise_c_per_min == 9.0
    assert b_last.rate_of_rise_c_per_min == 1.0


@pytest.mark.parametrize(
    ("start_temp", "end_temp", "delta_seconds", "expected_rate", "expected_signal"),
    [
        (15.4, 19.4, 60, 4.0, "elevated_temperature_rise"),
        (15.4, 23.4, 60, 8.0, "rapid_temperature_rise"),
        (20.0, 22.4, 18, 8.0, "rapid_temperature_rise"),
    ],
)
def test_rate_of_rise_avoids_float_subtraction_threshold_drift(
    start_temp: float,
    end_temp: float,
    delta_seconds: int,
    expected_rate: float,
    expected_signal: str,
) -> None:
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    results = analyze_readings(
        [
            Reading("A", t0, start_temp, 0.0, 0.0, False),
            Reading(
                "A",
                t0 + timedelta(seconds=delta_seconds),
                end_temp,
                0.0,
                0.0,
                False,
            ),
        ]
    )

    assert results[1].rate_of_rise_c_per_min == expected_rate
    assert expected_signal in results[1].signals


def test_negative_zero_rate_of_rise_is_normalized() -> None:
    result = score_reading(reading(), rate_of_rise_c_per_min=-0.0001)

    assert result.rate_of_rise_c_per_min == 0.0
    assert str(result.rate_of_rise_c_per_min) == "0.0"


def test_duplicate_timestamp_for_one_sensor_is_rejected() -> None:
    with pytest.raises(ValueError, match="timestamps"):
        analyze_readings([reading("A", 0), reading("A", 0, temp=30)])


def test_duplicate_instant_across_different_timezones_is_rejected() -> None:
    utc_reading = Reading(
        sensor_id="A",
        timestamp=datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
        temperature_c=30.0,
        smoke_index=0.0,
        co_ppm=0.0,
        flame_signal=False,
    )
    ist_reading = Reading(
        sensor_id="A",
        timestamp=datetime.fromisoformat("2026-01-01T05:30:00+05:30"),
        temperature_c=35.0,
        smoke_index=0.0,
        co_ppm=0.0,
        flame_signal=False,
    )

    with pytest.raises(ValueError, match="duplicate"):
        analyze_readings([utc_reading, ist_reading])


def test_mixed_timezone_offsets_are_normalized_to_utc() -> None:
    first = reading("A", 0, temp=30)
    second = reading("A", 1, temp=39)
    second = Reading(
        sensor_id=second.sensor_id,
        timestamp=datetime.fromisoformat("2026-01-01T02:01:00+02:00"),
        temperature_c=second.temperature_c,
        smoke_index=second.smoke_index,
        co_ppm=second.co_ppm,
        flame_signal=second.flame_signal,
    )

    results = analyze_readings([first, second])

    assert results[0].timestamp == "2026-01-01T00:00:00+00:00"
    assert results[1].timestamp == "2026-01-01T00:01:00+00:00"
    assert results[1].rate_of_rise_c_per_min == 9.0


def test_score_reading_normalizes_utc_and_rejects_naive_timestamps() -> None:
    offset_reading = Reading(
        sensor_id=" A ",
        timestamp=datetime.fromisoformat("2026-01-01T02:00:00+02:00"),
        temperature_c=25.0,
        smoke_index=0.0,
        co_ppm=0.0,
        flame_signal=False,
    )
    scored = score_reading(offset_reading, None)
    assert scored.sensor_id == "A"
    assert scored.timestamp == "2026-01-01T00:00:00+00:00"

    naive = Reading(
        sensor_id="A",
        timestamp=datetime(2026, 1, 1, 0, 0),
        temperature_c=25.0,
        smoke_index=0.0,
        co_ppm=0.0,
        flame_signal=False,
    )
    with pytest.raises(ValueError, match="timezone offset"):
        score_reading(naive, None)


def test_timezone_naive_readings_are_rejected_consistently() -> None:
    naive = Reading(
        sensor_id="A",
        timestamp=datetime(2026, 1, 1, 0, 0),
        temperature_c=25.0,
        smoke_index=0.0,
        co_ppm=0.0,
        flame_signal=False,
    )

    with pytest.raises(ValueError, match="timezone offset"):
        analyze_readings([naive])


def test_csv_timezone_naive_timestamp_is_rejected_with_clear_error(
    tmp_path: Path,
) -> None:
    csv_file = tmp_path / "naive.csv"
    csv_file.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal\n"
        "A,2026-01-01T00:00:00,30,0.1,2,0\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="timezone offset"):
        analyze_csv(csv_file)


def test_sensor_values_are_range_and_type_checked() -> None:
    with pytest.raises(ValueError, match="smoke_index"):
        score_reading(reading(smoke=1.5), None)
    with pytest.raises(ValueError, match="smoke_index"):
        score_reading(reading(co=-1.0), None)
    with pytest.raises(ValueError, match="finite"):
        score_reading(reading(temp=float("nan")), None)
    with pytest.raises(ValueError, match="rate_of_rise_c_per_min"):
        score_reading(reading(), float("inf"))
    with pytest.raises(ValueError, match="sensor_id"):
        score_reading(reading(sensor_id="   "), None)

    bad_flame: Any = "false"
    with pytest.raises(TypeError, match="flame_signal"):
        score_reading(
            Reading(
                sensor_id="A",
                timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                temperature_c=25.0,
                smoke_index=0.0,
                co_ppm=0.0,
                flame_signal=bad_flame,
            ),
            None,
        )

    bad_temp: Any = True
    with pytest.raises(TypeError, match="numeric"):
        score_reading(
            Reading(
                sensor_id="A",
                timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                temperature_c=bad_temp,
                smoke_index=0.0,
                co_ppm=0.0,
                flame_signal=False,
            ),
            None,
        )


def test_csv_ingestion_and_output(tmp_path: Path) -> None:
    csv_file = tmp_path / "readings.csv"
    csv_file.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal\n"
        "A,2026-01-01T00:00:00Z,30,0.1,2,0\n"
        "A,2026-01-01T00:01:00Z,40,0.5,30,0\n",
        encoding="utf-8",
    )

    results = analyze_csv(csv_file)

    assert len(results) == 2
    assert results[1].rate_of_rise_c_per_min == 10.0
    assert results[1].score == 55
    assert results[1].level == "elevated"
    assert results[1].alert is True


def test_csv_handles_utf8_bom_subseconds_compact_offset_and_extra_named_columns(
    tmp_path: Path,
) -> None:
    csv_file = tmp_path / "bom.csv"
    csv_file.write_bytes(
        (
            "\ufeff sensor_id , timestamp , temperature_c , smoke_index , co_ppm , "
            "flame_signal , zone\n"
            "S1,2026-01-01T00:00:00.5Z,30,0.1,2,false,north\n"
            "S1,2026-01-01T05:31:00.500000123+0530,39,0.4,28,true,north\n"
        ).encode("utf-8")
    )

    results = analyze_csv(csv_file)

    assert len(results) == 2
    assert results[0].timestamp == "2026-01-01T00:00:00.500000+00:00"
    assert results[1].timestamp == "2026-01-01T00:01:00.500000+00:00"
    assert results[1].rate_of_rise_c_per_min == 9.0
    assert results[1].level == "critical"


def test_csv_rejects_truncated_rows_extra_cells_and_duplicate_headers(
    tmp_path: Path,
) -> None:
    truncated = tmp_path / "truncated.csv"
    truncated.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal\n"
        "A,2026-01-01T00:00:00Z,30,0.1,2\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="CSV line 2: missing columns flame_signal"):
        analyze_csv(truncated)

    extra = tmp_path / "extra.csv"
    extra.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal\n"
        "A,2026-01-01T00:00:00Z,30,0.1,2,0,SHIFTED\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="CSV line 2: row has extra columns"):
        analyze_csv(extra)

    duplicate_header = tmp_path / "dup_header.csv"
    duplicate_header.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal,temperature_c\n"
        "A,2026-01-01T00:00:00Z,30,0.1,2,0,99\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate columns: temperature_c"):
        analyze_csv(duplicate_header)


def test_csv_error_reports_actual_line_number_across_blank_lines(
    tmp_path: Path,
) -> None:
    csv_file = tmp_path / "blank_line.csv"
    csv_file.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal\n"
        "\n"
        "A,2026-01-01T00:00:00Z,30,1.5,2,0\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="CSV line 3: smoke_index"):
        analyze_csv(csv_file)


def test_empty_and_invalid_utf8_csv_are_rejected(tmp_path: Path) -> None:
    empty_data = tmp_path / "empty.csv"
    empty_data.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no sensor readings"):
        analyze_csv(empty_data)

    no_header = tmp_path / "blank.csv"
    no_header.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="header row"):
        analyze_csv(no_header)

    bad_utf8 = tmp_path / "binary.csv"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x00")
    with pytest.raises(ValueError, match="UTF-8"):
        analyze_csv(bad_utf8)


def test_bundled_sample_readings_end_to_end() -> None:
    sample_path = (
        Path(__file__).resolve().parent.parent / "data" / "sample_readings.csv"
    )

    results = analyze_csv(sample_path)

    assert [item.level for item in results] == [
        "normal",
        "normal",
        "elevated",
        "critical",
    ]
    assert [item.alert for item in results] == [False, False, True, True]
    assert [item.score for item in results] == [0, 20, 55, 100]
    assert [item.rate_of_rise_c_per_min for item in results] == [
        None,
        4.0,
        9.0,
        12.0,
    ]


def test_cli_json_summary_alerts_only_and_error_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sample_path = (
        Path(__file__).resolve().parent.parent / "data" / "sample_readings.csv"
    )

    assert main([str(sample_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 4
    assert payload[-1]["level"] == "critical"

    assert main(["--alerts-only", str(sample_path)]) == 0
    alerts_payload = json.loads(capsys.readouterr().out)
    assert len(alerts_payload) == 2
    assert all(item["alert"] is True for item in alerts_payload)

    assert main(["--format", "summary", "--alerts-only", str(sample_path)]) == 0
    summary_out = capsys.readouterr().out
    assert "Screened 4 reading(s): 2 alert(s) (1 critical, 1 elevated)." in summary_out
    assert "ELEVATED" in summary_out
    assert "CRITICAL" in summary_out

    assert "No matching assessments (4 readings screened)." in format_summary(
        [], total_screened=4
    )

    missing_file = tmp_path / "does_not_exist.csv"
    assert main([str(missing_file)]) == 2
    assert "flare-hunt:" in capsys.readouterr().err

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text(
        "sensor_id,timestamp,temperature_c,smoke_index,co_ppm,flame_signal\n"
        "A,2026-01-01T00:00:00Z,30\n",
        encoding="utf-8",
    )
    assert main([str(bad_csv)]) == 2
    assert "CSV line 2:" in capsys.readouterr().err

