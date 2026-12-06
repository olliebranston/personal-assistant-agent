"""Running tools — §2.8 of TOOL_CALLING_DESIGN.md.

Each tool is `async def tool_name(conn, **kwargs) -> dict`, JSON-serialisable,
and returns {"error": "..."} on failure instead of raising.

Structured run data (distance/duration/pace) lives in run_logs, separate
from exercise_sets — sets/reps there are INTEGER and don't fit a run.
Run-strength/prehab work (jump squats, Nordic curls, etc.) is logged
through the existing log_exercises/exercise_sets path instead, same as any
other gym exercise.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta

import config
from storage.models import (
    GymSession,
    RunLog,
    get_recent_runs,
    get_runs_between,
    get_sessions_between,
    insert_run,
    insert_session,
)

_TZ = config.TZ

logger = logging.getLogger(__name__)


# ── London Marathon 2027 plan (v3, agreed with Ollie Dec 2026) ───────────────
#
# Source of truth for the 20-week block — docs/context/Running-CONTEXT.md
# describes it, this is what Robin actually reads. Session text says "TP"
# rather than a number so the target pace lives in exactly one place
# (TARGET_PACE); after the half on Sun 14 Mar it gets reset from the result
# using the table in Running-CONTEXT.md — a one-line change here.

TARGET_PACE = {"pace": "5:17/km", "goal": "silver (sub-3:45)"}

RACE_DATE = date(2027, 4, 25)
_PLAN_START = date(2026, 12, 7)
# From the week of 5 Apr (week 18) the taper rules: a missed long run is
# never made up, so the long-run recommendation always follows the plan.
_NO_MAKE_UP_FROM_WEEK = 18
# A logged run counts as that week's long run once it covers this share of
# the planned distance — close enough that a slightly short run still counts.
_LONG_RUN_DONE_FRACTION = 0.9
UPPER_SESSIONS_PER_WEEK = 2

_CIRCUIT_ADDON = "optional: 2-3 sets of calf raises + step-ups or split squats after the circuit"

_PACES = {
    "easy_zone2": "by heart rate (zone 2), conversational — roughly 6:10-6:45/km",
    "long": "roughly 6:00-6:30/km",
    "fast_reps": "by effort until the week 7 time trial, then current 5k pace",
    "tempo": "comfortably hard; after the week 7 time trial, 5k pace + 20-25s/km",
}

_TRAINING_RULES = [
    "Missed long run: repeat the last completed one rather than jumping ahead "
    "(long_run.recommended_km already applies this). From Sun 4 Apr 2027 never "
    "make one up — carry on with the taper.",
    "Missed weekday run: skip it, don't make it up.",
    "Pain that changes Ollie's stride: stop, rest, don't make the session up. "
    "If it lasts more than a few days, suggest a physio.",
    "Gels on every training run of 20km or more, and in the half marathon.",
    "Race pacing: first 5km 5-10s/km slower than TP, hold TP to 32km, only push "
    "after that. Pace from the official km/mile markers, not the watch's "
    "average — watches read long in London.",
]


def _run(km: float, session: str, race: bool = False) -> dict:
    return {"km": km, "session": session, "race": race}


def _circuits(count: int, rounds: int, notes: str) -> dict:
    return {"count": count, "rounds": rounds, "notes": notes}


_FULL_CIRCUIT_NOTE = "Last round all-out on Tuesday only; Friday controlled"
_LIGHTER_CIRCUIT_NOTE = "Lighter week: Tuesday only"

# One dict per week. runs: mon/tue/thu/sat/sun -> _run(...) or None.
# total_km is checked against the runs by the test suite.
_MARATHON_PLAN: list[dict] = [
    {"week": 1, "lighter": False, "total_km": 17, "addons": True,
     "runs": {"mon": None, "tue": _run(5, "5km easy"), "thu": _run(5, "5km zone 2 + 4 strides"),
              "sat": None, "sun": _run(7, "7km long run, easy")},
     "circuits": _circuits(2, 2, "No jumps: bodyweight squats instead of jump squats")},
    {"week": 2, "lighter": False, "total_km": 19, "addons": True,
     "runs": {"mon": None, "tue": _run(5, "5km easy + 6 strides"), "thu": _run(6, "6km zone 2"),
              "sat": None, "sun": _run(8, "8km long run, easy")},
     "circuits": _circuits(2, 3, "Jump squats in 1 round only")},
    {"week": 3, "lighter": False, "total_km": 19, "addons": True,
     "runs": {"mon": None, "tue": _run(5, "5km easy"), "thu": _run(5, "5km zone 2"),
              "sat": None, "sun": _run(9, "9km long run, easy")},
     "circuits": _circuits(2, 3, "Controlled jumps. 1 circuit is fine over Christmas")},
    {"week": 4, "lighter": False, "total_km": 22, "addons": True,
     "runs": {"mon": None, "tue": _run(6, "6km incl. 6x1min brisk"), "thu": _run(6, "6km zone 2"),
              "sat": None, "sun": _run(10, "10km long run, easy")},
     "circuits": _circuits(2, 3, "Controlled jumps. 1 circuit is fine over New Year")},
    {"week": 5, "lighter": False, "total_km": 28, "addons": True,
     "runs": {"mon": _run(4, "4km easy"), "tue": _run(6, "6km incl. 8x1min brisk"),
              "thu": _run(6, "6km zone 2"), "sat": None, "sun": _run(12, "12km long run, easy")},
     "circuits": _circuits(2, 4, "Not all-out")},
    {"week": 6, "lighter": False, "total_km": 34, "addons": True,
     "runs": {"mon": _run(5, "5km easy"), "tue": _run(7, "7km incl. Primrose Hill hill reps, 6x60s"),
              "thu": _run(8, "8km zone 2"), "sat": None, "sun": _run(14, "14km long run, easy")},
     "circuits": _circuits(2, 4, "Not all-out")},
    {"week": 7, "lighter": True, "total_km": 29, "addons": True,
     "runs": {"mon": None, "tue": _run(6, "6km easy + strides"), "thu": _run(5, "5km zone 2"),
              "sat": _run(8, "8km incl. parkrun 5k time trial — resets the fast-rep and tempo paces"),
              "sun": _run(10, "10km long run, easy")},
     "circuits": _circuits(1, 3, _LIGHTER_CIRCUIT_NOTE)},
    {"week": 8, "lighter": False, "total_km": 38, "addons": True,
     "runs": {"mon": _run(5, "5km easy"), "tue": _run(8, "8km incl. 5x800m"),
              "thu": _run(9, "9km zone 2"), "sat": None, "sun": _run(16, "16km long run, easy")},
     "circuits": _circuits(2, 5, _FULL_CIRCUIT_NOTE)},
    {"week": 9, "lighter": False, "total_km": 43, "addons": True,
     "runs": {"mon": _run(6, "6km easy"), "tue": _run(9, "9km incl. 3x8min tempo"),
              "thu": _run(10, "10km zone 2"), "sat": None, "sun": _run(18, "18km long run, easy")},
     "circuits": _circuits(2, 5, _FULL_CIRCUIT_NOTE)},
    {"week": 10, "lighter": False, "total_km": 45, "addons": True,
     "runs": {"mon": _run(6, "6km easy"), "tue": _run(9, "9km incl. 5x1km at 5k-10k effort"),
              "thu": _run(10, "10km zone 2"), "sat": None,
              "sun": _run(20, "20km long run, easy — practise gels")},
     "circuits": _circuits(2, 5, _FULL_CIRCUIT_NOTE)},
    {"week": 11, "lighter": True, "total_km": 36, "addons": True,
     "runs": {"mon": None, "tue": _run(6, "6km easy + strides"), "thu": _run(8, "8km zone 2"),
              "sat": _run(8, "8km incl. parkrun 5k time trial — resets the fast-rep and tempo paces"),
              "sun": _run(14, "14km long run, easy")},
     "circuits": _circuits(1, 3, _LIGHTER_CIRCUIT_NOTE)},
    {"week": 12, "lighter": False, "total_km": 52, "addons": True,
     "runs": {"mon": _run(7, "7km easy"), "tue": _run(10, "10km incl. 3x10min tempo"),
              "thu": _run(12, "12km zone 2"), "sat": None,
              "sun": _run(23, "23km long run, easy — practise gels")},
     "circuits": _circuits(2, 5, _FULL_CIRCUIT_NOTE)},
    {"week": 13, "lighter": False, "total_km": 54, "addons": True,
     "runs": {"mon": _run(7, "7km easy"), "tue": _run(10, "10km incl. 30min at TP"),
              "thu": _run(12, "12km zone 2"), "sat": None,
              "sun": _run(25, "25km long run, last 5km at TP — practise gels")},
     "circuits": _circuits(2, 5, _FULL_CIRCUIT_NOTE)},
    {"week": 14, "lighter": True, "total_km": 39, "addons": True,
     "runs": {"mon": _run(5, "5km easy"), "tue": _run(7, "7km easy + strides"),
              "thu": _run(6, "6km zone 2"), "sat": None,
              "sun": _run(21, "Half marathon race (flat course) — the result sets TP; gels as on race day",
                          race=True)},
     "circuits": _circuits(1, 3, _LIGHTER_CIRCUIT_NOTE)},
    {"week": 15, "lighter": False, "total_km": 52, "addons": True,
     "runs": {"mon": _run(5, "5km easy"), "tue": _run(9, "9km easy — recovering from the half"),
              "thu": _run(12, "12km zone 2"), "sat": None,
              "sun": _run(26, "26km long run, easy — practise gels")},
     "circuits": _circuits(2, 3, "Controlled. Tuesday is 2 days after the half: "
                                 "keep that one to 2 controlled rounds")},
    {"week": 16, "lighter": False, "total_km": 54, "addons": True,
     "runs": {"mon": _run(8, "8km easy"), "tue": _run(11, "11km incl. 40min at TP"),
              "thu": _run(13, "13km zone 2"), "sat": None,
              "sun": _run(22, "22km long run incl. 10km at TP — practise gels")},
     "circuits": _circuits(2, 3, "Controlled")},
    {"week": 17, "lighter": False, "total_km": 60, "addons": True,
     "runs": {"mon": _run(7, "7km easy"), "tue": _run(11, "11km incl. 3x10min tempo"),
              "thu": _run(10, "10km zone 2"), "sat": None,
              "sun": _run(32, "32km long run, last 6km at TP — stop at 3h20 regardless. "
                              "Dress rehearsal: race kit, breakfast and gels")},
     "circuits": _circuits(2, 3, "Controlled")},
    {"week": 18, "lighter": False, "total_km": 42, "addons": False,
     "runs": {"mon": _run(6, "6km easy"), "tue": _run(9, "9km incl. 3x2km at TP"),
              "thu": _run(9, "9km zone 2"), "sat": None, "sun": _run(18, "18km long run, easy (taper)")},
     "circuits": _circuits(1, 2, "Light: Tuesday only")},
    {"week": 19, "lighter": False, "total_km": 32, "addons": False,
     "runs": {"mon": _run(5, "5km easy"), "tue": _run(8, "8km incl. 20min at TP"),
              "thu": _run(7, "7km zone 2"), "sat": None, "sun": _run(12, "12km long run, easy (taper)")},
     "circuits": _circuits(1, 2, "Light: Tuesday only")},
    {"week": 20, "lighter": False, "total_km": None, "addons": False,
     "runs": {"mon": None, "tue": _run(6, "6km incl. 12min at TP"), "thu": _run(4, "4km easy + strides"),
              "sat": None, "sun": _run(42.2, "RACE — London Marathon", race=True)},
     "circuits": _circuits(0, 0, "Race week: no circuits")},
]

_DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# Default gym week by weekday (Mon=0). "upper" resolves to push or pull,
# "circuit" only where that week's circuit count allows (Tuesday first).
GYM_WEEK: dict[int, str | None] = {0: "upper", 1: "circuit", 2: "upper", 3: None, 4: "circuit", 5: None, 6: None}


def plan_week_for(day: date) -> dict | None:
    """The _MARATHON_PLAN row whose Monday-Sunday week contains day, with its
    start date filled in — or None outside the 20-week block."""
    idx = (day - _PLAN_START).days // 7
    if not 0 <= idx < len(_MARATHON_PLAN):
        return None
    return {**_MARATHON_PLAN[idx], "start": _PLAN_START + timedelta(weeks=idx)}


def circuit_days(week: dict) -> set[int]:
    """Weekdays the week's circuits fall on: Tue+Fri for 2, Tue for 1, none for 0."""
    return {1, 4} if week["circuits"]["count"] >= 2 else {1} if week["circuits"]["count"] == 1 else set()


