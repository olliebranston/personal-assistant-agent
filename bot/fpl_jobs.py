"""FPL adherence ladder — Phase 1 (PHASE1-BRIEF.md §3).

A single 5-minute tick checks the gameweeks table for what's due, rather
than one job-queue timer per notification kind — simpler and more robust
against missed windows (deploys, restarts) than exact-time timers, per the
brief's own stated preference. Every message here is deterministic string
formatting (TOOL_CALLING_DESIGN.md §4.4, Option A) with one exception: the
pre-deadline league analysis (Oct 2026) may add a 3-4 line AI summary on
top of its deterministic facts, and only if every number in it comes from
those facts — otherwise the facts go out alone (_pre_deadline_summary).
"""

from __future__ import annotations

import datetime
import json
import logging
import re

from telegram.ext import Application

import config
from services import fpl_client, fpl_elite
from services.openrouter import complete
from services.fpl_optimiser import verify_squad_value
from storage.db import get_connection
from storage.models import (
    get_active_rivals,
    get_all_gameweeks,
    get_all_rivals,
    get_gameweek,
    get_latest_recommendation,
    get_latest_snapshot,
    get_my_history,
    get_unreviewed_finished_gameweeks,
    get_xp_model_versions,
    has_rival_picks,
    insert_player_snapshots,
    is_acknowledged,
    mark_notification_sent,
    replace_my_picks,
    replace_rival_picks,
    sync_rivals_from_standings,
    upsert_my_history,
    upsert_rival_history,
    was_notification_sent,
)
from tools.fpl import (
    build_pre_deadline_facts,
    element_index,
    format_pre_deadline_facts,
    format_countdown,
    format_deadline_london,
    get_fpl_calendar,
    get_fpl_chips,
    get_fpl_gw_review,
    get_fpl_model_accuracy,
    get_fpl_recommendation,
    get_fpl_squad,
    now_utc,
    owned_element_ids,
    reconcile_with_recommendation,
    status_flag,
    sync_gameweeks_from_bootstrap,
    target_gameweek,
)
from utils.telegram_format import send_formatted

logger = logging.getLogger(__name__)

_TZ = config.TZ
_UID = config.TELEGRAM_ALLOWED_USER_ID
_TICK_INTERVAL_SEC = 300
_CHIP_NAMES = {"wildcard": "Wildcard", "freehit": "Free Hit", "3xc": "Triple Captain", "bboost": "Bench Boost"}
_SET1_LAST_GW = 19
_MONEY_CHECK_FRESH = datetime.timedelta(days=2)


def main_briefing_trigger(deadline_utc: datetime.datetime) -> datetime.datetime:
    """PHASE3-BRIEF.md Step 3: the later of (a) 18:00 on the Thursday before the
    deadline (Europe/London), or (b) T-48h — but never later than T-20h.

    Ollie picks his team the day before the deadline (typically Thursday) to
    catch late injury news. Pure deadline-relative T-24h put the main briefing
    at an arbitrary hour for non-Friday deadlines (Saturday 11:00 -> Friday
    11:00, mid-workday and easy to miss). This anchors weekend deadlines to a
    consistent Thursday-evening slot while still degrading sensibly for
    midweek rounds, where T-48h ends up the binding constraint instead of
    reaching back to the *previous* week's Thursday.
    """
    deadline_london = deadline_utc.astimezone(_TZ)
    days_since_thursday = (deadline_london.weekday() - 3) % 7  # Mon=0 ... Thu=3 ... Sun=6
    thursday_date = (deadline_london - datetime.timedelta(days=days_since_thursday)).date()
    thursday_1800 = datetime.datetime.combine(thursday_date, datetime.time(18, 0), tzinfo=_TZ)

    t48 = deadline_london - datetime.timedelta(hours=48)
    t20 = deadline_london - datetime.timedelta(hours=20)
    trigger = min(max(thursday_1800, t48), t20)
    return trigger.astimezone(datetime.timezone.utc)


def _squad_table(squad: list[dict]) -> str:
    lines = []
    for p in squad:
        marker = " (C)" if p["is_captain"] else (" (V)" if p["is_vice"] else "")
        bench = "  bench" if not p["starting"] else ""
        sell = p.get("sell_price")
        sell_str = f" (sells £{sell:.1f}m)" if sell is not None and sell != p["price"] else ""
        lines.append(f"{p['position']:<4}{p['name']:<18}£{p['price']:.1f}m{sell_str}{marker}{bench}")
    return "```\n" + "\n".join(lines) + "\n```"


