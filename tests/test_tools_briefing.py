"""Tests for the morning briefing tool (tools/briefing.py) — §2.6."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from storage.models import (
    EXERCISE_SET_DDL,
    FOOD_LOG_DDL,
    GYM_SESSION_DDL,
    MEAL_PLAN_DDL,
    RUN_LOG_DDL,
    WEIGHT_LOG_DDL,
)
import tools.briefing as briefing_module
import tools.calendar as calendar_tools
import tools.news as news_tools
from tools.briefing import _gym_today, get_morning_briefing_data
from tools.running import plan_week_for


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(GYM_SESSION_DDL)
    conn.execute(EXERCISE_SET_DDL)
    conn.execute(FOOD_LOG_DDL)
    conn.execute(WEIGHT_LOG_DDL)
    conn.execute(MEAL_PLAN_DDL)
    conn.commit()
    return conn


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value
    return _inner


def _async_raise(exc):
    async def _inner(*args, **kwargs):
        raise exc
    return _inner


# ── Fixtures ─────────────────────────────────────────────────────────────────

MOCK_CALENDAR = {
    "events": [
        {
            "summary": "Team standup",
            "start": "2026-06-17T09:00:00+01:00",
            "end": "2026-06-17T09:30:00+01:00",
            "location": "Zoom",
            "all_day": False,
            "calendar": "Social",
        }
    ]
}

MOCK_NEWS = {
    "chelsea": [
        {
            "title": "Chelsea sign new striker",
            "summary": "Big news.",
            "published_minutes_ago": 90,
            "link": "https://bbc.co.uk/1",
        }
    ],
    "world": [
        {"title": "World headline", "summary": "Something happened."}
    ],
    "horses": {
        "rate_limited": False,
        "entries": {
            "Astrazar": [
                {
                    "course": "Ascot",
                    "day_label": "today",
                    "off_time": "14:30",
                    "distance": "1m2f",
                    "going": "Good",
                    "race_class": "Class 4",
                    "jockey": "J Smith",
                    "form": "21-3",
                }
            ]
        },
    },
    "today_calendar": [],
}


# ── Tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_morning_briefing_data_returns_all_expected_fields(monkeypatch):
    conn = _make_conn()
    monkeypatch.setattr(calendar_tools, "get_service", lambda: MagicMock(
        **{
            "calendarList.return_value.list.return_value.execute.return_value": {"items": []},
            "events.return_value.list.return_value.execute.return_value": {
                "items": [
                    {
                        "summary": "Team standup",
                        "start": {"dateTime": "2026-06-17T09:00:00+01:00"},
                        "end": {"dateTime": "2026-06-17T09:30:00+01:00"},
                        "location": "Zoom",
                    }
                ]
            },
        }
    ))
    monkeypatch.setattr(news_tools.news_svc, "fetch_chelsea_items", _async_return([]))
    monkeypatch.setattr(news_tools.news_svc, "fetch_world_news_items", _async_return(
        [{"title": "World headline", "summary": "Detail.", "published": 0, "link": ""}]
    ))
    monkeypatch.setattr(news_tools.news_svc, "fetch_all_horse_items", _async_return({}))

    result = await get_morning_briefing_data(conn)

    assert "date" in result
    assert "day_name" in result
    assert "calendar_today" in result
    assert "world_headlines" in result
    assert "gym" in result
    assert "nutrition" in result
    assert "chelsea" in result
    assert "horses" in result

    gym = result["gym"]
    assert "next_session_type" in gym
    assert "last_session_type" in gym
    assert "days_since_last_session" in gym

    nutrition = result["nutrition"]
    assert "yesterday_protein_g" in nutrition
    assert "yesterday_kcal" in nutrition
    assert "yesterday_protein_target_g" in nutrition
    assert "yesterday_kcal_target" in nutrition
    assert "today_kcal_target" in nutrition
    assert "is_training_day" in nutrition

    horses = result["horses"]
    assert "rate_limited" in horses
    assert "entries" in horses


@pytest.mark.asyncio
async def test_yesterday_nutrition_fetched_for_correct_date(monkeypatch):
    conn = _make_conn()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    food_logs_inserted = []

    async def _mock_get_daily_macros(c, date=None):
        food_logs_inserted.append(date)
        return {
            "protein_g": 185.0,
            "kcal": 2700.0,
            "protein_target": 230,
            "kcal_target": 2950,
            "is_weights_day": False,
        }

    monkeypatch.setattr(briefing_module, "get_daily_macros", _mock_get_daily_macros)
    monkeypatch.setattr(calendar_tools, "get_calendar_events", _async_return({"error": "calendar_unavailable"}))
    monkeypatch.setattr(briefing_module, "get_news", _async_return(
        {"chelsea": [], "world": [], "horses": {"rate_limited": False, "entries": {}}, "today_calendar": []}
    ))
    monkeypatch.setattr(briefing_module, "get_next_session_type", _async_return({"session_type": "push", "cycle_position": "1/3"}))
    monkeypatch.setattr(briefing_module, "get_last_session", _async_return({"found": False, "date": None, "session_type": "push", "exercises": []}))

    result = await get_morning_briefing_data(conn)

    assert result["nutrition"]["yesterday_protein_g"] == 185.0
    assert result["nutrition"]["yesterday_kcal"] == 2700.0
    assert yesterday in food_logs_inserted


@pytest.mark.asyncio
async def test_horses_filtered_to_today_only(monkeypatch):
    conn = _make_conn()

    monkeypatch.setattr(calendar_tools, "get_calendar_events", _async_return({"error": "calendar_unavailable"}))
    monkeypatch.setattr(briefing_module, "get_news", _async_return({
        "chelsea": [],
        "world": [],
        "horses": {
            "rate_limited": False,
            "entries": {
                # Runs today AND tomorrow — only the today race should survive.
                "Astrazar": [
                    {"course": "Ascot", "day_label": "today", "off_time": "14:30",
                     "distance": "1m2f", "going": "Good", "race_class": "Class 4"},
                    {"course": "York", "day_label": "tomorrow", "off_time": "15:00",
                     "distance": "1m", "going": "Soft", "race_class": "Class 3"},
                ],
                # Only racing tomorrow — should disappear entirely.
                "Magnatura": [
                    {"course": "Newmarket", "day_label": "tomorrow", "off_time": "13:00",
                     "distance": "7f", "going": "Good", "race_class": "Class 2"},
                ],
            },
        },
        "today_calendar": [],
    }))
    monkeypatch.setattr(briefing_module, "get_next_session_type", _async_return({"session_type": "push", "cycle_position": "1/3"}))
    monkeypatch.setattr(briefing_module, "get_last_session", _async_return({"found": False, "date": None, "session_type": "push", "exercises": []}))

    result = await get_morning_briefing_data(conn)

    entries = result["horses"]["entries"]
    assert set(entries.keys()) == {"Astrazar"}
    assert len(entries["Astrazar"]) == 1
    assert entries["Astrazar"][0]["course"] == "Ascot"
    assert "day_label" not in entries["Astrazar"][0]


@pytest.mark.asyncio
async def test_source_failure_returns_safe_defaults(monkeypatch):
    conn = _make_conn()

    monkeypatch.setattr(calendar_tools, "get_calendar_events", _async_raise(RuntimeError("calendar down")))
    monkeypatch.setattr(briefing_module, "get_news", _async_raise(RuntimeError("news down")))
    monkeypatch.setattr(briefing_module, "get_next_session_type", _async_raise(RuntimeError("gym down")))
    monkeypatch.setattr(briefing_module, "get_last_session", _async_raise(RuntimeError("gym down")))
    monkeypatch.setattr(briefing_module, "get_daily_macros", _async_raise(RuntimeError("nutrition down")))

    result = await get_morning_briefing_data(conn)

    assert result["calendar_today"] == []
    assert result["world_headlines"] == []
    assert result["chelsea"] == []
    assert result["horses"] == {"rate_limited": False, "entries": {}}
    assert result["gym"]["next_session_type"] == "push"
    assert result["gym"]["last_session_type"] is None
    assert result["gym"]["days_since_last_session"] is None
    assert result["nutrition"]["yesterday_protein_g"] == 0.0
    assert result["nutrition"]["is_training_day"] is False


# ── Marathon plan in the briefing ────────────────────────────────────────────


class _TuesdayWeek1(datetime):
    @classmethod
    def now(cls, tz=None):
        instant = datetime(2026, 12, 8, 6, 30, tzinfo=ZoneInfo("Europe/London"))
        return instant.astimezone(tz) if tz is not None else instant


@pytest.mark.asyncio
async def test_briefing_includes_todays_plan_run_and_gym(monkeypatch):
    conn = _make_conn()
    conn.execute(RUN_LOG_DDL)
    monkeypatch.setattr(briefing_module, "datetime", _TuesdayWeek1)
    monkeypatch.setattr(calendar_tools, "get_calendar_events", _async_return({"error": "calendar_unavailable"}))
    monkeypatch.setattr(briefing_module, "get_news", _async_return(
        {"chelsea": [], "world": [], "horses": {"rate_limited": False, "entries": {}}, "today_calendar": []}
    ))
    monkeypatch.setattr(briefing_module, "get_next_session_type", _async_return(
        {"session_type": "circuit", "cycle_position": "circuit 1/2 this week", "make_up": None}
    ))
    monkeypatch.setattr(briefing_module, "get_last_session", _async_return(
        {"found": False, "date": None, "session_type": "circuit", "exercises": []}
    ))

    result = await get_morning_briefing_data(conn)

    training = result["training"]
    assert training["in_plan"] is True
    assert training["week"] == 1
    assert training["run"]["km"] == 5
    assert training["gym"].startswith("Circuit — 2 rounds")
    assert training["long_run"] is None


def test_gym_today_prefers_the_quota_aware_session():
    week = plan_week_for(date(2026, 12, 9))
    assert _gym_today({"session_type": "push"}, "Upper B (pull) + core — optional", week) == (
        "Upper A (push) + core — optional"
    )
    assert _gym_today({"session_type": "rest", "make_up": "pull"}, "Rest", week) == (
        "Rest (or make up the missed pull session)"
    )
    assert _gym_today({"session_type": "rest", "make_up": None}, "Rest", week) == "Rest"


def test_gym_today_marks_only_the_weeks_first_circuit_as_key():
    week = plan_week_for(date(2026, 12, 9))
    first = _gym_today({"session_type": "circuit", "cycle_position": "circuit 1/2 this week"}, "Rest", week)
    second = _gym_today({"session_type": "circuit", "cycle_position": "circuit 2/2 this week"}, "Rest", week)
    assert first.endswith("key session")
    assert second.endswith("optional")


class _FakeNow:
    def strftime(self, fmt):
        return "Sunday 13 Dec"


def test_fallback_briefing_text_shows_plan_lines(monkeypatch):
    import bot.scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "datetime", SimpleNamespace(
        datetime=SimpleNamespace(now=lambda tz=None: _FakeNow())
    ))
    data = {
        "training": {
            "in_plan": True, "week": 1, "of_weeks": 20, "lighter_week": False,
            "run": {"km": 7, "session": "7km long run, easy"},
            "long_run": {"planned_km": 7, "recommended_km": 7, "reason": "on plan"},
            "gym": "No gym — long run day", "target_pace": "5:17/km",
        },
    }

    text = scheduler_module._deterministic_briefing(data)

    assert "Marathon plan week 1/20." in text
    assert "Run: 7km long run, easy." in text
    assert "Gym: No gym — long run day." in text


def test_fallback_briefing_text_shows_adjusted_long_run(monkeypatch):
    import bot.scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "datetime", SimpleNamespace(
        datetime=SimpleNamespace(now=lambda tz=None: _FakeNow())
    ))
    data = {
        "training": {
            "in_plan": True, "week": 9, "of_weeks": 20, "lighter_week": False,
            "run": {"km": 18, "session": "18km long run, easy"},
            "long_run": {"planned_km": 18, "recommended_km": 14, "reason": "week 8 missed"},
            "gym": "No gym — long run day", "target_pace": "5:17/km",
        },
    }

    text = scheduler_module._deterministic_briefing(data)

    assert "Run: 14km long run instead of 18km — week 8 missed." in text


# ── Sunday week-ahead message ────────────────────────────────────────────────


def _plan_conn() -> sqlite3.Connection:
    conn = _make_conn()
    conn.execute(RUN_LOG_DDL)
    return conn


def test_week_ahead_lists_runs_paces_priorities_and_commute_options():
    from bot.scheduler import _week_ahead_text
    from tools.running import build_training_week

    text = _week_ahead_text(build_training_week(_plan_conn(), date(2026, 12, 14)))

    assert "marathon plan week 2/20" in text
    assert "RUNS (all essential)" in text
    assert "• Tue 15 Dec — 5km easy + 6 strides." in text
    assert "Strides optional." in text
    assert "5:17" not in text  # no TP session in week 2
    lines = text.splitlines()
    sunday = next(i for i, line in enumerate(lines) if line.startswith("• Sun 20 Dec"))
    tuesday = next(i for i, line in enumerate(lines) if line.startswith("• Tue 15 Dec"))
    assert "commute" in lines[tuesday + 1]
    assert "commute" not in lines[sunday + 1] if sunday + 1 < len(lines) else True
    assert "key session" in text and "— optional" in text


def test_week_ahead_shows_tp_only_on_tp_sessions():
    from bot.scheduler import _week_ahead_text
    from tools.running import build_training_week

    text = _week_ahead_text(build_training_week(_plan_conn(), date(2027, 3, 1)))

    tp_lines = [line for line in text.splitlines() if "5:17" in line]
    assert tp_lines and all("TP" in line for line in tp_lines)
    thursday = next(line for line in text.splitlines() if line.startswith("• Thu 4 Mar"))
    assert "5:17" not in thursday


def test_week_ahead_shows_an_adjusted_long_run():
    from bot.scheduler import _week_ahead_text
    from storage.models import RunLog, insert_run
    from tools.running import build_training_week

    conn = _plan_conn()
    insert_run(conn, RunLog(date="2027-01-17", run_type="long", distance_km=14.0, duration_min=None,
                            avg_pace_sec_per_km=None, perceived_effort=None, notes=""))
    # week 8's 16km (Sun 31 Jan) missed

    text = _week_ahead_text(build_training_week(conn, date(2027, 2, 1)))

    assert "14km long run instead of 18km" in text


class _SundayEvening(datetime):
    instant = datetime(2026, 12, 13, 18, 0, tzinfo=ZoneInfo("Europe/London"))

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz is not None else cls.instant


@pytest.mark.asyncio
async def test_sunday_week_ahead_sends_next_weeks_plan(monkeypatch):
    import datetime as real_datetime

    import bot.scheduler as scheduler_module

    sent = []

    async def _send(bot, uid, text):
        sent.append(text)

    monkeypatch.setattr(scheduler_module, "get_connection", _plan_conn)
    monkeypatch.setattr(scheduler_module, "send_formatted", _send)
    monkeypatch.setattr(scheduler_module, "datetime", SimpleNamespace(
        datetime=_SundayEvening, timedelta=real_datetime.timedelta, date=real_datetime.date,
    ))

    _SundayEvening.instant = datetime(2026, 12, 13, 18, 0, tzinfo=ZoneInfo("Europe/London"))
    await scheduler_module._sunday_week_ahead(SimpleNamespace(bot=None))
    assert len(sent) == 1 and "week 2/20" in sent[0]

    _SundayEvening.instant = datetime(2027, 4, 25, 18, 0, tzinfo=ZoneInfo("Europe/London"))
    await scheduler_module._sunday_week_ahead(SimpleNamespace(bot=None))
    assert len(sent) == 1  # race day: no week ahead after the plan