# Priorities (Ollie, Dec 2026): every run is essential, and so is the week's
# first circuit (injury-proofing). Upper-body gym, a second circuit, the
# circuit add-ons and strides are optional — the first things to drop on a
# busy week. Labels carry the priority so every consumer shows it.
UPPER_LABELS = {"push": "Upper A (push) + core — optional", "pull": "Upper B (pull) + core — optional"}


def circuit_label(week: dict, essential: bool = True) -> str:
    c = week["circuits"]
    priority = "key session" if essential else "optional"
    return f"Circuit — {c['rounds']} rounds, 45s on / 15s off ({c['notes']}) — {priority}"


def _gym_label(week: dict, weekday: int) -> str:
    if weekday in circuit_days(week):
        return circuit_label(week, essential=weekday == min(circuit_days(week)))
    if weekday == 0:
        return UPPER_LABELS["push"]
    if weekday == 2:
        return UPPER_LABELS["pull"]
    if weekday == 5 and week["runs"]["sat"]:
        return "No gym — time trial day"
    if weekday == 6:
        return "No gym — long run day"
    return "Rest"


# Run sessions whose fast parts are paced by effort (or, after the week 7
# time trial, from its result) rather than a fixed number.
_EFFORT_MARKERS = ("brisk", "800m", "1km at", "hill reps", "tempo", "time trial")