def _lineup_table(xi: list[dict], elements: dict) -> str:
    lines = []
    for p in xi:
        name = elements.get(p["element"], {}).get("web_name", str(p["element"]))
        diff = p["difficulty"] if p["difficulty"] is not None else "-"
        lines.append(f"{p['pos']:<4}{name:<16}{p['fixture']:<12}FDR {diff}")
    return "```\n" + "\n".join(lines) + "\n```"


# ── Message builders ─────────────────────────────────────────────────────────


_SUMMARY_SYSTEM = """\
You are Robin, Ollie's assistant, writing the short take that sits above his \
weekly FPL league check. You are given the facts as JSON: his last gameweek \
vs his mini-league (gap causes against rivals, captain, bench, transfers, \
players most of the league owns that he doesn't, flagged players).

Write 3-4 short plain sentences: first why he gained or lost ground (biggest \
cause first, using the position head-to-heads where they matter), then what \
to watch for the next gameweek. Use ONLY numbers that appear in the facts; \
never estimate, add up or invent one. Don't list everything, don't repeat \
the facts verbatim, no preamble, no headings, no emojis.

The captain line and the bench call are hindsight about last week — never \
turn them into advice like "start X over Y next week". Don't recommend \
specific transfers or say none are needed: the transfer recommendation \
follows in the next message. Forward-looking points may only come from \
the league template list (players most rivals own that he doesn't) and \
flagged players.\
"""

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


async def _pre_deadline_summary(facts: dict) -> str | None:
    """A 3-4 line AI take on the facts — or None, in which case the facts go
    out alone. Rejected if it contains any number not present in the facts:
    a summary that misstates a figure is worse than no summary."""
    try:
        text = (await complete(
            messages=[{"role": "user", "content": json.dumps(facts)}],
            system=_SUMMARY_SYSTEM,
        ) or "").strip()
    except Exception as exc:
        logger.warning("FPL pre-deadline summary: AI call failed, sending facts only: %s", exc)
        return None
    if not text:
        return None
    allowed = {float(n) for n in _NUMBER_RE.findall(json.dumps(facts))}
    unsupported = [n for n in _NUMBER_RE.findall(text) if float(n) not in allowed]
    if unsupported:
        logger.warning("FPL pre-deadline summary dropped — numbers not in the facts: %s", unsupported)
        return None
    return text


async def _send_pre_deadline_analysis(context, conn) -> None:
    """W6 (Oct 2026): why Ollie gained/lost ground in the league last
    gameweek and what to change — sent as its own message just before the
    T-24h recommendation (kept separate so the two can't together run past
    Telegram's message length limit). Silent if no gameweek is final yet."""
    try:
        facts = await build_pre_deadline_facts(conn)
        if "error" in facts:
            logger.info("FPL pre-deadline analysis skipped: %s", facts["error"])
            return
        lines = format_pre_deadline_facts(facts)
        summary = await _pre_deadline_summary(facts)
        if summary:
            lines += ["", f"Robin's take: {summary}"]
        await send_formatted(context.bot, _UID, "\n".join(lines))
    except Exception as exc:
        logger.warning("FPL pre-deadline analysis failed: %s", exc)


async def _send_t24(context, conn) -> None:
    """PHASE2-BRIEF.md §7's upgraded T-24h message: recommendation first, status
    dump only as a fallback when there's no squad yet or the recommendation
    fails validation — adherence still matters even with nothing to recommend.
    Preceded by the league analysis message (_send_pre_deadline_analysis)."""
    await _send_pre_deadline_analysis(context, conn)
    rec = await get_fpl_recommendation(conn)
    if "error" in rec:
        logger.info("FPL T-24h: no recommendation available (%s) — falling back to status", rec["error"])
        await _send_t24_status_fallback(context, conn)
    else:
        await _send_t24_recommendation(context, conn, rec)
    await _snapshot_squad_for_t3_diff(conn)


