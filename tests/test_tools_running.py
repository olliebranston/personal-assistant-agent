"""Tests for the running tools (tools/running.py) — TOOL_CALLING_DESIGN.md §2.8."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import tools.running as running_tools
from storage.models import (
    EXERCISE_SET_DDL,
    GYM_SESSION_DDL,
    RUN_LOG_DDL,
    GymSession,
    RunLog,
    insert_run,
    insert_session,
)
from tools.running import (
    _MARATHON_PLAN,
    RACE_DATE,
    TOOL_SCHEMAS,
    build_training_week,
    get_recent_runs_tool,
    get_training_week,
    get_weekly_running_summary,
    log_run,
    plan_week_for,
)


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(GYM_SESSION_DDL)
    conn.execute(EXERCISE_SET_DDL)
    conn.execute(RUN_LOG_DDL)
    conn.commit()
    return conn


# ── log_run ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_log_run_computes_pace_from_distance_and_duration():
    conn = _make_conn()

    result = await log_run(conn, run_type="tempo", distance_km=5.0, duration_min=25.0)

    assert result["logged"] is True
    assert result["distance_km"] == 5.0
    assert result["duration_min"] == 25.0
    assert result["avg_pace_per_km"] == "5:00/km"


@pytest.mark.asyncio
async def test_log_run_without_distance_or_duration_has_no_pace():
    conn = _make_conn()

    result = await log_run(conn, run_type="run-strength", notes="prehab session")

    assert result["logged"] is True
    assert result["avg_pace_per_km"] is None


@pytest.mark.asyncio
async def test_log_run_creates_todays_gym_session_as_run_type():
    conn = _make_conn()

    result = await log_run(conn, run_type="easy", distance_km=5.0, duration_min=30.0)

    row = conn.execute("SELECT * FROM gym_sessions WHERE id = ?", (result["session_id"],)).fetchone()
    assert row["session_type"] == "run"
    assert row["date"] == date.today().isoformat()


@pytest.mark.asyncio
async def test_log_run_appends_to_already_open_session_today():
    conn = _make_conn()

    first = await log_run(conn, run_type="easy", distance_km=5.0, duration_min=30.0)
    second = await log_run(conn, run_type="interval", distance_km=3.0, duration_min=15.0)

    assert second["session_id"] == first["session_id"]
    session_count = conn.execute("SELECT COUNT(*) AS c FROM gym_sessions").fetchone()["c"]
    assert session_count == 1


@pytest.mark.asyncio
async def test_log_run_does_not_join_todays_gym_session():
    # Ollie's rule (Oct 2026): a run and a gym session on the same day are
    # separate sessions, so the run still fills its own rotation slot.
    conn = _make_conn()
    conn.execute(
        "INSERT INTO gym_sessions (date, session_type, notes) VALUES (?, 'push', '')",
        (date.today().isoformat(),),
    )
    conn.commit()

    result = await log_run(conn, run_type="easy", distance_km=5.0, duration_min=30.0)

    row = conn.execute("SELECT * FROM gym_sessions WHERE id = ?", (result["session_id"],)).fetchone()
    assert row["session_type"] == "run"
    session_count = conn.execute("SELECT COUNT(*) AS c FROM gym_sessions").fetchone()["c"]
    assert session_count == 2


# ── get_recent_runs ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_recent_runs_filters_by_type():
    conn = _make_conn()
    await log_run(conn, run_type="easy", distance_km=5.0, duration_min=30.0)
    await log_run(conn, run_type="race", distance_km=5.0, duration_min=24.5)

    result = await get_recent_runs_tool(conn, run_type="race")

    assert len(result["runs"]) == 1
    assert result["runs"][0]["run_type"] == "race"


@pytest.mark.asyncio
async def test_get_recent_runs_returns_newest_first():
    conn = _make_conn()
    await log_run(conn, run_type="easy", distance_km=5.0, duration_min=30.0)
    await log_run(conn, run_type="tempo", distance_km=6.0, duration_min=32.0)

    result = await get_recent_runs_tool(conn)

    assert [r["run_type"] for r in result["runs"]] == ["tempo", "easy"]


# ── get_weekly_running_summary ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_weekly_running_summary_counts_this_week_only():
    conn = _make_conn()
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    last_week = week_start - timedelta(days=1)

    conn.execute(
        "INSERT INTO run_logs (date, run_type, distance_km, duration_min) VALUES (?, ?, ?, ?)",
        (week_start.isoformat(), "easy", 5.0, 30.0),
    )
    conn.execute(
        "INSERT INTO run_logs (date, run_type, distance_km, duration_min) VALUES (?, ?, ?, ?)",
        (last_week.isoformat(), "long", 15.0, 90.0),
    )
    conn.commit()

    result = await get_weekly_running_summary(conn)

    assert result["week_start"] == week_start.isoformat()
    assert result["run_count"] == 1
    assert result["total_distance_km"] == 5.0
    assert result["sessions_by_type"] == {"easy": 1}


# ── London Marathon 2027 plan + get_training_week ────────────────────────────

def _log_run_on(conn, day: date, km: float, run_type: str = "long") -> None:
    insert_run(conn, RunLog(date=day.isoformat(), run_type=run_type, distance_km=km,
                            duration_min=None, avg_pace_sec_per_km=None, perceived_effort=None, notes=""))


def _sunday_of(week_no: int) -> date:
    return date(2026, 12, 7) + timedelta(weeks=week_no - 1, days=6)


def test_every_plan_row_total_matches_its_runs():
    for week in _MARATHON_PLAN:
        if week["total_km"] is None:
            continue
        run_km = sum(r["km"] for r in week["runs"].values() if r)
        assert run_km == week["total_km"], f"week {week['week']}"


def test_plan_is_20_consecutive_weeks_ending_race_week():
    assert len(_MARATHON_PLAN) == 20
    assert [w["week"] for w in _MARATHON_PLAN] == list(range(1, 21))
    assert plan_week_for(date(2026, 12, 7))["week"] == 1
    assert plan_week_for(date(2026, 12, 7))["start"].weekday() == 0
    assert plan_week_for(RACE_DATE)["week"] == 20
    assert RACE_DATE.weekday() == 6
    assert plan_week_for(RACE_DATE)["runs"]["sun"]["race"] is True


def test_outside_the_plan_is_not_in_plan():
    conn = _make_conn()
    assert build_training_week(conn, date(2026, 12, 6))["in_plan"] is False
    after = build_training_week(conn, date(2027, 4, 26))
    assert after["in_plan"] is False
    assert "first_week" not in after


def test_before_the_plan_starts_week_1_is_included():
    conn = _make_conn()
    result = build_training_week(conn, date(2026, 12, 6))
    assert result["first_week"]["week"] == 1
    assert result["first_week"]["days"][1]["run"]["session"] == "5km easy"


def test_week_7_has_a_saturday_time_trial_and_no_bike_ride():
    conn = _make_conn()
    week = build_training_week(conn, date(2027, 1, 20))
    assert week["week"] == 7
    saturday = week["days"][5]
    assert "time trial" in saturday["run"]["session"]
    assert saturday["gym"] == "No gym — time trial day"


def test_pre_january_weeks_have_no_monday_run():
    conn = _make_conn()
    for week_no in range(1, 5):
        week = build_training_week(conn, _sunday_of(week_no))
        assert week["days"][0]["run"] is None
    assert build_training_week(conn, _sunday_of(5))["days"][0]["run"]["km"] == 4


def test_race_week_has_no_circuits():
    conn = _make_conn()
    week = build_training_week(conn, date(2027, 4, 20))
    assert week["week"] == 20
    assert week["circuits"]["prescribed"] == 0
    assert week["circuits"]["addon"] is None
    assert not any(d["gym"].startswith("Circuit") for d in week["days"])


def test_lighter_week_has_one_circuit_on_tuesday_only():
    conn = _make_conn()
    week = build_training_week(conn, date(2027, 1, 20))
    assert week["days"][1]["gym"].startswith("Circuit")
    assert not week["days"][4]["gym"].startswith("Circuit")


def test_training_week_reports_logged_runs_and_sessions():
    conn = _make_conn()
    _log_run_on(conn, date(2026, 12, 8), 5.2, run_type="easy")
    insert_session(conn, GymSession(date="2026-12-08", session_type="circuit"))
    insert_session(conn, GymSession(date="2026-12-07", session_type="push"))

    week = build_training_week(conn, date(2026, 12, 9))

    assert week["logged_km"] == 5.2
    assert week["days"][1]["logged_runs"][0]["distance_km"] == 5.2
    assert week["days"][1]["logged_gym"] == ["circuit"]
    assert week["circuits"]["logged"] == 1
    assert week["upper"]["logged"] == 1
    assert week["target_pace"]["pace"]


def test_long_run_on_plan_when_last_build_week_completed():
    conn = _make_conn()
    _log_run_on(conn, _sunday_of(2), 8.0)
    rec = build_training_week(conn, _sunday_of(3))["long_run"]
    assert rec["recommended_km"] == 9
    assert rec["reason"] == "on plan"


def test_missed_long_run_repeats_last_completed_build_week_not_lighter_week():
    conn = _make_conn()
    _log_run_on(conn, _sunday_of(6), 14.0)   # completed
    _log_run_on(conn, _sunday_of(7), 10.0)   # lighter week — never the reference
    # week 8's 16km missed
    rec = build_training_week(conn, _sunday_of(9))["long_run"]
    assert rec["planned_km"] == 18
    assert rec["recommended_km"] == 14
    assert "week 8" in rec["reason"]


def test_missed_long_run_before_4_april_is_repeated():
    conn = _make_conn()
    _log_run_on(conn, _sunday_of(15), 26.0)
    # week 16's 22km missed
    rec = build_training_week(conn, _sunday_of(17))["long_run"]
    assert rec["recommended_km"] == 26
    assert rec["planned_km"] == 32


def test_missed_long_run_from_5_april_follows_the_plan():
    conn = _make_conn()
    _log_run_on(conn, _sunday_of(16), 22.0)
    # week 17's 32km (Sun 4 Apr) missed — taper carries on regardless
    rec = build_training_week(conn, date(2027, 4, 7))["long_run"]
    assert rec["recommended_km"] == 18
    assert "taper" in rec["reason"]


def test_long_run_with_no_history_follows_the_plan():
    conn = _make_conn()
    rec = build_training_week(conn, _sunday_of(5))["long_run"]
    assert rec["recommended_km"] == 12


def test_a_short_sunday_run_does_not_count_as_the_long_run():
    conn = _make_conn()
    _log_run_on(conn, _sunday_of(8), 10.0)   # well short of 16
    _log_run_on(conn, _sunday_of(6), 14.0)
    rec = build_training_week(conn, _sunday_of(9))["long_run"]
    assert rec["recommended_km"] == 14


def test_log_run_schema_accepts_hills_and_marathon_pace():
    log_run_schema = next(s for s in TOOL_SCHEMAS if s["function"]["name"] == "log_run")
    enum = log_run_schema["function"]["parameters"]["properties"]["run_type"]["enum"]
    assert "hills" in enum and "marathon_pace" in enum


class _ClockInWeek3(datetime):
    @classmethod
    def now(cls, tz=None):
        instant = datetime(2026, 12, 23, 7, 0, tzinfo=ZoneInfo("Europe/London"))
        return instant.astimezone(tz) if tz is not None else instant


@pytest.mark.asyncio
async def test_get_training_week_uses_london_date_and_offset(monkeypatch):
    monkeypatch.setattr(running_tools, "datetime", _ClockInWeek3)
    conn = _make_conn()

    assert (await get_training_week(conn))["week"] == 3
    assert (await get_training_week(conn, week_offset=1))["week"] == 4
    assert (await get_training_week(conn, week_offset=-3))["in_plan"] is False


def test_saturday_is_rest_outside_time_trial_weeks():
    conn = _make_conn()
    assert build_training_week(conn, date(2026, 12, 9))["days"][5]["gym"] == "Rest"


def test_every_run_is_essential_with_its_own_pace():
    conn = _make_conn()
    week1 = build_training_week(conn, date(2026, 12, 9))
    tue, thu, sun = week1["days"][1]["run"], week1["days"][3]["run"], week1["days"][6]["run"]
    assert tue["priority"] == thu["priority"] == sun["priority"] == "essential"
    assert "zone 2" in tue["pace"] and "5:17" not in tue["pace"]
    assert sun["pace"] == "roughly 6:00-6:30/km"
    assert thu["optional_extras"] == "strides"
    assert tue["optional_extras"] is None

    week13 = build_training_week(conn, date(2027, 3, 2))
    assert "TP (5:17/km)" in week13["days"][1]["run"]["pace"]
    assert "TP" in week13["days"][6]["run"]["pace"]
    assert "5:17" not in week13["days"][3]["run"]["pace"]

    week14 = build_training_week(conn, date(2027, 3, 9))
    assert week14["days"][6]["run"]["pace"] is None  # the half: race effort
    assert "race pace" in week14["target_pace"]["use"]


def test_first_circuit_of_the_week_is_key_and_upper_is_optional():
    conn = _make_conn()
    days = build_training_week(conn, date(2026, 12, 9))["days"]
    assert days[1]["gym"].endswith("key session")
    assert days[4]["gym"].endswith("optional")
    assert days[0]["gym"].endswith("optional") and days[2]["gym"].endswith("optional")
    lighter = build_training_week(conn, date(2027, 1, 20))["days"]
    assert lighter[1]["gym"].endswith("key session")