def _run_pace(run: dict) -> str | None:
    """Pace guidance for one planned run, so the target marathon pace only
    ever appears next to sessions that actually use it."""
    session = run["session"]
    if run["race"]:
        return None
    if "TP" in session:
        return f"marked sections at TP ({TARGET_PACE['pace']}); the rest at easy/long-run pace"
    if any(marker in session for marker in _EFFORT_MARKERS):
        return "fast parts by effort (see paces); warm-up and cool-down easy"
    if "long run" in session:
        return _PACES["long"]
    return _PACES["easy_zone2"]


def _run_view(run: dict) -> dict:
    return {
        "km": run["km"],
        "session": run["session"],
        "priority": "essential",
        "pace": _run_pace(run),
        "optional_extras": "strides" if "strides" in run["session"] else None,
    }


def _long_run_done(conn: sqlite3.Connection, week: dict) -> float | None:
    """The longest run logged in the given plan week if it covers enough of the
    planned long run, else None. Any run type counts — a long run logged as
    "easy" is still the long run."""
    planned = week["runs"]["sun"]["km"]
    runs = get_runs_between(conn, week["start"].isoformat(), (week["start"] + timedelta(days=6)).isoformat())
    longest = max((r["distance_km"] or 0 for r in runs), default=0)
    return longest if longest >= planned * _LONG_RUN_DONE_FRACTION else None


