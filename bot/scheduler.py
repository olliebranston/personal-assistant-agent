"""Proactive scheduled jobs sent to Ollie via Telegram."""

from __future__ import annotations

import datetime
import json
import logging

from telegram.ext import Application

import config
from services import meal_helpers
from services.meal_helpers import _format_yesterday_slot_for_prompt
from bot.fpl_jobs import register_fpl_jobs
from data.recipes import RECIPES
from services.openrouter import complete
from storage.db import get_connection
from storage.models import get_daily_totals
from tools.briefing import get_morning_briefing_data
from tools.running import build_training_week
from utils.telegram_format import send_formatted

logger = logging.getLogger(__name__)

_TZ = config.TZ
_UID = config.TELEGRAM_ALLOWED_USER_ID


# ── Batch cook recipe cards (Sunday job) ─────────────────────────────────────

_BATCH_SLUGS = [
    "red_lentil_dal",
    "lentil_tofu_salad",
    "tofu_egg_fried_rice",
    "black_bean_sweet_potato_stew",
    "quinoa_power_bowl",
]


def _get_batch_cook_message() -> str:
    """Return this week's batch cook recipe card from the recipes database."""
    idx = datetime.datetime.now(tz=_TZ).date().isocalendar()[1] % len(_BATCH_SLUGS)
    slug = _BATCH_SLUGS[idx]
    recipe = RECIPES.get(slug, {})

    name = recipe.get("name", slug)
    time_mins = recipe.get("time_mins", "?")
    protein = recipe.get("protein_g", "?")

    lines = [f"**Batch cook Sunday — {name}**",
             f"_{time_mins} mins · {protein}g protein per portion_", ""]

    lines.append("**INGREDIENTS (4 portions)**")
    for ing in recipe.get("ingredients", []):
        qty = f"{ing['qty']:g}" if isinstance(ing["qty"], (int, float)) else str(ing["qty"])
        unit = f"{ing['unit']} " if ing.get("unit") else ""
        lines.append(f"• {qty} {unit}{ing['item']}")

    lines.append("")
    lines.append("**METHOD**")
    for i, step in enumerate(recipe.get("method", []), 1):
        lines.append(f"{i}. {step}")

    lines += ["", "**ORDER OF OPS**",
              "1. Start grains/lentils first — hands off while you prep veg.",
              "2. Roast tofu/veg simultaneously.",
              "3. Make sauces/dressings while things cool.",
              "4. Portion into containers, label with day."]
    return "\n".join(lines)


# ── Briefing composition ──────────────────────────────────────────────────────

_BRIEFING_SYSTEM = """\
You are Robin, Ollie's personal assistant. Write his morning briefing \
as a tight bulletin — under 60 seconds to read. Use this exact section \
order and these exact headers:

📅 [Day] [Date e.g. Tuesday 17 Jun]

CALENDAR
[One line per event: HH:MM — Event, Location. If no events: 'Nothing \
in the calendar.']

WORLD
[3-4 bullet points, most significant stories, one line each. Direct, \
no fluff.]

TRAINING
[If training.in_plan is true, three lines: 'Marathon plan week \
{week}/{of_weeks}' (add ', lighter week' if lighter_week); 'Run: \
{run.session}' — add '(TP {target_pace})' if the session mentions TP; \
if long_run is present and its recommended_km differs from planned_km, \
give recommended_km and the reason instead; if run is null, 'Run: none \
today.'; then 'Gym: {training.gym}'. Otherwise one line only: \
'{Session type} day — last trained {session type} {N} days ago.' If no \
previous session: '{Session type} day — first session of this type.']

NUTRITION
[One line: 'Yesterday: {protein}g protein / {kcal} kcal'. If protein \
was below target (230g): add ' — short on protein, [one short \
actionable suggestion].' If on track: just the numbers.]
[Second line: 'Target today: {kcal} kcal ({training day/rest day}.)']

CHELSEA
[3-5 bullet points, most recent first. If no news: 'Nothing fresh.']

RACING
[Horses are pre-filtered to today's races only. One line per horse: \
'{Horse} — {Course}, {off_time}, {distance}, going: {going}'. If no \
horses running today: 'No entries today.']

Tone: direct, informal, like a sharp friend who knows his routine. \
No filler, no greetings, no sign-off. Dry humour only if it fits \
naturally — never forced.\
"""