async def _send_t24_recommendation(context, conn, rec: dict) -> None:
    tgw = target_gameweek(conn)
    data = await fpl_client.bootstrap()
    elements = element_index(data)

    def _name(eid: int) -> str:
        el = elements.get(eid)
        return el["web_name"] if el else str(eid)

    by_id = {o["id"]: o for o in rec["options"]}
    chosen = by_id[rec["recommended"]]

    lines = [
        f"FPL — GW{rec['gameweek']} deadline {rec['deadline_local']} "
        f"(in {format_countdown(tgw['deadline_utc'])})",
        "",
        f"Recommended: {chosen['label']}",
        chosen["rationale"],
    ]
    if rec.get("free_transfers") is not None:
        lines.append(f"Free transfers available: {rec['free_transfers']}")

    others = [o for o in rec["options"] if o["id"] != rec["recommended"]]
    if others:
        lines.append("")
        lines.append("Other options:")
        for o in others:
            hit_note = f", -{o['hit']}" if o["hit"] else ""
            lines.append(f"- {o['label']}: {o['xp_delta']:+.1f} xP{hit_note}")

    lineup = rec.get("lineup")
    if lineup:
        lines += ["", f"Lineup ({lineup['formation']}):", _lineup_table(lineup["xi"], elements)]
        bench_outfield = [p for p in lineup["bench"] if elements.get(p["element"], {}).get("element_type") != 1]
        bench_gk = [p for p in lineup["bench"] if elements.get(p["element"], {}).get("element_type") == 1]
        bench_parts = [f"{p['order']}. {_name(p['element'])}" for p in bench_outfield]
        if bench_gk:
            bench_parts.append(f"GK: {_name(bench_gk[0]['element'])}")
        lines.append("Bench: " + "  ".join(bench_parts))

        if lineup["changes_from_current"]:
            lines.append("")
            lines.append("Lineup changes:")
            for c in lineup["changes_from_current"]:
                lines.append(f"- {_name(c['in'])} in, {_name(c['out'])} out — {c['reason']}")
        else:
            lines.append("No lineup changes.")

    cap = rec["captain"]
    margin_phrase = {"clear": "clear of", "close": "close over", "coin-flip": "a coin-flip with"}.get(cap["margin"], "ahead of")
    if cap["alternatives"]:
        runner_up = cap["alternatives"][0]
        lines += ["", f"Captain: {_name(cap['pick'])} ({cap['xp']:.1f} xP) — {margin_phrase} {_name(runner_up['element'])} ({runner_up['xp']:.1f} xP)"]
    else:
        lines += ["", f"Captain: {_name(cap['pick'])} ({cap['xp']:.1f} xP)"]
    lines.append(f"Vice: {_name(cap['vice'])}")

    chip = rec["chip"]
    chip_line = f"Chips: {chip['plan']}"
    if chip["play"]:
        chip_line += f" — play {_CHIP_NAMES.get(chip['play'], chip['play'])} this week"
    lines += ["", chip_line]
    lines += _bench_boost_lines(chip.get("bench_boost"))

    lines += _sources_lines(rec.get("sources"))

    if rec["warnings"]:
        lines.append("")
        lines.append("Warnings:")
        for w in rec["warnings"]:
            lines.append(f"- {w}")

    try:
        calendar = await get_fpl_calendar(conn, horizon=3)
        if "error" not in calendar and calendar["changed_since_last_check"]:
            gws = ", ".join(f"GW{g}" for g in calendar["changed_since_last_check"])
            lines += ["", f"Calendar change: {gws} shape changed this week."]
    except Exception as exc:
        logger.warning("FPL T-24h: calendar check failed: %s", exc)

    await send_formatted(context.bot, _UID, "\n".join(lines))


def _bench_boost_lines(plan: dict | None) -> list[str]:
    """Projected bench points per week to the end of the chip window, the best
    week, and which bench players would waste it."""
    if not plan:
        return []
    window = " · ".join(f"GW{r['gw']} {r['bench_xp']}" for r in plan["per_gw"])
    lines = [f"Bench Boost (expires GW{plan['last_gw']}): bench xP {window} — best GW{plan['best_gw']}."]
    best = next(r for r in plan["per_gw"] if r["gw"] == plan["best_gw"])
    if best.get("weak_bench_names"):
        lines.append(
            f"Weak bench for GW{plan['best_gw']}: {', '.join(best['weak_bench_names'])} — "
            "worth upgrading with free transfers before playing it."
        )
    return lines