def _long_run_recommendation(conn: sqlite3.Connection, week: dict) -> dict:
    planned = week["runs"]["sun"]["km"]
    rec = {"planned_km": planned, "recommended_km": planned, "reason": "on plan"}
    if week["runs"]["sun"]["race"]:
        rec["reason"] = "race — fixed date"
        return rec
    if week["week"] >= _NO_MAKE_UP_FROM_WEEK:
        rec["reason"] = "taper — follow the plan, never make up a missed long run"
        return rec

    # Lighter and race weeks are never the reference, so a completed lighter
    # 14km doesn't drag the next build week down.
    build_weeks = [
        plan_week_for(_PLAN_START + timedelta(weeks=i))
        for i in range(week["week"] - 2, -1, -1)
    ]
    build_weeks = [w for w in build_weeks if not w["lighter"] and not w["runs"]["sun"]["race"]]
    if not build_weeks:
        return rec
    reference = build_weeks[0]
    if _long_run_done(conn, reference) is not None:
        return rec

    for earlier in build_weeks[1:]:
        done_km = _long_run_done(conn, earlier)
        if done_km is not None:
            rec["recommended_km"] = min(planned, round(done_km, 1))
            rec["reason"] = (
                f"week {reference['week']}'s {reference['runs']['sun']['km']:g}km long run isn't logged — "
                f"repeat the last completed one ({done_km:g}km, week {earlier['week']}) "
                f"rather than jumping to {planned:g}km"
            )
            return rec
    rec["reason"] = "no completed long runs logged yet to check against — following the plan"
    return rec