def _deterministic_briefing(data: dict) -> str:
    """Simple fallback format when LLM composition fails."""
    now = datetime.datetime.now(tz=_TZ)
    date_str = now.strftime("%A %-d %b")
    lines = [f"📅 {date_str}", ""]

    lines.append("CALENDAR")
    if data.get("calendar_today"):
        for ev in data["calendar_today"]:
            t = ev.get("start_time", "")[:5] or "all day"
            loc = f", {ev['location']}" if ev.get("location") else ""
            lines.append(f"{t} — {ev['summary']}{loc}")
    else:
        lines.append("Nothing in the calendar.")

    lines += ["", "WORLD"]
    for h in data.get("world_headlines", [])[:4]:
        lines.append(f"• {h['title']}")

    gym = data.get("gym", {})
    training = data.get("training", {})
    lines += ["", "TRAINING"]
    if training.get("in_plan"):
        lighter = ", lighter week" if training.get("lighter_week") else ""
        lines.append(f"Marathon plan week {training['week']}/{training['of_weeks']}{lighter}.")
        run = training.get("run")
        long_run = training.get("long_run")
        if run and long_run and long_run["recommended_km"] != long_run["planned_km"]:
            lines.append(f"Run: {long_run['recommended_km']:g}km long run instead of "
                         f"{long_run['planned_km']:g}km — {long_run['reason']}.")
        elif run:
            tp = f" (TP {training['target_pace']})" if "TP" in run["session"] else ""
            lines.append(f"Run: {run['session']}{tp}.")
        else:
            lines.append("Run: none today.")
        lines.append(f"Gym: {training['gym']}.")
    else:
        nxt = (gym.get("next_session_type") or "push").title()
        days = gym.get("days_since_last_session")
        if days is None:
            lines.append(f"{nxt} day — first session of this type.")
        else:
            lines.append(f"{nxt} day — last trained {nxt.lower()} {days} days ago.")

    nut = data.get("nutrition", {})
    lines += ["", "NUTRITION"]
    p = nut.get("yesterday_protein_g", 0)
    k = nut.get("yesterday_kcal", 0)
    lines.append(f"Yesterday: {p:.0f}g protein / {k:.0f} kcal")
    today_target = nut.get("today_kcal_target", 2950)
    day_type = "training day" if nut.get("is_training_day") else "rest day"
    lines.append(f"Target today: {today_target} kcal ({day_type}.)")

    lines += ["", "CHELSEA"]
    chelsea = data.get("chelsea", [])
    if chelsea:
        for c in chelsea[:5]:
            lines.append(f"• {c['title']}")
    else:
        lines.append("Nothing fresh.")

    lines += ["", "RACING"]
    horses = data.get("horses", {})
    entries = horses.get("entries", {})
    if horses.get("rate_limited"):
        lines.append("API quota reached — data unavailable.")
    elif entries:
        for horse, races in entries.items():
            for r in races:
                lines.append(f"{horse} — {r['course']}, {r['off_time']}, {r['distance']}, going: {r['going']}")
    else:
        lines.append("No entries today.")

    return "\n".join(lines)


# ── Job callbacks ─────────────────────────────────────────────────────────────


async def _morning_briefing(context) -> None:
    """7:00 AM daily: smart morning brief via LLM composition."""
    weekday = datetime.datetime.now(tz=_TZ).date().weekday()

    conn = get_connection()
    try:
        data = await get_morning_briefing_data(conn)

        try:
            briefing = await complete(
                messages=[
                    {
                        "role": "user",
                        "content": f"Write today's briefing from this data:\n{json.dumps(data, indent=2)}",
                    }
                ],
                system=_BRIEFING_SYSTEM,
            )
        except Exception as exc:
            logger.warning("Morning briefing LLM call failed (%s) — using fallback", exc)
            briefing = _deterministic_briefing(data)

        await send_formatted(context.bot, _UID, briefing)

        # Breakfast prompt (unchanged — Tue/Wed/Thu repeat-meal shortcut)
        if weekday in (1, 2, 3):
            yesterday_breakfast = _format_yesterday_slot_for_prompt(conn, "breakfast")
            if yesterday_breakfast:
                await send_formatted(
                    context.bot,
                    _UID,
                    f"Same breakfast as yesterday?\n{yesterday_breakfast}\nSay 'same breakfast' to log it.",
                )
    finally:
        conn.close()


