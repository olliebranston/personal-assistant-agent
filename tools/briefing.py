"""Morning briefing tool — §2.6 of TOOL_CALLING_DESIGN.md.

get_morning_briefing_data assembles all data for the morning briefing in one
shot, calling the existing tool functions directly (not via the registry).
Each source is wrapped so a failure in one doesn't abort the rest.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta

import config
from services.meal_helpers import CALORIE_TARGETS, PROTEIN_TARGET_G
from tools.calendar import get_today_calendar_summary
from tools.gym import get_last_session, get_next_session_type
from tools.meal import get_daily_macros
from tools.news import get_news
from tools.running import UPPER_LABELS, build_training_week, circuit_label, plan_week_for

logger = logging.getLogger(__name__)

_TZ = config.TZ

_DEFAULT_NUTRITION = {
    "yesterday_protein_g": 0.0,
    "yesterday_kcal": 0.0,
    "yesterday_protein_target_g": PROTEIN_TARGET_G,
    "yesterday_kcal_target": CALORIE_TARGETS["rest"],
    "today_kcal_target": CALORIE_TARGETS["rest"],
    "is_training_day": False,
}

_DEFAULT_GYM = {
    "next_session_type": "push",
    "last_session_type": None,
    "days_since_last_session": None,
}

_DEFAULT_HORSES = {"rate_limited": False, "entries": {}}


def _gym_today(due: dict, plan_label: str, week: dict) -> str:
    """Today's gym line: the quota-aware session from get_next_session_type
    (so a missed Monday push shows up on Wednesday), falling back to the
    plan's label for the day on rest/bike/long-run days."""
    session_type = due.get("session_type")
    if session_type in UPPER_LABELS:
        return UPPER_LABELS[session_type]
    if session_type == "circuit":
        # The week's first circuit is the key one, even when made up on another day.
        return circuit_label(week, essential=(due.get("cycle_position") or "").startswith("circuit 1/"))
    if due.get("make_up"):
        return f"{plan_label} (or make up the missed {due['make_up']} session)"
    return plan_label


async def get_morning_briefing_data(conn: sqlite3.Connection) -> dict:
    """Assemble all data needed for the morning briefing. Never raises."""
    now = datetime.now(tz=_TZ)
    today = now.date()
    yesterday = (today - timedelta(days=1)).isoformat()

    # ── Calendar (today) ──────────────────────────────────────────────────────
    calendar_today = await get_today_calendar_summary(conn, caller="get_morning_briefing_data")

    # ── News bundle (world + chelsea + horses) ────────────────────────────────
    world_headlines: list[dict] = []
    chelsea: list[dict] = []
    horses: dict = _DEFAULT_HORSES.copy()
    try:
        news_result = await get_news(conn)
        world_headlines = news_result.get("world", [])
        chelsea = [
            {
                "title": c["title"],
                "summary": c.get("summary"),
                "published_minutes_ago": c["published_minutes_ago"],
            }
            for c in news_result.get("chelsea", [])
        ]
        raw_horses = news_result.get("horses", _DEFAULT_HORSES)
        horses = {
            "rate_limited": raw_horses.get("rate_limited", False),
            "entries": {
                horse: today_races
                for horse, races in raw_horses.get("entries", {}).items()
                # Morning briefing only ever shows races happening today —
                # tomorrow's entries would be ambiguous without a date on
                # the line, so they're dropped here rather than displayed.
                if (today_races := [
                    {
                        "course": r.get("course", ""),
                        "off_time": r.get("off_time", ""),
                        "distance": r.get("distance", ""),
                        "going": r.get("going", ""),
                        "race_class": r.get("race_class", ""),
                    }
                    for r in races
                    if r.get("day_label") == "today"
                ])
            },
        }
    except Exception as exc:
        logger.warning("get_morning_briefing_data: news failed: %s", exc)

    # ── Gym ───────────────────────────────────────────────────────────────────
    gym: dict = _DEFAULT_GYM.copy()
    gym_due: dict = {}
    try:
        next_result = await get_next_session_type(conn)
        gym_due = next_result
        next_type = next_result.get("session_type", "push")
        last_result = await get_last_session(conn, next_type)
        if last_result.get("found") and last_result.get("date"):
            days_since = (today - date.fromisoformat(last_result["date"])).days
            gym = {
                "next_session_type": next_type,
                "last_session_type": next_type,
                "days_since_last_session": days_since,
            }
        else:
            gym = {
                "next_session_type": next_type,
                "last_session_type": None,
                "days_since_last_session": None,
            }
    except Exception as exc:
        logger.warning("get_morning_briefing_data: gym failed: %s", exc)

    # ── Marathon plan (today) ────────────────────────────────────────────────
    training: dict = {"in_plan": False}
    try:
        week = build_training_week(conn, today)
        if week["in_plan"]:
            day = week["days"][today.weekday()]
            training = {
                "in_plan": True,
                "week": week["week"],
                "of_weeks": week["of_weeks"],
                "lighter_week": week["lighter_week"],
                "run": day["run"],
                "long_run": week["long_run"] if today.weekday() == 6 else None,
                "gym": _gym_today(gym_due, day["gym"], plan_week_for(today)),
                "target_pace": week["target_pace"]["pace"],
            }
    except Exception as exc:
        logger.warning("get_morning_briefing_data: training plan failed: %s", exc)

    # ── Nutrition (yesterday totals + today targets) ──────────────────────────
    nutrition: dict = _DEFAULT_NUTRITION.copy()
    try:
        yesterday_macros = await get_daily_macros(conn, date=yesterday)
        today_macros = await get_daily_macros(conn)
        nutrition = {
            "yesterday_protein_g": yesterday_macros.get("protein_g", 0.0),
            "yesterday_kcal": yesterday_macros.get("kcal", 0.0),
            "yesterday_protein_target_g": yesterday_macros.get("protein_target", PROTEIN_TARGET_G),
            "yesterday_kcal_target": yesterday_macros.get("kcal_target", CALORIE_TARGETS["rest"]),
            "today_kcal_target": today_macros.get("kcal_target", CALORIE_TARGETS["rest"]),
            "is_training_day": today_macros.get("is_weights_day", False),
        }
    except Exception as exc:
        logger.warning("get_morning_briefing_data: nutrition failed: %s", exc)

    return {
        "date": today.isoformat(),
        "day_name": now.strftime("%A"),
        "calendar_today": calendar_today,
        "world_headlines": world_headlines,
        "gym": gym,
        "training": training,
        "nutrition": nutrition,
        "chelsea": chelsea,
        "horses": horses,
    }


TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_morning_briefing_data",
            "description": (
                "Fetch all morning briefing data in one call: today's calendar events, "
                "world news headlines, Chelsea FC news, horse racing entries for Ollie's "
                "horses, gym next session type and days since last session, today's marathon-"
                "plan run and gym session (training), and yesterday's "
                "nutrition totals vs targets. Call this when Ollie asks for his briefing, "
                "morning update, or daily summary."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
]