def _sources_lines(sources: dict | None) -> list[str]:
    """What the elite crowd and Solio say about this recommendation — so a
    disagreement is visible rather than buried in one blended number."""
    if not sources:
        return []
    lines = ["", "Sources:"]
    if sources.get("elite_gw"):
        xi_pct = sources.get("xi_elite_ownership_pct")
        lines.append(
            f"- Elite crowd (GW{sources['elite_gw']}, {sources['elite_sample']} top managers): "
            f"your XI's ownership sum {xi_pct}% (elite teams sit around 600%)"
        )
    else:
        lines.append("- Elite crowd: not synced yet")
    for p in sources.get("incoming", []):
        bits = []
        if p.get("elite_own_pct") is not None:
            change = p.get("elite_change_pct")
            bits.append(f"elite {p['elite_own_pct']}%" + (f" ({change:+d})" if change else ""))
        if p.get("solio_xp") is not None:
            bits.append(f"Solio {p['solio_xp']}")
        bits.append(f"Robin {p['robin_xp']}")
        lines.append(f"- {p['name']}: " + ", ".join(bits))
    cc = sources.get("captain_check", {})
    if cc.get("solio") or cc.get("elite_last_gw"):
        parts = [f"Robin {cc.get('robin')}"]
        if cc.get("solio"):
            parts.append(f"Solio {cc['solio']}")
        if cc.get("elite_last_gw"):
            parts.append(f"elite last week {cc['elite_last_gw']}")
        lines.append("- Captain: " + ", ".join(parts))
    if sources.get("attribution"):
        lines.append(f"Projections partly from {sources['attribution']}.")
    return lines


async def _send_t24_status_fallback(context, conn) -> None:
    """Phase 1's status dump — used when get_fpl_recommendation can't produce
    one (no squad synced yet, or it failed live validation)."""
    tgw = target_gameweek(conn)
    summary = await get_fpl_squad(conn)
    if "error" in summary:
        logger.warning("FPL T-24h: get_fpl_squad failed: %s", summary["error"])
        return

    lines = [
        f"FPL — GW{tgw['gw']} deadline {format_deadline_london(tgw['deadline_utc'])} "
        f"(in {format_countdown(tgw['deadline_utc'])})",
        "",
    ]

    if summary["squad"]:
        lines.append(_squad_table(summary["squad"]))
        if summary["flagged_players"]:
            lines.append("")
            lines.append("Flagged:")
            for p in summary["flagged_players"]:
                lines.append(f"- {p['name']}: {p['flag']}")
    else:
        lines.append("No squad on record yet — I'll read it from the API once this deadline passes.")

    ft = summary.get("free_transfers")
    bank = summary.get("bank")
    ft_line = f"Free transfers: {ft if ft is not None else '?'}"
    if bank is not None:
        ft_line += f"  |  Bank: £{bank:.1f}m"
        if summary.get("bank_note"):
            ft_line += f" ({summary['bank_note']})"
    lines += ["", ft_line]

    chips = await get_fpl_chips(conn)
    if "error" not in chips:
        remaining = ", ".join(_CHIP_NAMES[c] for c in chips["remaining_current_set"]) or "none"
        expiry = f" ({chips['days_to_set1_expiry']}d to expiry)" if chips.get("days_to_set1_expiry") is not None else ""
        lines.append(f"Chips left this set: {remaining}{expiry}")

    await send_formatted(context.bot, _UID, "\n".join(lines))


async def _snapshot_squad_for_t3_diff(conn) -> None:
    gw, element_ids = owned_element_ids(conn)
    if not element_ids:
        return
    data = await fpl_client.bootstrap()
    elements = element_index(data)
    rows = [
        {
            "element_id": eid,
            "now_cost": elements[eid]["now_cost"],
            "status": elements[eid]["status"],
            "chance_next": elements[eid].get("chance_of_playing_next_round"),
            "news": elements[eid].get("news") or "",
        }
        for eid in element_ids
        if eid in elements
    ]
    insert_player_snapshots(conn, now_utc().isoformat(), rows)


async def _send_t3_if_changed(context, conn) -> None:
    tgw = target_gameweek(conn)
    gw, element_ids = owned_element_ids(conn)
    if not element_ids:
        return

    data = await fpl_client.bootstrap()
    elements = element_index(data)

    changes = []
    for eid in element_ids:
        el = elements.get(eid)
        if el is None:
            continue
        prev = get_latest_snapshot(conn, eid)
        if prev is None:
            continue
        news_changed = (prev["news"] or "") != (el.get("news") or "")
        if prev["status"] != el["status"] or news_changed:
            detail = f"{prev['status']} -> {el['status']}"
            if el.get("news"):
                detail += f" — {el['news']}"
            changes.append(f"- {el['web_name']}: {detail}")

    if not changes:
        return  # silence is the feature — nothing changed since T-24h

    text = f"FPL team news — GW{tgw['gw']}:\n" + "\n".join(changes)
    await send_formatted(context.bot, _UID, text)