def build_training_week(conn: sqlite3.Connection, day: date) -> dict:
    """The plan week containing day, merged with what's been logged so far."""
    week = plan_week_for(day)
    if week is None:
        result = {
            "in_plan": False,
            "date": day.isoformat(),
            "plan_starts": _PLAN_START.isoformat(),
            "race_date": RACE_DATE.isoformat(),
        }
        # Before the start, hand back week 1 itself — otherwise "what's my
        # training this week?" the day before only gets a start date (Dec 2026).
        if day < _PLAN_START:
            result["first_week"] = build_training_week(conn, _PLAN_START)
        return result

    start = week["start"]
    end = start + timedelta(days=6)
    runs = get_runs_between(conn, start.isoformat(), end.isoformat())
    sessions = get_sessions_between(conn, start.isoformat(), end.isoformat())

    days = []
    for i, key in enumerate(_DAY_KEYS):
        d = (start + timedelta(days=i)).isoformat()
        planned_run = week["runs"].get(key)
        days.append({
            "date": d,
            "day": _DAY_NAMES[i],
            "run": _run_view(planned_run) if planned_run else None,
            "gym": _gym_label(week, i),
            "logged_runs": [
                {"run_type": r["run_type"], "distance_km": r["distance_km"],
                 "avg_pace_per_km": _format_pace(r["avg_pace_sec_per_km"])}
                for r in runs if r["date"] == d
            ],
            "logged_gym": [s["session_type"] for s in sessions if s["date"] == d and s["session_type"] != "run"],
        })

    circuits = week["circuits"]
    return {
        "in_plan": True,
        "week": week["week"],
        "of_weeks": len(_MARATHON_PLAN),
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "lighter_week": week["lighter"],
        "race_date": RACE_DATE.isoformat(),
        "days": days,
        "planned_km": week["total_km"],
        "logged_km": round(sum(r["distance_km"] or 0 for r in runs), 1),
        "circuits": {
            "prescribed": circuits["count"],
            "rounds": circuits["rounds"],
            "notes": circuits["notes"],
            "addon": _CIRCUIT_ADDON if week["addons"] and circuits["count"] else None,
            "logged": sum(1 for s in sessions if s["session_type"] == "circuit"),
        },
        "upper": {
            "prescribed": UPPER_SESSIONS_PER_WEEK,
            "logged": sum(1 for s in sessions if s["session_type"] in ("push", "pull")),
        },
        "long_run": _long_run_recommendation(conn, week),
        "target_pace": {**TARGET_PACE, "use": "race pace - only for sections marked TP, never easy or long runs"},
        "paces": _PACES,
        "rules": _TRAINING_RULES,
    }


def _format_pace(sec_per_km: float | None) -> str | None:
    if sec_per_km is None:
        return None
    minutes, seconds = divmod(round(sec_per_km), 60)
    return f"{minutes}:{seconds:02d}/km"


async def log_run(
    conn: sqlite3.Connection,
    run_type: str,
    distance_km: float | None = None,
    duration_min: float | None = None,
    perceived_effort: int | None = None,
    notes: str = "",
) -> dict:
    """Log a completed run.

    Also finds-or-creates today's gym_sessions row with session_type="run" —
    the same today-lookup pattern log_exercises uses — so a run day counts
    as a training day for calorie targets.
    """
    try:
        today = datetime.now(tz=_TZ).date().isoformat()

        avg_pace = None
        if distance_km and duration_min:
            avg_pace = (duration_min * 60) / distance_km

        run_id = insert_run(conn, RunLog(
            date=today,
            run_type=run_type,
            distance_km=distance_km,
            duration_min=duration_min,
            avg_pace_sec_per_km=avg_pace,
            perceived_effort=perceived_effort,
            notes=notes or "",
        ))

        # Only today's *run* session — a run and a gym session on the same
        # day stay separate (Ollie's rule, Oct 2026), so a run never gets
        # filed under that day's push/pull session or vice versa.
        row = conn.execute(
            "SELECT * FROM gym_sessions WHERE date = ? AND session_type = 'run' ORDER BY id DESC LIMIT 1",
            (today,),
        ).fetchone()
        if row:
            session_id = row["id"]
        else:
            session_id = insert_session(conn, GymSession(date=today, session_type="run"))

        return {
            "logged": True,
            "run_id": run_id,
            "session_id": session_id,
            "date": today,
            "run_type": run_type,
            "distance_km": distance_km,
            "duration_min": duration_min,
            "avg_pace_per_km": _format_pace(avg_pace),
            "perceived_effort": perceived_effort,
            "notes": notes or None,
        }
    except Exception as exc:
        logger.warning("log_run failed: %s", exc)
        return {"error": str(exc)}


async def get_recent_runs_tool(conn: sqlite3.Connection, run_type: str | None = None, limit: int = 10) -> dict:
    """Return the most recent logged runs, newest first, optionally filtered by run_type."""
    try:
        rows = get_recent_runs(conn, run_type=run_type, limit=limit)
        return {
            "runs": [
                {
                    "date": r["date"],
                    "run_type": r["run_type"],
                    "distance_km": r["distance_km"],
                    "duration_min": r["duration_min"],
                    "avg_pace_per_km": _format_pace(r["avg_pace_sec_per_km"]),
                    "perceived_effort": r["perceived_effort"],
                    "notes": r["notes"] or None,
                }
                for r in rows
            ],
        }
    except Exception as exc:
        logger.warning("get_recent_runs failed: %s", exc)
        return {"error": str(exc)}