async def _lunch_prompt(context) -> None:
    """12:30 PM Tue/Wed/Thu: suggest logging same lunch as yesterday if it was logged."""
    conn = get_connection()
    try:
        yesterday_lunch = _format_yesterday_slot_for_prompt(conn, "lunch")
    finally:
        conn.close()

    if yesterday_lunch:
        await send_formatted(
            context.bot,
            _UID,
            f"Lunch time. Same as yesterday?\n{yesterday_lunch}\nSay 'same lunch' to log it.",
        )
    else:
        # Nothing logged yesterday — send generic batch cook reminder
        rotation = meal_helpers.get_lunch_rotation()
        await send_formatted(
            context.bot,
            _UID,
            f"Lunch time. Batch cook:\n{rotation.split('—')[0].strip()} — log it when you've had it.",
        )


async def _midmorning_checkin(context) -> None:
    """10:30 AM weekdays: nudge if fewer than 60g protein logged."""
    today = datetime.datetime.now(tz=_TZ).date().isoformat()
    conn = get_connection()
    try:
        totals = get_daily_totals(conn, today)
    finally:
        conn.close()

    if totals["protein_g"] >= 60:
        return

    await send_formatted(
        context.bot,
        _UID,
        f"Mid-morning: {totals['protein_g']:.0f}g protein logged.\n"
        "Breakfast done? 60g by 11am keeps the day on track.",
    )


async def _evening_dinner_prompt(context) -> None:
    """9:00 PM daily: prompt to log dinner."""
    await send_formatted(
        context.bot,
        _UID,
        "Evening — what did you have for dinner? Send me the details and I'll log it.",
    )


async def _end_of_day_summary(context) -> None:
    """11:00 PM daily: full macro summary."""
    conn = get_connection()
    try:
        summary = meal_helpers.daily_summary(conn)
    finally:
        conn.close()

    await send_formatted(context.bot, _UID, f"End of day:\n\n{summary}")


async def _friday_meal_plan(context) -> None:
    """5:00 PM Friday: week summary + next week's meal plan + derived shopping list."""
    conn = get_connection()
    try:
        summary = meal_helpers.build_friday_summary(conn)
    finally:
        conn.close()

    # Telegram has a 4096-char limit — split if needed
    if len(summary) <= 4096:
        await send_formatted(context.bot, _UID, summary)
    else:
        # Split at the shopping list section
        split_marker = "**SHOPPING LIST**"
        idx = summary.find(split_marker)
        if idx > 0:
            part1, part2 = summary[:idx].strip(), summary[idx:].strip()
        else:
            part1, part2 = summary[:4090], summary[4090:]
        await send_formatted(context.bot, _UID, part1)
        await send_formatted(context.bot, _UID, part2)


async def _sunday_batch_cook(context) -> None:
    """10:00 AM Sunday: batch cook recipe card for this week's rotation."""
    recipe_msg = _get_batch_cook_message()
    await send_formatted(context.bot, _UID, recipe_msg)


# ── Sunday week ahead (marathon plan) ────────────────────────────────────────

# Any weekday run can double as the commute (normally a 10-minute cycle) —
# Ollie asked for this to be suggested each Sunday so he can plan the week.
_COMMUTE_NOTE = "Could be your commute: run in on a longer route, or home via Regent's Park."


def _short_date(iso: str) -> str:
    d = datetime.date.fromisoformat(iso)
    return f"{d:%a} {d.day} {d:%b}"