async def _send_hard_nudge(context, conn, minutes: int) -> None:
    tgw = target_gameweek(conn)
    if is_acknowledged(conn, tgw["gw"]):
        return

    data = await fpl_client.bootstrap()
    elements = element_index(data)
    _, element_ids = owned_element_ids(conn)

    flagged = []
    for eid in element_ids:
        el = elements.get(eid)
        if el is None:
            continue
        flag = status_flag(el)
        if flag:
            flagged.append(f"- {el['web_name']}: {flag}")

    lines = [f"Deadline in {minutes} minutes — GW{tgw['gw']}."]
    if flagged:
        lines.append("Flagged in your squad:")
        lines.extend(flagged)
    lines.append("Reply '/fpl done' once you've sorted your team.")
    await send_formatted(context.bot, _UID, "\n".join(lines))


async def _send_review(context, conn, gw: int) -> None:
    hist_row = get_my_history(conn, gw)
    league_data = await fpl_client.league(config.FPL_LEAGUE_ID)
    results = league_data.get("standings", {}).get("results", [])
    my_standing = next((r for r in results if r["entry"] == config.FPL_TEAM_ID), None)

    lines = [f"GW{gw} review:"]
    if hist_row and hist_row.get("points") is not None:
        rank_str = f"{hist_row['overall_rank']:,}" if hist_row.get("overall_rank") else "?"
        lines.append(f"Points: {hist_row['points']}  |  Overall rank: {rank_str}")
    else:
        lines.append("Points: not yet synced — check again shortly.")

    if my_standing:
        last_rank = my_standing.get("last_rank")
        movement = (last_rank - my_standing["rank"]) if last_rank else 0
        move_str = f" ({'up' if movement > 0 else 'down'} {abs(movement)})" if movement else ""
        lines.append(f"Mini-league: {my_standing['rank']}/{len(results)}{move_str}")

    try:
        review = await get_fpl_gw_review(conn, gw)
        if "error" not in review:
            decomp = review.get("decomposition")
            if decomp:
                vs = decomp["vs_rival"]
                lines += ["", f"vs {vs['name']} ({vs['points']} pts, {vs['gap']:+d}):"]
                for d in decomp["decomposition"]:
                    lines.append(f"- {d['cause'].capitalize()} ({d['delta']:+d}): {d['detail']}")

            transfers = review.get("rival_transfers", [])
            if transfers:
                lines += ["", "Rival moves:"]
                for t in transfers:
                    in_str = ", ".join(t["in"]) or "nothing"
                    out_str = ", ".join(t["out"]) or "nothing"
                    lines.append(f"- {t['manager_name']}: {in_str} in, {out_str} out")

            for w in review.get("widely_bought", []):
                lines.append(f"{w['rival_count']} of your rivals bought {w['player']} this week.")
    except Exception as exc:
        logger.warning("FPL GW review: differential report failed for GW%d: %s", gw, exc)

    try:
        rec = await reconcile_with_recommendation(conn, gw)
        if rec:
            data = await fpl_client.bootstrap()
            elements = element_index(data)
            capt = elements.get(rec["captain_recommended"], {}).get("web_name", "?")
            lines += [
                "",
                f"You vs Robin: {rec['transfers_followed']}/{rec['transfers_recommended']} recommended "
                f"transfers made; captain {'as recommended' if rec['captain_followed'] else f'differed (Robin: {capt})'}. "
                f"Robin's XI would have scored {rec['robin_xi_points']} vs your {rec['your_points']} "
                "(before auto-subs and hits).",
            ]
    except Exception as exc:
        logger.warning("FPL GW review: recommendation reconciliation failed for GW%d: %s", gw, exc)

    await send_formatted(context.bot, _UID, "\n".join(lines))


# ── Silent sync (no message) ─────────────────────────────────────────────────