async def get_weekly_running_summary(conn: sqlite3.Connection) -> dict:
    """Return this week's (Monday-based) logged runs — total distance and a count per type."""
    try:
        today = datetime.now(tz=_TZ).date()
        week_start = (today - timedelta(days=today.weekday())).isoformat()
        runs = get_recent_runs(conn, limit=50)
        this_week = [r for r in runs if r.get("date", "") >= week_start]

        by_type: dict[str, int] = {}
        for r in this_week:
            by_type[r["run_type"]] = by_type.get(r["run_type"], 0) + 1

        total_distance = sum(r["distance_km"] for r in this_week if r["distance_km"])

        return {
            "week_start": week_start,
            "runs": [
                {
                    "date": r["date"],
                    "run_type": r["run_type"],
                    "distance_km": r["distance_km"],
                    "avg_pace_per_km": _format_pace(r["avg_pace_sec_per_km"]),
                }
                for r in reversed(this_week)
            ],
            "run_count": len(this_week),
            "total_distance_km": round(total_distance, 1),
            "sessions_by_type": by_type,
        }
    except Exception as exc:
        logger.warning("get_weekly_running_summary failed: %s", exc)
        return {"error": str(exc)}


async def get_training_week(conn: sqlite3.Connection, week_offset: int = 0) -> dict:
    """This week's (or a nearby week's) marathon-plan sessions vs what's logged."""
    try:
        day = datetime.now(tz=_TZ).date() + timedelta(weeks=week_offset)
        return build_training_week(conn, day)
    except Exception as exc:
        logger.warning("get_training_week failed: %s", exc)
        return {"error": str(exc)}


# ── Tool schemas (OpenAI function-calling format) ───────────────────────────

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "log_run",
            "description": (
                "Log a completed run — distance/duration/pace, not weights/reps. Use this "
                "for any actual run (easy/tempo/interval/long/race/hills/marathon_pace; a "
                "parkrun time trial is 'race'), not for the circuit or other gym work — "
                "those go through log_exercises. Kept as its own session, separate from "
                "any gym session the same day."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "run_type": {
                        "type": "string",
                        "enum": ["easy", "tempo", "interval", "long", "race", "hills", "marathon_pace"],
                        "description": "The kind of run performed.",
                    },
                    "distance_km": {
                        "type": ["number", "null"],
                        "description": "Distance covered in km, if known.",
                    },
                    "duration_min": {
                        "type": ["number", "null"],
                        "description": "Duration in minutes, if known.",
                    },
                    "perceived_effort": {
                        "type": ["integer", "null"],
                        "description": "Optional RPE 1-10, only if Ollie mentioned how hard it felt.",
                    },
                    "notes": {
                        "type": ["string", "null"],
                        "description": "Any other free note — splits, weather, how it felt, etc.",
                    },
                },
                "required": ["run_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_runs",
            "description": (
                "Get recent logged runs, newest first, optionally filtered by run_type. Use "
                "this for 'how's my pace trending' or 'what was my last long run'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "run_type": {
                        "type": ["string", "null"],
                        "enum": ["easy", "tempo", "interval", "long", "race", "hills", "marathon_pace", None],
                        "description": "Only return runs of this type. Omit for all types.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max number of past runs to return. Defaults to 10.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weekly_running_summary",
            "description": (
                "Get a summary of this week's (Monday-based) logged runs — total distance, "
                "count per run type. Use this for 'how much have I run this week'."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_training_week",
            "description": (
                "Get the London Marathon 2027 plan for this week (or a nearby week via "
                "week_offset): each day's planned run and gym session, what's already "
                "been logged, km planned vs logged, the circuit prescription, the long-run "
                "recommendation (already adjusted for a missed long run), target pace (TP), "
                "pace guidance and the training rules. Use this for 'what's today', 'what's "
                "my training this week', 'I missed my long run', or before suggesting any "
                "run or circuit. Session text says 'TP' — read the pace from target_pace. "
                "Before the plan starts, in_plan is false and first_week holds week 1 — "
                "present that week's sessions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "week_offset": {
                        "type": "integer",
                        "description": "0 = this week (default), 1 = next week, -1 = last week.",
                    },
                },
                "required": [],
            },
        },
    },
]