def _week_ahead_text(week: dict) -> str:
    """The Sunday message for the coming plan week, built straight from
    get_training_week's data — no LLM, so it can't drift from the plan."""
    lighter = ", lighter week" if week["lighter_week"] else ""
    lines = [
        f"🏃 WEEK AHEAD — marathon plan week {week['week']}/{week['of_weeks']}{lighter} "
        f"({_short_date(week['week_start'])} – {_short_date(week['week_end'])})",
    ]
    if week["planned_km"]:
        lines.append(f"About {week['planned_km']:g}km of running.")

    lines += ["", "RUNS (all essential)"]
    long_run = week["long_run"]
    for day in week["days"]:
        run = day["run"]
        if not run:
            continue
        session = run["session"]
        if day["day"] == "Sunday" and long_run["recommended_km"] != long_run["planned_km"]:
            session = (f"{long_run['recommended_km']:g}km long run instead of "
                       f"{long_run['planned_km']:g}km — {long_run['reason']}")
        line = f"• {_short_date(day['date'])} — {session}."
        if run["pace"]:
            line += f" Pace: {run['pace']}."
        if run["optional_extras"]:
            line += f" {run['optional_extras'].capitalize()} optional."
        lines.append(line)
        if day["day"] in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday") and not run["session"].startswith("RACE"):
            lines.append(f"  {_COMMUTE_NOTE}")

    lines += ["", "GYM"]
    for day in week["days"]:
        if day["gym"].startswith(("Rest", "No gym")):
            continue
        lines.append(f"• {day['day'][:3]} — {day['gym']}")
    if week["circuits"]["addon"]:
        lines.append(f"Circuit add-on ({week['circuits']['addon']}).")
    return "\n".join(lines)


async def _sunday_week_ahead(context) -> None:
    """6 PM Sunday: next week's marathon-plan runs and gym, with priorities,
    paces and which runs could double as the commute."""
    conn = get_connection()
    try:
        tomorrow = datetime.datetime.now(tz=_TZ).date() + datetime.timedelta(days=1)
        week = build_training_week(conn, tomorrow)
    finally:
        conn.close()
    if not week.get("in_plan"):
        return  # before the plan or after the race — nothing to send
    await send_formatted(context.bot, _UID, _week_ahead_text(week))


# ── Registration ──────────────────────────────────────────────────────────────


def register_jobs(app: Application) -> None:
    """Register all scheduled jobs with the application's job queue."""
    jq = app.job_queue

    jq.run_daily(
        _morning_briefing,
        time=datetime.time(7, 0, tzinfo=_TZ),
    )
    jq.run_daily(
        _midmorning_checkin,
        time=datetime.time(10, 30, tzinfo=_TZ),
        days=(1, 2, 3, 4, 5),  # weekdays only (PTB: 0=Sun..6=Sat)
    )
    jq.run_daily(
        _lunch_prompt,
        time=datetime.time(12, 30, tzinfo=_TZ),
        days=(2, 3, 4),  # Tue, Wed, Thu only (PTB: 0=Sun..6=Sat)
    )
    jq.run_daily(
        _evening_dinner_prompt,
        time=datetime.time(21, 0, tzinfo=_TZ),
    )
    jq.run_daily(
        _end_of_day_summary,
        time=datetime.time(23, 0, tzinfo=_TZ),
    )
    jq.run_daily(
        _friday_meal_plan,
        time=datetime.time(17, 0, tzinfo=_TZ),
        days=(5,),  # Friday (PTB: 0=Sun..6=Sat)
    )
    jq.run_daily(
        _sunday_batch_cook,
        time=datetime.time(10, 0, tzinfo=_TZ),
        days=(0,),  # Sunday (PTB: 0=Sun..6=Sat)
    )
    jq.run_daily(
        _sunday_week_ahead,
        time=datetime.time(18, 0, tzinfo=_TZ),
        days=(0,),  # Sunday (PTB: 0=Sun..6=Sat)
    )

    logger.info(
        "Jobs registered: morning 07:00, mid-morning 10:30 (Mon-Fri), "
        "lunch prompt 12:30 (Tue-Thu), evening 21:00, EOD 23:00, Friday 17:00, Sunday 10:00, "
        "Sunday week ahead 18:00"
    )

    register_fpl_jobs(app)