async def _sync_passed_deadlines(conn, data: dict) -> None:
    """For every gameweek whose deadline has passed, read the real squad back from the
    API and write it — Robin never has to trust Ollie to report what he did (§4.5 of
    FPL-CONTEXT.md). picks() 404s until the API catches up; that's a normal state
    (§1 of PHASE1-BRIEF.md), so a miss here just retries next tick.

    Also runs the squad-value money sanity check (verify_squad_value) right
    while we have a freshly-synced squad and FPL's own reported team value in
    hand — the earliest point a sync bug could be caught, before it ever
    reaches a recommendation.
    """
    now = now_utc()
    elements = element_index(data)
    for gw_row in get_all_gameweeks(conn):
        gw = gw_row["gw"]
        if fpl_client.parse_utc(gw_row["deadline_utc"]) >= now:
            continue
        if was_notification_sent(conn, gw, "picks_synced"):
            continue

        picks_data = await fpl_client.picks(config.FPL_TEAM_ID, gw)
        if picks_data is None:
            continue

        rows = [
            {
                "element_id": p["element"],
                "position": p["position"],
                "is_captain": int(bool(p["is_captain"])),
                "is_vice": int(bool(p["is_vice_captain"])),
                "multiplier": p["multiplier"],
            }
            for p in picks_data.get("picks", [])
        ]
        replace_my_picks(conn, gw, rows)

        eh = picks_data.get("entry_history", {})
        _upsert_my_history_from_picks(conn, gw, picks_data)
        mark_notification_sent(conn, gw, "picks_synced", now_utc().isoformat())
        logger.info("FPL: synced picks/history for GW%d", gw)

        reported_value = eh.get("value")
        bank = eh.get("bank")
        # FPL records `value` at the deadline; the check compares it with
        # today's prices. Right after a deadline they agree unless the sync is
        # wrong. A backfill of an older gameweek (fresh DB) always differs by
        # weeks of price moves, so it would only add false alarms (seen in
        # the Dec 2026 smoke test: every GW1-13 backfill tripped it).
        fresh = now - fpl_client.parse_utc(gw_row["deadline_utc"]) < _MONEY_CHECK_FRESH
        if fresh and reported_value is not None and bank is not None:
            squad_ids = {r["element_id"] for r in rows}
            try:
                now_cost = {eid: elements[eid]["now_cost"] for eid in squad_ids if eid in elements}
                ok, diff = verify_squad_value(now_cost, squad_ids, bank, reported_value)
                if not ok:
                    computed = sum(now_cost.get(eid, 0) for eid in squad_ids) + bank
                    logger.error(
                        "FPL money sanity check failed for GW%d: computed market value+bank "
                        "£%.1fm vs FPL-reported value £%.1fm (diff %+.1fm) — squad sync may be "
                        "wrong",
                        gw, computed / 10, reported_value / 10, diff / 10,
                    )
            except Exception as exc:
                logger.warning("FPL money sanity check errored for GW%d, skipping: %s", gw, exc)

    await _sync_rivals(conn)
    await _sync_elite(conn)


async def _sync_elite(conn) -> None:
    """Elite-crowd picks (services/fpl_elite.py) for the two most recent passed
    deadlines — two, because momentum needs this week and last. Capped calls
    per tick, so a fresh gameweek fills in over a few ticks. Never raises: the
    elite signal is an input to recommendations, not worth failing the tick over."""
    try:
        if not await fpl_elite.ensure_sample(conn, now_utc().isoformat()):
            return
        now = now_utc()
        passed = sorted(
            (g["gw"] for g in get_all_gameweeks(conn) if fpl_client.parse_utc(g["deadline_utc"]) < now),
            reverse=True,
        )[:2]
        budget = fpl_elite.MAX_CALLS_PER_TICK
        for gw in passed:
            if budget <= 0:
                break
            budget -= await fpl_elite.sync_gw(conn, gw, max_calls=budget)
    except Exception as exc:
        logger.warning("FPL elite sync failed, will retry next tick: %s", exc)


def _upsert_my_history_from_picks(conn, gw: int, picks_data: dict) -> None:
    eh = picks_data.get("entry_history", {})
    upsert_my_history(conn, {
        "gw": gw,
        "points": eh.get("points"),
        "total_points": eh.get("total_points"),
        "overall_rank": eh.get("overall_rank"),
        "bank": eh.get("bank"),
        "team_value": eh.get("value"),
        "transfers": eh.get("event_transfers"),
        "transfer_cost": eh.get("event_transfers_cost"),
        "chip": picks_data.get("active_chip"),
        "points_on_bench": eh.get("points_on_bench"),
    })


_FINALISE_GWS_PER_TICK = 2  # gentle on the API while the one-off backfill of old GWs runs


async def _finalise_history(conn) -> None:
    """Re-read my and every rival's points/rank for gameweeks that are now
    final (data_checked), once each, marked by a 'history_final' row.

    _sync_passed_deadlines writes history just after the deadline, when the
    gameweek's points are still 0 and the overall rank is last week's — and
    never again, so the VM's my_history showed 0 points for GW3-7 (audit,
    22 Oct 2026). Newest gameweek first, so a pending review isn't held up
    by the one-off backfill of older ones.
    """
    pending = sorted(
        (
            g["gw"] for g in get_all_gameweeks(conn)
            if g["data_checked"]
            and was_notification_sent(conn, g["gw"], "picks_synced")
            and not was_notification_sent(conn, g["gw"], "history_final")
        ),
        reverse=True,
    )
    for gw in pending[:_FINALISE_GWS_PER_TICK]:
        picks_data = await fpl_client.picks(config.FPL_TEAM_ID, gw)
        if picks_data is None:
            continue
        _upsert_my_history_from_picks(conn, gw, picks_data)
        for rival in get_active_rivals(conn):
            if not has_rival_picks(conn, gw, rival["entry_id"]):
                continue
            try:
                await _sync_one_rival_gw(conn, rival["entry_id"], gw)
            except Exception as exc:
                logger.warning("FPL: final history for rival %d GW%d failed: %s", rival["entry_id"], gw, exc)
        mark_notification_sent(conn, gw, "history_final", now_utc().isoformat())
        logger.info("FPL: final points/ranks refreshed for GW%d", gw)
        try:  # calibration is informational — it must never break the tick
            if get_xp_model_versions(conn, gw):  # only weeks a recommendation actually ran
                accuracy = await get_fpl_model_accuracy(conn, gw)
                if "error" not in accuracy:
                    logger.info("FPL model accuracy GW%d (%d players): %s",
                                gw, accuracy["players_compared"], accuracy["models"])
        except Exception as exc:
            logger.warning("FPL model accuracy for GW%d skipped: %s", gw, exc)


# ── Rival sync — PHASE3-BRIEF.md Step 4 / PHASE3-ADDENDUM.md §0 ────────────


async def _sync_rivals(conn) -> None:
    """Rival squads pulled live every gameweek, exactly like Ollie's own —
    §0 is explicit that a static fixture would be wrong within days and
    silently so. Runs from _sync_passed_deadlines so it shares that
    function's 5-minute cadence; every step here is safe to re-run — a row
    that already exists is left alone (picks are public and immutable once
    a deadline passes) and a per-rival failure just retries next tick."""
    try:
        league_data = await fpl_client.league(config.FPL_LEAGUE_ID)
    except fpl_client.FPLError as exc:
        logger.warning("FPL rival sync: standings unavailable, skipping this tick: %s", exc)
        return

    results = league_data.get("standings", {}).get("results", [])
    known_started_event = {r["entry_id"]: r["started_event"] for r in get_all_rivals(conn)}

    rows = []
    for r in results:
        entry_id = r["entry"]
        if entry_id == config.FPL_TEAM_ID:
            continue  # that's Ollie himself, not a rival
        started_event = known_started_event.get(entry_id)
        if started_event is None:
            # Brand new rival — the standings page doesn't carry this, and it's
            # the one fact backfill needs (§0: drive it off started_event, not
            # off when they first showed up in the standings).
            try:
                entry_info = await fpl_client.entry(entry_id)
                started_event = entry_info.get("started_event")
            except fpl_client.FPLError as exc:
                logger.warning(
                    "FPL rival sync: entry info unavailable for %d (%s), backfill will wait: %s",
                    entry_id, r.get("player_name"), exc,
                )
        rows.append({
            "entry_id": entry_id,
            "entry_name": r.get("entry_name"),
            "player_name": r.get("player_name"),
            "started_event": started_event,
        })

    sync_rivals_from_standings(conn, rows)

    now = now_utc()
    finished_gws = [
        g["gw"] for g in get_all_gameweeks(conn) if fpl_client.parse_utc(g["deadline_utc"]) < now
    ]
    for rival in get_active_rivals(conn):
        entry_id = rival["entry_id"]
        start = rival["started_event"] or 1
        for gw in finished_gws:
            if gw < start or has_rival_picks(conn, gw, entry_id):
                continue
            try:
                await _sync_one_rival_gw(conn, entry_id, gw)
            except Exception as exc:
                logger.warning(
                    "FPL rival sync: GW%d failed for entry %d (%s), will retry next tick: %s",
                    gw, entry_id, rival.get("player_name"), exc,
                )


async def _sync_one_rival_gw(conn, entry_id: int, gw: int) -> None:
    picks_data = await fpl_client.picks(entry_id, gw)
    if picks_data is None:
        return  # not available yet — normal pre-deadline state, retried next tick

    rows = [
        {"element_id": p["element"], "multiplier": p["multiplier"]}
        for p in picks_data.get("picks", [])
    ]
    replace_rival_picks(conn, gw, entry_id, rows)

    eh = picks_data.get("entry_history", {})
    upsert_rival_history(conn, {
        "gw": gw,
        "entry_id": entry_id,
        "points": eh.get("points"),
        "total_points": eh.get("total_points"),
        "rank": eh.get("overall_rank"),
        "chip": picks_data.get("active_chip"),
        "points_on_bench": eh.get("points_on_bench"),
    })
    logger.info("FPL: synced rival picks/history for entry %d, GW%d", entry_id, gw)


# ── Tick ──────────────────────────────────────────────────────────────────────


async def _fpl_tick(context) -> None:
    if not config.FPL_ENABLED:
        return

    conn = get_connection()
    try:
        try:
            data = await fpl_client.bootstrap()
        except fpl_client.FPLError as exc:
            logger.warning("FPL tick: bootstrap unavailable, skipping this run: %s", exc)
            return
        sync_gameweeks_from_bootstrap(conn, data)

        # Sync picks/history before the review loop, so a GW whose deadline
        # and data_checked flip true in the same tick still reviews against
        # fresh points rather than an empty my_history row.
        await _sync_passed_deadlines(conn, data)
        await _finalise_history(conn)

        for gw_row in get_unreviewed_finished_gameweeks(conn):
            if not was_notification_sent(conn, gw_row["gw"], "history_final"):
                continue  # review only once the final points are in
            await _send_review(context, conn, gw_row["gw"])
            mark_notification_sent(conn, gw_row["gw"], "review", now_utc().isoformat())

        tgw = target_gameweek(conn)
        if tgw is None:
            return
        deadline = fpl_client.parse_utc(tgw["deadline_utc"])
        delta_hours = (deadline - now_utc()).total_seconds() / 3600
        if delta_hours <= 0:
            return  # deadline passed — _sync_passed_deadlines handles it above

        gw = tgw["gw"]
        if now_utc() >= main_briefing_trigger(deadline) and not was_notification_sent(conn, gw, "T24"):
            await _send_t24(context, conn)
            mark_notification_sent(conn, gw, "T24", now_utc().isoformat())

        if delta_hours <= 3 and not was_notification_sent(conn, gw, "T3"):
            await _send_t3_if_changed(context, conn)
            mark_notification_sent(conn, gw, "T3", now_utc().isoformat())

        if delta_hours <= 0.75 and not was_notification_sent(conn, gw, "T45"):
            await _send_hard_nudge(context, conn, 45)
            mark_notification_sent(conn, gw, "T45", now_utc().isoformat())

        if delta_hours <= 0.25 and not was_notification_sent(conn, gw, "T15"):
            await _send_hard_nudge(context, conn, 15)
            mark_notification_sent(conn, gw, "T15", now_utc().isoformat())
    except Exception as exc:
        logger.error("FPL tick failed: %s", exc, exc_info=True)
    finally:
        conn.close()


async def _fpl_weekly_chip_status(context) -> None:
    """Wednesday 19:00: chip status, escalating from GW14 if first-half chips are unused."""
    if not config.FPL_ENABLED:
        return
    conn = get_connection()
    try:
        chips = await get_fpl_chips(conn)
        if "error" in chips:
            logger.warning("FPL weekly chip status: %s", chips["error"])
            return

        remaining = ", ".join(_CHIP_NAMES[c] for c in chips["remaining_current_set"]) or "none"
        lines = [f"FPL chip status (set {chips['active_set']}): {remaining} remaining."]
        if chips.get("days_to_set1_expiry") is not None:
            gw19 = get_gameweek(conn, _SET1_LAST_GW)
            when = f", {format_deadline_london(gw19['deadline_utc'])}" if gw19 else ""
            lines.append(f"{chips['days_to_set1_expiry']} days until the set 1 deadline (GW{_SET1_LAST_GW}{when}).")
        if chips.get("escalate"):
            lines.append("Unused first-half chips — use them or lose them at the GW19 deadline.")
        tgw = target_gameweek(conn)
        latest = get_latest_recommendation(conn, tgw["gw"] - 1) if tgw else None
        if "bboost" in chips["remaining_current_set"] and latest:
            plan = json.loads(latest.get("sources_json") or "{}").get("bench_boost")
            lines += _bench_boost_lines(plan)

        await send_formatted(context.bot, _UID, "\n".join(lines))
    finally:
        conn.close()


# ── Registration ──────────────────────────────────────────────────────────────


def register_fpl_jobs(app: Application) -> None:
    if not config.FPL_ENABLED:
        logger.info("FPL disabled (FPL_ENABLED=false) — skipping FPL jobs.")
        return

    jq = app.job_queue
    jq.run_repeating(_fpl_tick, interval=_TICK_INTERVAL_SEC, first=10)
    jq.run_daily(
        _fpl_weekly_chip_status,
        time=datetime.time(19, 0, tzinfo=_TZ),
        days=(3,),  # Wednesday (PTB: 0=Sun..6=Sat)
    )
    logger.info("FPL jobs registered: 5-min adherence tick, weekly chip status Wed 19:00")
