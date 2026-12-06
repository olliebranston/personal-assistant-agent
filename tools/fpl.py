"""FPL tools — Phase 1 adherence layer (PHASE1-BRIEF.md) + Phase 2
recommendation engine (PHASE2-BRIEF.md).

Business logic lives here (not in services/fpl_client.py, which only
fetches and validates): syncing gameweeks/picks/history from the API into
SQLite, computing free transfers and chip status, and shaping data for
both the LLM-facing tools below and the deterministic reminder ladder in
bot/fpl_jobs.py — the two share these helpers so the numbers never drift
apart between a `/fpl` reply and a scheduled nudge.

Phase 2 adds: get_fpl_calendar (blank/double detection), get_fpl_chips now
carries a rule-based chip-timing `signal`, and get_fpl_recommendation — the
weekly hold/single/aggressive transfer recommendation, built by
services/fpl_xp + services/fpl_optimiser and re-checked by
services/fpl_validate before it's ever returned. The LLM never picks
players or authors a rationale (PHASE2-BRIEF.md §4/§5) — every fact in the
recommendation object comes from this module's solver output.

Each tool is `async def tool_name(conn, **kwargs) -> dict`, JSON-serialisable,
and returns {"error": "..."} on failure instead of raising (§4.2 of
TOOL_CALLING_DESIGN.md).
"""

from __future__ import annotations

import collections
import dataclasses
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import config
from services import (
    fpl_calendar,
    fpl_chips,
    fpl_client,
    fpl_elite,
    fpl_external,
    fpl_league,
    fpl_signals,
    fpl_xp,
    fpl_xp_v1,
)
from services.fpl_optimiser import (
    BENCH_WEIGHT,
    HIT_COST_PER_TRANSFER,
    MAX_FREE_TRANSFERS,
    RECOMMENDATION_BIAS_PER_HIT,
    Candidate,
    OptimiserInfeasible,
    SolveResult,
    compute_selling_price,
    free_transfers_next_week,
    pick_lineup,
    plan_value,
    verify_squad_value,
)
from services.fpl_optimiser import solve as _solve
from services.fpl_optimiser import POS as _OPT_POS
from services.fpl_validate import validate_solve
from storage.models import (
    add_preference,
    get_active_preferences,
    get_active_rivals,
    get_all_gameweeks,
    get_gameweek,
    get_gameweek_shape,
    get_latest_my_picks_gw,
    get_latest_rival_picks_gw,
    get_latest_rival_picks_gw_before,
    get_my_history,
    get_my_picks,
    get_next_gameweek,
    get_rival_history_for_entry,
    get_rival_history_row,
    get_rival_picks,
    get_xp_model_versions,
    get_elite_picks,
    get_latest_recommendation,
    get_xp_predictions,
    log_recommendation,
    log_xp_predictions,
    prune_expired_preferences,
    set_acknowledged,
    upsert_gameweek_shape,
    upsert_gameweeks,
)

logger = logging.getLogger(__name__)

_TZ = config.TZ

_POSITION_NAMES = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
_STATUS_LABELS = {
    "d": "doubtful",
    "i": "injured",
    "s": "suspended",
    "u": "unavailable",
    "n": "not available",
}
_CHIP_TYPES = ["wildcard", "freehit", "3xc", "bboost"]
_CHIP_NAMES = {"wildcard": "Wildcard", "freehit": "Free Hit", "3xc": "Triple Captain", "bboost": "Bench Boost"}
_SET1_LAST_GW = 19  # PHASE1-BRIEF.md §1: set 1 expires at the GW19 deadline

# ── Phase 2 constants ─────────────────────────────────────────────────────────

_HORIZON = 5  # gameweeks — PHASE2-BRIEF.md §3
# fpl_squad_v0.py's --min-minutes=900 default is calibrated against *last
# season's* minutes (a completed 38-gameweek sample, so 900 sensibly means
# "an established starter"). This module instead reads bootstrap-static's
# `minutes`, which is *this* season's cumulative minutes — 0 at kickoff,
# ~90/gameweek after. Using the same 900 floor here was a real bug: before
# ~GW10 no outfield player has 900 minutes yet, so it silently filtered the
# entire non-owned player pool to zero, making every transfer option
# infeasible (confirmed live at GW3 — every non-owned candidate excluded,
# `single`/`aggressive` had no player left to bring in). Scale the floor to
# how many gameweeks have actually been possible so far instead.
_MIN_MINUTES_FOR_CANDIDACY = 900


def _candidacy_minutes_floor(start_gw: int) -> int:
    """Minutes-this-season floor for candidacy, scaled to the season's progress
    so the filter still means "established starter" at GW3 as well as GW30."""
    elapsed_gws = max(start_gw - 1, 0)
    possible_minutes = elapsed_gws * 90
    return min(_MIN_MINUTES_FOR_CANDIDACY, round(0.5 * possible_minutes))
_PREFERENCE_EXPIRY_DAYS = 21  # ~3 gameweeks — long enough to matter, short enough an
# October whim doesn't quietly distort the squad in March (PHASE2-BRIEF.md §6)

_CHIP_DOCTRINE = {
    1: {
        "wildcard": "Wildcard GW5-9",
        "freehit": "Free Hit on the first genuine blank, or by GW17",
        "3xc": "Triple Captain vs a promoted side at home",
        "bboost": "Bench Boost right after the first Wildcard",
    },
    2: {
        "wildcard": "Wildcard for the GW26-30 DGW/BGW run-up",
        "freehit": "Free Hit for the biggest blank (GW33 looks likely)",
        "3xc": "Triple Captain in a double gameweek",
        "bboost": "Bench Boost in a double gameweek",
    },
}


def _not_configured() -> dict | None:
    if not config.FPL_ENABLED or not config.FPL_TEAM_ID or not config.FPL_LEAGUE_ID:
        return {"error": "FPL is not configured (FPL_ENABLED/FPL_TEAM_ID/FPL_LEAGUE_ID)"}
    return None


def now_utc() -> datetime:
    return datetime.now(tz=timezone.utc)


def element_index(data: dict) -> dict[int, dict]:
    return {e["id"]: e for e in data["elements"]}


def team_index(data: dict) -> dict[int, dict]:
    return {t["id"]: t for t in data["teams"]}


def status_flag(element: dict) -> str | None:
    """Human label if the player isn't fully available, else None."""
    status = element.get("status", "a")
    if status == "a":
        return None
    label = _STATUS_LABELS.get(status, status)
    news = element.get("news") or ""
    chance = element.get("chance_of_playing_next_round")
    parts = [label]
    if chance is not None:
        parts.append(f"{chance}% chance of playing")
    if news:
        parts.append(news)
    return " — ".join(parts)


def sync_gameweeks_from_bootstrap(conn: sqlite3.Connection, data: dict) -> None:
    """Upsert the gameweeks table from bootstrap-static's events list."""
    rows = [
        {
            "gw": ev["id"],
            "deadline_utc": ev["deadline_time"],
            "is_current": int(bool(ev["is_current"])),
            "is_next": int(bool(ev["is_next"])),
            "finished": int(bool(ev["finished"])),
            "data_checked": int(bool(ev["data_checked"])),
        }
        for ev in data["events"]
    ]
    upsert_gameweeks(conn, rows)


def target_gameweek(conn: sqlite3.Connection) -> dict | None:
    """The gameweek to show reminders/status for: nearest upcoming deadline, else the current one."""
    upcoming = get_next_gameweek(conn, now_utc().isoformat())
    if upcoming:
        return upcoming
    return get_gameweek(conn, _current_gw_fallback(conn))


def _current_gw_fallback(conn: sqlite3.Connection) -> int:
    from storage.models import get_current_gameweek

    current = get_current_gameweek(conn)
    return current["gw"] if current else 1


def format_countdown(deadline_utc_iso: str) -> str:
    deadline = fpl_client.parse_utc(deadline_utc_iso)
    delta = deadline - now_utc()
    if delta.total_seconds() <= 0:
        return "deadline passed"
    hours, remainder = divmod(int(delta.total_seconds()), 3600)
    minutes = remainder // 60
    if hours >= 24:
        days, hours = divmod(hours, 24)
        return f"{days}d {hours}h {minutes}m"
    return f"{hours}h {minutes}m"


def format_deadline_london(deadline_utc_iso: str) -> str:
    return fpl_client.parse_utc(deadline_utc_iso).astimezone(_TZ).strftime("%a %d %b, %H:%M")


def owned_element_ids(conn: sqlite3.Connection) -> tuple[int, list[int]] | tuple[None, list]:
    """(gw, [element_id, ...]) for the most recently synced squad, or (None, []) if none yet."""
    gw = get_latest_my_picks_gw(conn)
    if gw is None:
        return None, []
    picks = get_my_picks(conn, gw)
    return gw, [p["element_id"] for p in picks]


def build_squad_rows(
    picks: list[dict],
    elements: dict[int, dict],
    teams: dict[int, dict],
    selling_price: dict[int, int] | None = None,
) -> list[dict]:
    """Merge my_picks rows with bootstrap element data into a display-ready list, squad order.

    price is the market price; sell_price (when selling_price is given) is what
    the player would sell for under FPL's half-the-rise rule — the number that
    matters for a transfer, and what Ollie sees in the app's transfer screen."""
    rows = []
    for p in picks:
        el = elements.get(p["element_id"])
        if el is None:
            continue
        rows.append({
            "element_id": p["element_id"],
            "name": el["web_name"],
            "team": teams.get(el["team"], {}).get("short_name", "?"),
            "position": _POSITION_NAMES.get(el["element_type"], "?"),
            "price": fpl_client.price_to_gbp(el["now_cost"]),
            "sell_price": (
                fpl_client.price_to_gbp(selling_price[p["element_id"]])
                if selling_price and p["element_id"] in selling_price else None
            ),
            "is_captain": bool(p["is_captain"]),
            "is_vice": bool(p["is_vice"]),
            "multiplier": p["multiplier"],
            "starting": p["multiplier"] > 0,
            "flag": status_flag(el),
        })
    return rows


def normalize_history_rows(hist: dict) -> list[dict]:
    """entry/{id}/history/'s 'current' list uses 'event'/'value'/'event_transfers*' field
    names and keeps chip usage in a separate top-level 'chips' list — normalise both into
    our my_history row shape (gw, points, total_points, overall_rank, bank, team_value,
    transfers, transfer_cost, chip) so the rest of this module and bot/fpl_jobs.py only
    ever deal with one shape.
    """
    chip_by_gw = {c["event"]: c["name"] for c in hist.get("chips", [])}
    rows = []
    for r in hist.get("current", []):
        gw = r["event"]
        rows.append({
            "gw": gw,
            "points": r.get("points"),
            "total_points": r.get("total_points"),
            "overall_rank": r.get("overall_rank"),
            "bank": r.get("bank"),
            "team_value": r.get("value"),
            "transfers": r.get("event_transfers"),
            "transfer_cost": r.get("event_transfers_cost"),
            "chip": chip_by_gw.get(gw),
        })
    return rows


def compute_free_transfers(history_rows: list[dict]) -> int:
    """Simulate the rolling free-transfer balance (max 5, since the 2023/24 rule change).

    GW1 has no free-transfer concept (unlimited, no cost) so simulation starts
    at FT=1 heading into GW2. A wildcard/free hit GW keeps the saved balance
    exactly as it was — neither consumed nor topped up. (It used to add one,
    as if no transfers were made; Ollie's real 2026 history only matches the
    FPL app's free-transfer count without that +1 — audit, 22 Oct 2026.)
    """
    ft = 1
    for row in sorted(history_rows, key=lambda r: r["gw"]):
        if row["gw"] < 2:
            continue
        chip = row.get("chip")
        if chip in ("wildcard", "freehit"):
            continue
        transfers_made = row.get("transfers") or 0
        cost = row.get("transfer_cost") or 0
        paid_transfers = cost // 4
        free_used = min(max(transfers_made - paid_transfers, 0), ft)
        ft = min(max(ft - free_used, 0) + 1, 5)
    return ft


def chips_used_by_set(history_rows: list[dict]) -> dict[int, set[str]]:
    """{1: {chips used in GW1-19}, 2: {chips used in GW20-38}}."""
    used: dict[int, set[str]] = {1: set(), 2: set()}
    for row in history_rows:
        chip = row.get("chip")
        if not chip or chip not in _CHIP_TYPES:
            continue
        set_num = 1 if row["gw"] <= _SET1_LAST_GW else 2
        used[set_num].add(chip)
    return used


def active_chip_set(gw: int) -> int:
    return 1 if gw <= _SET1_LAST_GW else 2


# ── LLM-facing tools ──────────────────────────────────────────────────────────


async def get_fpl_squad(conn: sqlite3.Connection) -> dict:
    """`/fpl` — squad with prices/flags, last GW points, overall rank, league position, next deadline."""
    err = _not_configured()
    if err:
        return err
    try:
        data = await fpl_client.bootstrap()
        sync_gameweeks_from_bootstrap(conn, data)
        elements = element_index(data)
        teams = team_index(data)

        gw, owned = owned_element_ids(conn)
        selling = None
        if gw:
            try:
                basis = cost_basis(set(owned), await fpl_client.transfers(config.FPL_TEAM_ID), elements)
                selling = {eid: compute_selling_price(basis[eid], elements[eid]["now_cost"])
                           for eid in owned if eid in elements}
            except Exception as exc:  # sell prices are a nice-to-have; never block /fpl on them
                logger.warning("get_fpl_squad: sell prices unavailable: %s", exc)
        squad = build_squad_rows(get_my_picks(conn, gw), elements, teams, selling) if gw else []

        hist = await fpl_client.entry_history(config.FPL_TEAM_ID)
        past = normalize_history_rows(hist)
        last_gw_row = past[-1] if past else None

        league_data = await fpl_client.league(config.FPL_LEAGUE_ID)
        my_standing = next(
            (r for r in league_data.get("standings", {}).get("results", [])
             if r["entry"] == config.FPL_TEAM_ID),
            None,
        )

        tgw = target_gameweek(conn)

        return {
            "squad": squad,
            "squad_gw": gw,
            "flagged_players": [p for p in squad if p["flag"]],
            "last_gw_points": last_gw_row.get("points") if last_gw_row else None,
            "overall_rank": last_gw_row.get("overall_rank") if last_gw_row else None,
            "bank": fpl_client.price_to_gbp(last_gw_row["bank"]) if last_gw_row and last_gw_row.get("bank") is not None else None,
            "team_value": fpl_client.price_to_gbp(last_gw_row["team_value"]) if last_gw_row and last_gw_row.get("team_value") is not None else None,
            # FPL's public API only reveals bank/transfers as of each deadline —
            # say so, rather than present it as live (Ollie: "bank ... wrong").
            "bank_note": (
                f"as of the GW{last_gw_row['gw']} deadline — transfers made since won't show "
                "until the next deadline passes"
            ) if last_gw_row else None,
            "free_transfers": compute_free_transfers(past),
            "league_name": league_data.get("league", {}).get("name"),
            "league_rank": my_standing.get("rank") if my_standing else None,
            "league_total_players": len(league_data.get("standings", {}).get("results", [])),
            "next_gw": tgw["gw"] if tgw else None,
            "next_deadline_london": format_deadline_london(tgw["deadline_utc"]) if tgw else None,
            "next_deadline_countdown": format_countdown(tgw["deadline_utc"]) if tgw else None,
        }
    except Exception as exc:
        logger.warning("get_fpl_squad failed: %s", exc)
        return {"error": str(exc)}


async def get_fpl_team(conn: sqlite3.Connection) -> dict:
    """`/fpl team` — squad only, grouped by position, captain/vice marked."""
    err = _not_configured()
    if err:
        return err
    try:
        data = await fpl_client.bootstrap()
        sync_gameweeks_from_bootstrap(conn, data)
        elements = element_index(data)
        teams = team_index(data)

        gw, _ = owned_element_ids(conn)
        if gw is None:
            return {"found": False, "message": "No squad on record yet — I'll read it from the API once a deadline has passed."}

        squad = build_squad_rows(get_my_picks(conn, gw), elements, teams)
        by_position: dict[str, list[dict]] = {"GKP": [], "DEF": [], "MID": [], "FWD": []}
        for p in squad:
            by_position.setdefault(p["position"], []).append(p)

        return {"found": True, "gw": gw, "by_position": by_position}
    except Exception as exc:
        logger.warning("get_fpl_team failed: %s", exc)
        return {"error": str(exc)}


async def get_fpl_league(conn: sqlite3.Connection) -> dict:
    """`/fpl league` — mini-league table with rank movement since last GW,
    plus PHASE3-BRIEF.md Step 4's "New output": chips used by each rival,
    template holes (players 4+ rivals own that Ollie doesn't), Ollie's own
    differentials, and the captain picks of managers currently ranked above
    him. The rival-derived fields are computed from the most recently synced
    gameweek of rival picks (see get_latest_rival_picks_gw) — they read as
    empty/omitted rather than erroring when no rival data has synced yet
    (e.g. GW1, or _sync_rivals hasn't run yet), same convention as every
    other tool in this module."""
    err = _not_configured()
    if err:
        return err
    try:
        league_data = await fpl_client.league(config.FPL_LEAGUE_ID)
        results = league_data.get("standings", {}).get("results", [])
        table = [
            {
                "rank": r["rank"],
                "last_rank": r["last_rank"],
                "movement": (r["last_rank"] - r["rank"]) if r["last_rank"] else 0,
                "entry_id": r["entry"],
                "team_name": r["entry_name"],
                "manager_name": r["player_name"],
                "total_points": r["total"],
                "is_me": r["entry"] == config.FPL_TEAM_ID,
            }
            for r in results
        ]
        result = {"league_name": league_data.get("league", {}).get("name"), "table": table}

        my_row = next((row for row in table if row["is_me"]), None)
        ref_gw = get_latest_rival_picks_gw(conn)
        active_rivals = {r["entry_id"]: r for r in get_active_rivals(conn)}
        if ref_gw is not None and active_rivals:
            data = await fpl_client.bootstrap()
            elements = element_index(data)
            _, owned = owned_element_ids(conn)
            my_squad = set(owned)

            rival_squads: dict[int, set[int]] = {}
            for entry_id in active_rivals:
                picks = get_rival_picks(conn, ref_gw, entry_id)
                if picks:
                    rival_squads[entry_id] = {p["element_id"] for p in picks}

            if my_squad and rival_squads:
                result["my_differentials"] = sorted(
                    elements[e]["web_name"] for e in fpl_league.my_differentials(my_squad, rival_squads) if e in elements
                )
                result["template_holes"] = sorted(
                    elements[e]["web_name"] for e in fpl_league.league_template_holes(my_squad, rival_squads) if e in elements
                )

            if my_row is not None:
                captains_above = []
                for entry_id, squad in rival_squads.items():
                    rival = active_rivals[entry_id]
                    picks = get_rival_picks(conn, ref_gw, entry_id)
                    captain_pick = next((p for p in picks if p["multiplier"] >= 2), None)
                    if captain_pick and captain_pick["element_id"] in elements:
                        row = next((t for t in table if t["entry_id"] == entry_id), None)
                        if row and row["rank"] < my_row["rank"]:
                            captains_above.append({
                                "manager_name": rival["player_name"],
                                "captain": elements[captain_pick["element_id"]]["web_name"],
                            })
                result["captains_above"] = captains_above

            chips_by_rival = []
            for entry_id, rival in active_rivals.items():
                used = [row["chip"] for row in get_rival_history_for_entry(conn, entry_id) if row.get("chip")]
                if used:
                    chips_by_rival.append({"manager_name": rival["player_name"], "chips_used": used})
            if chips_by_rival:
                result["chips_used_by_rivals"] = chips_by_rival

        return result
    except Exception as exc:
        logger.warning("get_fpl_league failed: %s", exc)
        return {"error": str(exc)}


_WIDELY_BOUGHT_THRESHOLD = 3  # PHASE3-ADDENDUM.md §0: "several rivals at once" is the strongest small-league signal


async def get_fpl_gw_review(conn: sqlite3.Connection, gw: int) -> dict:
    """PHASE3-ADDENDUM.md §B + §0's "track rival transfers week to week":
    the post-gameweek differential report against the league leader (captain/
    bench/squad decomposition of the points gap) plus what each rival bought
    and sold this week. Needs my_history and rival_picks/rival_history for
    `gw` to already be synced (post-deadline sync populates both) — returns
    {"error": ...} rather than a partial report if they aren't there yet.
    """
    err = _not_configured()
    if err:
        return err
    try:
        # The model has taken "last week" to mean the upcoming gameweek
        # (Telegram, 22 Oct 2026) — name the latest finished one so it can
        # answer with that instead of just reporting "not synced".
        latest = _latest_final_gw(conn)
        if latest is not None and gw > latest:
            return {
                "error": (
                    f"GW{gw} hasn't finished yet — the latest finished gameweek is GW{latest}, "
                    "which is what 'last week' means. Use that."
                ),
                "latest_final_gw": latest,
            }
        my_hist = get_my_history(conn, gw)
        if my_hist is None or my_hist.get("points") is None:
            return {"error": f"GW{gw} points not synced yet"}

        data = await fpl_client.bootstrap()
        elements = element_index(data)
        names = {eid: el["web_name"] for eid, el in elements.items()}

        league_data = await fpl_client.league(config.FPL_LEAGUE_ID)
        results = league_data.get("standings", {}).get("results", [])
        leader = min(results, key=lambda r: r["rank"], default=None)

        decomposition = None
        if leader is not None and leader["entry"] != config.FPL_TEAM_ID:
            rival_hist = get_rival_history_row(conn, gw, leader["entry"])
            my_picks_rows = get_my_picks(conn, gw)
            rival_picks_rows = get_rival_picks(conn, gw, leader["entry"])
            if rival_hist and rival_hist.get("points") is not None and my_picks_rows and rival_picks_rows:
                live_points = await fpl_client.live(gw)
                my_picks_fmt = [{"element_id": p["element_id"], "multiplier": p["multiplier"]} for p in my_picks_rows]
                rival_picks_fmt = [{"element_id": p["element_id"], "multiplier": p["multiplier"]} for p in rival_picks_rows]
                full_result = fpl_league.gw_review_decomposition(
                    my_points=my_hist["points"], my_picks=my_picks_fmt, my_live_points=live_points,
                    rival_name=leader["player_name"], rival_points=rival_hist["points"],
                    rival_picks=rival_picks_fmt, rival_live_points=live_points, names=names,
                    positions={eid: _POSITION_NAMES.get(el["element_type"]) for eid, el in elements.items()},
                )
                decomposition = {**full_result, "vs_rival": {**full_result["vs_rival"], "entry_id": leader["entry"]}}

        rival_transfers = []
        buy_counts: collections.Counter[int] = collections.Counter()
        for rival in get_active_rivals(conn):
            curr = get_rival_picks(conn, gw, rival["entry_id"])
            if not curr:
                continue
            prev_gw = get_latest_rival_picks_gw_before(conn, rival["entry_id"], gw)
            if prev_gw is None:
                continue
            prev = get_rival_picks(conn, prev_gw, rival["entry_id"])
            diff = fpl_league.rival_transfers_from_diff(
                {p["element_id"] for p in prev}, {p["element_id"] for p in curr},
            )
            if diff["in"] or diff["out"]:
                rival_transfers.append({
                    "manager_name": rival["player_name"],
                    "in": [names.get(e, str(e)) for e in diff["in"]],
                    "out": [names.get(e, str(e)) for e in diff["out"]],
                })
                buy_counts.update(diff["in"])

        widely_bought = [
            {"player": names.get(eid, str(eid)), "rival_count": n}
            for eid, n in buy_counts.items() if n >= _WIDELY_BOUGHT_THRESHOLD
        ]

        return {
            "gw": gw,
            "my_points": my_hist["points"],
            "decomposition": decomposition,
            "rival_transfers": rival_transfers,
            "widely_bought": widely_bought,
        }
    except Exception as exc:
        logger.warning("get_fpl_gw_review failed: %s", exc)
        return {"error": str(exc)}


# ── Pre-deadline league analysis (W6, Oct 2026) ───────────────────────────
# Ollie: "when I get my first message ahead of the gameweek transfer deadline
# I want some good analysis on why I gained / lost on the group, and what I
# need to change for my next week". Everything here is deterministic fact;
# bot/fpl_jobs.py may add a short AI summary on top, but only one whose
# numbers all come from these facts.


def _latest_final_gw(conn: sqlite3.Connection) -> int | None:
    """Most recent gameweek whose points/ranks are final in my_history
    (bot/fpl_jobs._finalise_history marks these 'history_final')."""
    row = conn.execute(
        "SELECT MAX(gw) AS gw FROM notifications_sent WHERE kind = 'history_final'"
    ).fetchone()
    return row["gw"] if row else None


def _ordinal(n: int) -> str:
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


async def build_pre_deadline_facts(conn: sqlite3.Connection, gw: int | None = None) -> dict:
    """Why Ollie gained or lost ground in the mini-league in gameweek `gw`
    (default: the latest final one), and what the league is doing that he
    isn't — as plain numbers, for the T-24h analysis message and the
    get_fpl_league_analysis tool."""
    err = _not_configured()
    if err:
        return err
    try:
        latest = _latest_final_gw(conn)
        note = None
        if gw and latest is not None and gw > latest:
            # "Last week" read as the upcoming gameweek — answer for the
            # latest finished one and say so, rather than erroring.
            note = f"GW{gw} hasn't finished yet, so this is GW{latest}, the latest finished gameweek."
            gw = latest
        gw = gw or latest
        my_hist = get_my_history(conn, gw) if gw else None
        if not gw or my_hist is None or my_hist.get("points") is None:
            return {"error": "no finished gameweek with final points yet"}

        data = await fpl_client.bootstrap()
        elements = element_index(data)
        names = {eid: el["web_name"] for eid, el in elements.items()}
        positions = {eid: _POSITION_NAMES.get(el["element_type"]) for eid, el in elements.items()}
        live = await fpl_client.live(gw)
        my_picks = [{"element_id": p["element_id"], "multiplier": p["multiplier"]} for p in get_my_picks(conn, gw)]

        league_data = await fpl_client.league(config.FPL_LEAGUE_ID)
        standings = sorted(league_data.get("standings", {}).get("results", []), key=lambda r: r["rank"])
        me = next((r for r in standings if r["entry"] == config.FPL_TEAM_ID), None)
        above = next((r for r in reversed(standings) if me and r["rank"] < me["rank"]), None)

        rival_points: dict[int, int] = {}
        rival_squads: dict[int, set[int]] = {}
        for rival in get_active_rivals(conn):
            hist = get_rival_history_row(conn, gw, rival["entry_id"])
            if hist and hist.get("points") is not None:
                rival_points[rival["entry_id"]] = hist["points"]
            picks = get_rival_picks(conn, gw, rival["entry_id"])
            if picks:
                rival_squads[rival["entry_id"]] = {p["element_id"] for p in picks}
        all_points = [my_hist["points"], *rival_points.values()]

        # Gap decomposition vs the leader and vs whoever is directly above.
        targets = []
        if me and standings and standings[0]["entry"] != config.FPL_TEAM_ID:
            targets.append(standings[0])
            if above and above["entry"] != standings[0]["entry"]:
                targets.append(above)
        comparisons = []
        for target in targets:
            r_picks = get_rival_picks(conn, gw, target["entry"])
            if target["entry"] not in rival_points or not r_picks:
                continue
            result = fpl_league.gw_review_decomposition(
                my_points=my_hist["points"], my_picks=my_picks, my_live_points=live,
                rival_name=target["player_name"], rival_points=rival_points[target["entry"]],
                rival_picks=[{"element_id": p["element_id"], "multiplier": p["multiplier"]} for p in r_picks],
                rival_live_points=live, names=names, positions=positions,
            )
            comparisons.append({
                "name": target["player_name"],
                "points": rival_points[target["entry"]],
                "gap": result["vs_rival"]["gap"],
                "causes": [{"cause": d["cause"], "delta": d["delta"], "detail": d["detail"]}
                           for d in result["decomposition"]],
            })

        captain = next((p for p in my_picks if p["multiplier"] in (2, 3)), None)
        starters = [p for p in my_picks if p["multiplier"] > 0]
        best = max(starters, key=lambda p: live.get(p["element_id"], 0), default=None)
        captain_facts = {
            "name": names.get(captain["element_id"]) if captain else None,
            "points": live.get(captain["element_id"], 0) if captain else 0,
            "multiplier": captain["multiplier"] if captain else 0,
            "best_starter": names.get(best["element_id"]) if best else None,
            "best_starter_points": live.get(best["element_id"], 0) if best else 0,
        }

        transfers = [
            {"in": names.get(t["element_in"], str(t["element_in"])), "in_points": live.get(t["element_in"], 0),
             "out": names.get(t["element_out"], str(t["element_out"])), "out_points": live.get(t["element_out"], 0)}
            for t in await fpl_client.transfers(config.FPL_TEAM_ID) if t.get("event") == gw
        ]
        hit_cost = my_hist.get("transfer_cost") or 0

        my_squad = {p["element_id"] for p in my_picks}
        min_owners = max(2, -(-len(rival_squads) // 2))  # owned by at least half the league
        holes = fpl_league.league_template_holes(my_squad, rival_squads, min_owners=min_owners) if rival_squads else set()
        owners = collections.Counter(e for squad in rival_squads.values() for e in squad)
        template_holes = [
            {"name": names.get(eid, str(eid)), "rivals_owning": owners[eid], "rivals": len(rival_squads)}
            for eid in sorted(holes, key=lambda e: (-owners[e], names.get(e, "")))
        ]

        flagged = [
            {"name": elements[eid]["web_name"], "flag": status_flag(elements[eid])}
            for eid in sorted(my_squad) if eid in elements and status_flag(elements[eid])
        ]

        review = await get_fpl_gw_review(conn, gw)
        tgw = target_gameweek(conn)
        return {
            "gw": gw,
            "next_gw": tgw["gw"] if tgw else None,
            "my_points": my_hist["points"],
            "league_average": round(sum(all_points) / len(all_points), 1),
            "league_rank": me["rank"] if me else None,
            "league_rank_before": me.get("last_rank") if me else None,
            "league_size": len(standings),
            "total_gap_to_leader": (me["total"] - standings[0]["total"]) if me and standings else None,
            "total_gap_to_above": (me["total"] - above["total"]) if me and above else None,
            "comparisons": comparisons,
            "captain": captain_facts,
            "bench_points": my_hist.get("points_on_bench") or 0,
            "bench_decision": _named_bench_swap(fpl_league.best_bench_swap(my_picks, live, positions), names),
            "transfers": transfers,
            "transfer_net": sum(t["in_points"] - t["out_points"] for t in transfers) - hit_cost,
            "hit_cost": hit_cost,
            "rival_moves": review.get("rival_transfers", []) if "error" not in review else [],
            "widely_bought": review.get("widely_bought", []) if "error" not in review else [],
            "template_holes": template_holes,
            "flagged": flagged,
            **({"note": note} if note else {}),
        }
    except Exception as exc:
        logger.warning("build_pre_deadline_facts failed: %s", exc)
        return {"error": str(exc)}


async def reconcile_with_recommendation(conn: sqlite3.Connection, gw: int) -> dict | None:
    """Robin's last recommendation for `gw` vs what Ollie actually fielded —
    the record the GW1-14 post-mortem couldn't produce. None if there was no
    logged recommendation or no synced picks.

    Points are raw player scores with the multipliers as fielded, before
    auto-subs and hits, for both sides — a like-for-like comparison of the
    two teams, not a reconstruction of the official score."""
    rec = get_latest_recommendation(conn, gw)
    picks = get_my_picks(conn, gw)
    if rec is None or not picks:
        return None
    squad = {p["element_id"] for p in picks}
    transfers = json.loads(rec["transfers_json"])
    actual_captain = next((p["element_id"] for p in picks if p["is_captain"]), None)
    points = await fpl_client.live(gw)
    rec_xi = json.loads(rec["xi_json"])
    robin_points = sum(points.get(e, 0) for e in rec_xi) + points.get(rec["captain"], 0)
    your_points = sum(points.get(p["element_id"], 0) * p["multiplier"] for p in picks)
    return {
        "gw": gw,
        "transfers_recommended": len(transfers),
        "transfers_followed": sum(1 for t in transfers if t["in"] in squad),
        "captain_recommended": rec["captain"],
        "captain_followed": actual_captain == rec["captain"],
        "robin_xi_points": robin_points,
        "your_points": your_points,
    }


async def get_fpl_model_accuracy(conn: sqlite3.Connection, gw: int | None = None) -> dict:
    """W5 calibration: how close each logged xP model came to the points
    players actually scored in a finished gameweek (default: the latest
    final one). Compared only on players every model predicted, so v0 and
    v1 are judged on the same group. Lower mean_abs_error is better; bias
    above 0 means the model over-predicts."""
    err = _not_configured()
    if err:
        return err
    try:
        gw = gw or _latest_final_gw(conn)
        if not gw:
            return {"error": "no finished gameweek with final points yet"}
        versions = get_xp_model_versions(conn, gw)
        if not versions:
            return {"error": f"no predictions were logged for GW{gw}"}
        predictions = {v: get_xp_predictions(conn, gw, v) for v in versions}
        common = set.intersection(*(set(p) for p in predictions.values()))
        if not common:
            return {"error": f"the models logged for GW{gw} share no players to compare"}
        live = await fpl_client.live(gw)
        models = {}
        for version, preds in predictions.items():
            errors = [preds[eid] - live.get(eid, 0) for eid in common]
            models[version] = {
                "mean_abs_error": round(sum(abs(e) for e in errors) / len(errors), 2),
                "bias": round(sum(errors) / len(errors), 2),
            }
        return {"gw": gw, "players_compared": len(common), "models": models}
    except Exception as exc:
        logger.warning("get_fpl_model_accuracy failed: %s", exc)
        return {"error": str(exc)}


def _named_bench_swap(swap: dict | None, names: dict[int, str]) -> dict | None:
    if not swap:
        return None
    return {**swap, "bench": names.get(swap["bench"], str(swap["bench"])),
            "starter": names.get(swap["starter"], str(swap["starter"]))}


def format_pre_deadline_facts(facts: dict) -> list[str]:
    """The deterministic half of the analysis message — always sent, whether
    or not an AI summary is added on top."""
    lines = [f"League check — GW{facts['gw']}"]
    rank = facts.get("league_rank")
    if rank:
        before = facts.get("league_rank_before")
        move = ""
        if before and before != rank:
            move = f", {'up' if rank < before else 'down'} {abs(before - rank)}"
        elif before:
            move = ", no change"
        lines.append(
            f"{facts['my_points']} pts vs a league average of {facts['league_average']:g} — "
            f"{_ordinal(rank)} of {facts['league_size']}{move}."
        )
    gaps = []
    if facts.get("total_gap_to_above") is not None:
        gaps.append(f"{facts['total_gap_to_above']:+d} to the place above")
    if facts.get("total_gap_to_leader") is not None:
        gaps.append(f"{facts['total_gap_to_leader']:+d} to the leader")
    if gaps:
        lines.append("Overall: " + ", ".join(gaps) + ".")

    for c in facts.get("comparisons", []):
        lines += ["", f"vs {c['name']} ({c['points']}, {c['gap']:+d}):"]
        for cause in c["causes"]:
            lines.append(f"- {cause['cause'].capitalize()} ({cause['delta']:+d}): {cause['detail']}")

    cap = facts.get("captain") or {}
    lines.append("")
    if cap.get("name"):
        line = f"Captain: {cap['name']} {cap['points']}x{cap['multiplier']}"
        if cap.get("best_starter") and cap["best_starter"] != cap["name"]:
            line += f" (best starter: {cap['best_starter']} {cap['best_starter_points']})"
        lines.append(line + ".")
    swap = facts.get("bench_decision")
    if swap:
        lines.append(
            f"Bench call: {swap['bench']} ({swap['bench_points']}) sat while {swap['starter']} "
            f"({swap['starter_points']}) started — cost {swap['cost']}."
        )
    else:
        lines.append("Bench call: no swap would have scored more.")
    if facts.get("transfers"):
        moves = "; ".join(f"{t['in']} in ({t['in_points']}), {t['out']} out ({t['out_points']})"
                          for t in facts["transfers"])
        hit = f" after a -{facts['hit_cost']} hit" if facts.get("hit_cost") else ""
        lines.append(f"Transfers: {moves} — net {facts['transfer_net']:+d}{hit}.")

    if facts.get("template_holes"):
        holes = ", ".join(f"{h['name']} ({h['rivals_owning']}/{h['rivals']} rivals)" for h in facts["template_holes"][:4])
        lines.append(f"League template you don't own: {holes}.")
    for w in facts.get("widely_bought", []):
        lines.append(f"{w['rival_count']} rivals bought {w['player']} last week.")
    if facts.get("flagged"):
        lines.append("Flagged in your squad: " + ", ".join(f"{f['name']} ({f['flag']})" for f in facts["flagged"]) + ".")
    return lines


_INTL_BREAK_END = "2026-10-06"  # FPL-CONTEXT.md §1: merged 2026/27 break runs 21 Sept-6 Oct
_WILDCARD1_RANGE = (5, 9)
_FREEHIT1_FALLBACK_GW = 17  # FPL-CONTEXT.md §2.7: spend it rather than lose it if nothing's appeared by ~GW17
_FREEHIT2_FALLBACK_GW = 33  # FPL-STATUS.md: GW33 collides with the FA Cup semis
_PREMIUM_COST_TENTHS = 90  # £9.0m+, per FPL-CONTEXT.md §2.5's premium threshold


def _wildcard1_target(conn: sqlite3.Connection, current_gw: int) -> tuple[int, str]:
    """First gameweek at/after the Sept international break, clamped to the
    doctrine's GW5-9 window — FPL-CONTEXT.md §2.7's stated reasoning is that by
    then minutes data, post-window signings, and World Cup fitness have all
    resolved. Overdue (current gw already past the window) collapses to
    "play now" rather than a stale past gameweek."""
    lo, hi = _WILDCARD1_RANGE
    if current_gw > hi:
        return current_gw, f"overdue — the GW{lo}-{hi} window has passed, play it now"
    rows = [r for r in get_all_gameweeks(conn) if lo <= r["gw"] <= hi]
    after_break = sorted(r["gw"] for r in rows if r["deadline_utc"] >= f"{_INTL_BREAK_END}T00:00:00Z")
    gw = max(after_break[0], current_gw) if after_break else hi
    return gw, f"first gameweek after the Sept international break, within the GW{lo}-{hi} window"


def _first_blank_gw(shapes: dict[int, dict], start_gw: int, end_gw: int) -> int | None:
    for gw in range(start_gw, end_gw + 1):
        shape = shapes.get(gw)
        if shape and shape.get("blanks"):
            return gw
    return None


def _biggest_double_gw(shapes: dict[int, dict], start_gw: int, end_gw: int) -> int | None:
    best_gw, best_count = None, 0
    for gw in range(start_gw, end_gw + 1):
        shape = shapes.get(gw)
        count = len(shape["doubles"]) if shape else 0
        if count > best_count:
            best_gw, best_count = gw, count
    return best_gw


def _tc_target(
    fixtures: list[dict], elements: dict[int, dict], current_squad: set[int],
    start_gw: int, end_gw: int, prefer_doubles: bool,
) -> tuple[int, str, int] | None:
    """Best gameweek in range for Triple Captain, among currently-owned
    premiums (£9.0m+) — set 1 doctrine wants a clean single at the easiest
    fixture (lowest FDR); set 2 doctrine prefers a double. No owned premium
    (e.g. no squad synced yet) means no basis for a number, so this returns
    None rather than guessing. Returns (gw, why, element_id) — the element is
    who the armband goes on if the chip is played (replay, Dec 2026: the
    chip week came from Fernandes's fixture but the armband went to De
    Cuyper, who scored 0)."""
    premiums = [eid for eid in current_squad if elements.get(eid, {}).get("now_cost", 0) >= _PREMIUM_COST_TENTHS]
    if not premiums:
        return None
    best: tuple[float, int, str, int] | None = None  # (sort_key, gw, description, element)
    for gw in range(start_gw, end_gw + 1):
        for eid in premiums:
            el = elements[eid]
            fdr, count = fpl_xp.team_fdr_for_gw(fixtures, el["team"], gw)
            if fdr is None:
                continue
            if prefer_doubles and count == 2:
                sort_key = fdr - 10  # doubles always beat any single, ties broken by FDR
            elif not prefer_doubles and count == 1:
                sort_key = fdr
            else:
                continue
            if best is None or sort_key < best[0] or (sort_key == best[0] and gw < best[1]):
                best = (sort_key, gw, el["web_name"], eid)
    if best is None:
        return None
    sort_key, gw, name, eid = best
    kind = "double" if sort_key < 0 else "single"  # doubles are always sorted negative, see above
    return gw, f"{name}'s best-looking {kind} fixture in the window", eid


def _chip_targets(
    conn: sqlite3.Connection, active_set: int, remaining: set[str], current_gw: int,
    fixtures: list[dict], elements: dict[int, dict], current_squad: set[int], team_ids: set[int],
) -> dict[str, dict]:
    """Concrete gameweek estimate per remaining chip, even though it's provisional and
    will move as fixtures/form/injuries resolve — FPL-CONTEXT.md's chip doctrine is
    otherwise just a GW range, which isn't a plan Ollie can act on week to week."""
    end_gw = _SET1_LAST_GW if active_set == 1 else 38
    shapes = fpl_calendar.all_gameweek_shapes(fixtures, team_ids=team_ids)
    targets: dict[str, dict] = {}

    if "wildcard" in remaining:
        if active_set == 1:
            gw, why = _wildcard1_target(conn, current_gw)
        else:
            gw = _biggest_double_gw(shapes, max(current_gw, 26), end_gw) or 28
            why = "biggest detected double-gameweek run-up" if shapes.get(gw, {}).get("doubles") else "provisional midpoint of the GW26-30 run-up — no double-gameweek data visible this far out yet"
        targets["wildcard"] = {"gw": gw, "rationale": why}

    if "freehit" in remaining:
        fallback = _FREEHIT1_FALLBACK_GW if active_set == 1 else _FREEHIT2_FALLBACK_GW
        blank_gw = _first_blank_gw(shapes, current_gw, end_gw)
        gw = blank_gw or max(fallback, current_gw)
        why = "first detected blank gameweek" if blank_gw else (
            "no blank detected yet — spend it rather than lose it around here" if active_set == 1
            else "GW33 collides with the FA Cup semis — the standing target until a bigger blank shows up"
        )
        targets["freehit"] = {"gw": gw, "rationale": why}

    if "bboost" in remaining:
        if active_set == 1 and "wildcard" in targets:
            gw = targets["wildcard"]["gw"] + 1
            targets["bboost"] = {"gw": gw, "rationale": "gameweek after the Wildcard, when all 15 are fresh"}
        else:
            double_gw = _biggest_double_gw(shapes, max(current_gw, 26), end_gw)
            if double_gw:
                targets["bboost"] = {"gw": double_gw, "rationale": "biggest detected double gameweek"}

    if "3xc" in remaining:
        tc = _tc_target(fixtures, elements, current_squad, current_gw, end_gw, prefer_doubles=(active_set == 2))
        if tc:
            gw, why, eid = tc
            targets["3xc"] = {"gw": gw, "rationale": why, "element": eid}

    return targets


def _chip_signal(chips_status: dict, shape_this_gw: dict | None, targets: dict[str, dict] | None = None) -> dict:
    """Rule-based chip timing signal (PHASE2-BRIEF.md §7 point 5) — NOT the full
    multi-period chip planner from FPL-CONTEXT.md's Phase 5 build table. `play`
    only fires when THIS gameweek's own detected shape (from fpl_calendar) is a
    blank/double and the matching chip is still available; otherwise it falls
    back to the static doctrine plan from FPL-CONTEXT.md §2.7, sharpened with a
    concrete (and explicitly re-computed, so it can move) target gameweek from
    `targets` wherever one could be derived."""
    active_set = chips_status["active_set"]
    remaining = set(chips_status["remaining_current_set"])
    play = None
    if shape_this_gw:
        if shape_this_gw.get("blanks") and "freehit" in remaining:
            play = "freehit"
        elif shape_this_gw.get("doubles") and "bboost" in remaining:
            play = "bboost"
    doctrine = _CHIP_DOCTRINE[active_set]
    targets = targets or {}
    parts = []
    for c in _CHIP_TYPES:
        if c not in remaining:
            continue
        t = targets.get(c)
        if t:
            parts.append(f"{_CHIP_NAMES[c]}: aim for GW{t['gw']} ({t['rationale']})")
        else:
            parts.append(doctrine[c])
    plan = "; ".join(parts) or "all chips used for this set"
    expiry = chips_status.get("days_to_set1_expiry")
    if active_set == 1 and expiry is not None:
        plan += f"; first set expires in {expiry}d"
    return {"play": play, "plan": plan}


async def get_fpl_chips(conn: sqlite3.Connection) -> dict:
    """`/fpl chips` or 'when should I use my chips' — which chips are used, which
    remain, days until the active set expires, and a rule-based timing signal."""
    err = _not_configured()
    if err:
        return err
    try:
        data = await fpl_client.bootstrap()
        sync_gameweeks_from_bootstrap(conn, data)

        hist = await fpl_client.entry_history(config.FPL_TEAM_ID)
        past = normalize_history_rows(hist)
        used = chips_used_by_set(past)

        tgw = target_gameweek(conn)
        current_gw = tgw["gw"] if tgw else 1
        active_set = active_chip_set(current_gw)

        gw19 = get_gameweek(conn, _SET1_LAST_GW)
        days_to_set1_expiry = None
        if gw19 and active_set == 1:
            delta = fpl_client.parse_utc(gw19["deadline_utc"]) - now_utc()
            days_to_set1_expiry = max(delta.days, 0)

        result = {
            "active_set": active_set,
            "used_set1": sorted(used[1]),
            "used_set2": sorted(used[2]),
            "remaining_current_set": sorted(set(_CHIP_TYPES) - used[active_set]),
            "chip_names": _CHIP_NAMES,
            "days_to_set1_expiry": days_to_set1_expiry,
            "escalate": active_set == 1 and current_gw >= 14 and bool(set(_CHIP_TYPES) - used[1]),
        }

        remaining = set(result["remaining_current_set"])
        shape = None
        targets: dict[str, dict] = {}
        try:
            all_fixtures = await fpl_client.fixtures()
            team_ids = set(team_index(data))
            shape = fpl_calendar.gameweek_shape(all_fixtures, current_gw, team_ids=team_ids)
            if remaining:
                elements = element_index(data)
                _, owned = owned_element_ids(conn)
                targets = _chip_targets(
                    conn, active_set, remaining, current_gw,
                    all_fixtures, elements, set(owned), team_ids,
                )
        except Exception as exc:
            logger.warning("get_fpl_chips: calendar/target lookup failed, signal will fall back to doctrine text: %s", exc)
        result["targets"] = targets
        result["signal"] = _chip_signal(result, shape, targets)
        return result
    except Exception as exc:
        logger.warning("get_fpl_chips failed: %s", exc)
        return {"error": str(exc)}


async def get_fpl_calendar(conn: sqlite3.Connection, horizon: int = 8) -> dict:
    """'any blanks coming up' — blank/double gameweek report for the next
    `horizon` gameweeks, and which of them changed shape since the last check
    (a reschedule is notification-worthy — PHASE2-BRIEF.md §1)."""
    err = _not_configured()
    if err:
        return err
    try:
        data = await fpl_client.bootstrap()
        sync_gameweeks_from_bootstrap(conn, data)
        fixtures = await fpl_client.fixtures()
        teams = team_index(data)
        team_ids = set(teams)

        tgw = target_gameweek(conn)
        start_gw = tgw["gw"] if tgw else 1

        shapes = fpl_calendar.all_gameweek_shapes(fixtures, team_ids=team_ids)
        now_iso = now_utc().isoformat()

        report = []
        changed_gws = []
        for gw in range(start_gw, start_gw + horizon):
            shape = shapes.get(gw)
            if shape is None:
                continue
            blanks_json = json.dumps(shape["blanks"])
            doubles_json = json.dumps(shape["doubles"])
            prev = get_gameweek_shape(conn, gw)
            newly_notable = shape["blanks"] or shape["doubles"]
            if newly_notable and (prev is None or prev["blanks_json"] != blanks_json or prev["doubles_json"] != doubles_json):
                changed_gws.append(gw)
            upsert_gameweek_shape(conn, gw, shape["total_fixtures"], blanks_json, doubles_json, now_iso)
            if newly_notable:
                report.append({
                    "gw": gw,
                    "blanks": [teams[t]["short_name"] for t in shape["blanks"] if t in teams],
                    "doubles": [teams[t]["short_name"] for t in shape["doubles"] if t in teams],
                })

        return {
            "start_gw": start_gw,
            "horizon": horizon,
            "blank_or_double_gameweeks": report,
            "changed_since_last_check": changed_gws,
        }
    except Exception as exc:
        logger.warning("get_fpl_calendar failed: %s", exc)
        return {"error": str(exc)}


async def fpl_acknowledge(conn: sqlite3.Connection) -> dict:
    """`/fpl done` — silence the T-45m/T-15m nudges for the upcoming gameweek."""
    err = _not_configured()
    if err:
        return err
    try:
        sync_gameweeks_from_bootstrap(conn, await fpl_client.bootstrap())
        tgw = target_gameweek(conn)
        if tgw is None:
            return {"error": "no upcoming gameweek found"}
        set_acknowledged(conn, tgw["gw"], now_utc().isoformat())
        return {"acknowledged": True, "gw": tgw["gw"]}
    except Exception as exc:
        logger.warning("fpl_acknowledge failed: %s", exc)
        return {"error": str(exc)}


# ── Phase 2: recommendation engine ───────────────────────────────────────────
#
# get_fpl_recommendation assembles a candidate pool (services/fpl_xp for
# per-player horizon xP), solves hold/single/aggressive with
# services/fpl_optimiser, re-checks the chosen option with
# services/fpl_validate against the same live data it solved against, and
# only then returns the §4 output contract. If validation fails, the
# recommendation is not returned — the tool returns {"error": ...} instead,
# same convention as everywhere else, so the caller never sees a squad this
# module isn't sure about.


def cost_basis(current_squad: set[int], transfer_rows: list[dict], elements: dict[int, dict]) -> dict[int, int]:
    """Purchase price per currently-owned player.

    A player who appears in the public transfer log (entry/{id}/transfers/) has
    an exact, dated element_in_cost — use that. A player absent from the log is
    NOT an unknown: they're an initial-squad pick Robin has never seen a
    transfer for, and bootstrap-static's cost_change_start gives exactly how
    much their price has moved since the season started (now_cost = start_cost
    + cost_change_start, per the FPL API), so start_cost = now_cost -
    cost_change_start is their real bought price.

    Using now_cost directly here was a bug: it silently overstated available
    funds for any player who'd risen, since it ignored the 50% sell-on fee —
    and since this fallback covers every player never transferred, it hit an
    entire freshly-built squad (all 15, day one), not an edge case.

    Confirmed live against team 6748844 on 1 Sept 2026 (GW2): João Pedro
    (risen, cost_change_start=+1) and Muñoz (fallen, cost_change_start=-1)
    both matched this convention exactly — now_cost - cost_change_start gave
    the right start-of-season price for both directions. The sign is correct.

    Residual caveat: this still can't recover a price paid *before* the
    season-start reference point cost_change_start is measured against, so a
    squad picked after preseason price movement (rather than at the very
    first bootstrap-static snapshot) could have a bought_price a few tenths
    off for players who moved before GW1. verify_squad_value no longer
    catches this — it checks squad membership and live pricing, not
    bought-price reconstruction (see its docstring) — so this is an accepted,
    small, not-independently-checked source of imprecision in selling_price,
    not a correctness bug to chase further right now.
    """
    basis = {}
    for eid in current_squad:
        el = elements.get(eid, {})
        now_cost = el.get("now_cost", 0)
        cost_change_start = el.get("cost_change_start") or 0
        basis[eid] = now_cost - cost_change_start
    for t in sorted(transfer_rows, key=lambda r: r.get("time", "")):
        if t.get("element_in") in current_squad:
            basis[t["element_in"]] = t["element_in_cost"]
    return basis


def _build_candidate_pool(
    data: dict,
    fixtures: list[dict],
    start_gw: int,
    horizon: int,
    current_squad: set[int],
    force_in: set[int] = frozenset(),
) -> tuple[list[Candidate], dict[int, dict[int, float]], dict[str, dict[int, float]]]:
    """Candidate pool for the optimiser, the raw (undiscounted) per-GW xp per
    candidate that planning uses, and each model's start_gw predictions by
    version — what gets logged to xp_predictions (a discounted planning value
    isn't a 'prediction' for a specific GW).

    Planning uses the v1 scoring-rule model (services/fpl_xp_v1.py) wherever
    FPL's per-90 stats are present, v0 otherwise; both are logged so their
    accuracy can be compared once the gameweek is played (model_accuracy).

    Candidacy (Oct 2026): an available player qualifies on season minutes OR
    on 2+ starts — the minutes floor alone excluded new signings and players
    back from injury who are starting again."""
    candidates: list[Candidate] = []
    raw_predictions: dict[int, dict[int, float]] = {}
    by_version: dict[str, dict[int, float]] = {fpl_xp.MODEL_VERSION: {}, fpl_xp_v1.MODEL_VERSION: {}}
    min_minutes = _candidacy_minutes_floor(start_gw)
    scoring = fpl_xp_v1.scoring_from_bootstrap(data)
    gws_played = sum(1 for e in data.get("events", []) if e.get("finished"))

    for el in data["elements"]:
        eid = el["id"]
        minutes = el.get("minutes") or 0
        avail = fpl_xp.availability(el["status"], el.get("chance_of_playing_next_round"))
        established = minutes >= min_minutes or (el.get("starts") or 0) >= 2
        keep = eid in current_squad or eid in force_in or (avail > 0.74 and established)
        if not keep:
            continue

        ppg = float(el.get("points_per_game") or 0.0)
        v0_by_gw = fpl_xp.horizon_xp(
            points_per_game=ppg, minutes=minutes, status=el["status"],
            chance_of_playing_next_round=el.get("chance_of_playing_next_round"),
            team_id=el["team"], fixtures=fixtures, start_gw=start_gw, horizon=horizon,
            discount=1.0,
        )
        by_version[fpl_xp.MODEL_VERSION][eid] = v0_by_gw.get(start_gw, 0.0)
        raw_by_gw = v0_by_gw
        if fpl_xp_v1.has_v1_inputs(el):
            raw_by_gw = fpl_xp_v1.horizon_xp(
                el, _POSITION_NAMES[el["element_type"]], fixtures, start_gw, horizon, scoring, gws_played,
            )
            by_version[fpl_xp_v1.MODEL_VERSION][eid] = raw_by_gw.get(start_gw, 0.0)
        discounted = sum(v * (fpl_xp.HORIZON_DISCOUNT**i) for i, v in enumerate(raw_by_gw.values()))

        raw_predictions[eid] = raw_by_gw
        candidates.append(Candidate(
            element_id=eid, team_id=el["team"], position=_OPT_POS[el["element_type"]],
            now_cost=el["now_cost"], horizon_xp=discounted,
        ))

    return candidates, raw_predictions, {v: preds for v, preds in by_version.items() if preds}


def _resolve_names(names: list[str], elements: dict[int, dict]) -> tuple[set[int], list[str]]:
    """Match by web_name, case-insensitive. Ambiguous or missing names are reported
    as warnings rather than guessed — guessing here is exactly how an agent ends up
    recommending the wrong player (mirrors fpl_squad_v0.py's `match()`)."""
    ids: set[int] = set()
    problems: list[str] = []
    for name in names:
        hits = [eid for eid, el in elements.items() if el["web_name"].lower() == name.strip().lower()]
        if not hits:
            problems.append(f"couldn't find a player named '{name}' — not applied")
        elif len(hits) > 1:
            problems.append(f"'{name}' is ambiguous ({len(hits)} players share that name) — not applied")
        else:
            ids.add(hits[0])
    return ids, problems


def _fixture_display(fixtures: list[dict], team_id: int, gw: int, teams: dict[int, dict]) -> str:
    """'OPP (H)' style summary for one team's fixture(s) in one gameweek — 'no
    fixture' on a blank, joined with ' + ' for the rare double."""
    parts = []
    for f in fixtures:
        if f.get("event") != gw:
            continue
        if f["team_h"] == team_id:
            parts.append(f"{teams.get(f['team_a'], {}).get('short_name', '?')} (H)")
        elif f["team_a"] == team_id:
            parts.append(f"{teams.get(f['team_h'], {}).get('short_name', '?')} (A)")
    return " + ".join(parts) if parts else "no fixture"


def _fixture_difficulty(fixtures: list[dict], team_id: int, gw: int) -> int | None:
    fdr, _count = fpl_xp.team_fdr_for_gw(fixtures, team_id, gw)
    return round(fdr) if fdr is not None else None


def _fixture_date_key(fixtures: list[dict], team_id: int, gw: int) -> str | None:
    """UK-local calendar date of a team's (first) fixture in a gameweek, for
    same-day/different-day comparisons (captain vs vice cover). None on a
    blank or when the fixture has no kickoff_time yet."""
    for f in fixtures:
        if f.get("event") != gw or team_id not in (f.get("team_h"), f.get("team_a")):
            continue
        kickoff = f.get("kickoff_time")
        if not kickoff:
            continue
        return fpl_client.parse_utc(kickoff).astimezone(_TZ).date().isoformat()
    return None


def _lineup_row(eid: int, elements: dict[int, dict], teams: dict[int, dict], fixtures: list[dict], gw: int) -> dict:
    el = elements[eid]
    return {
        "element": eid,
        "name": el["web_name"],
        "pos": _OPT_POS[el["element_type"]],
        "fixture": _fixture_display(fixtures, el["team"], gw, teams),
        "difficulty": _fixture_difficulty(fixtures, el["team"], gw),
    }


def _lineup_changes(
    current_starting: set[int], recommended_xi: set[int], elements: dict[int, dict],
    candidate_by_id: dict[int, Candidate], fixtures: list[dict], teams: dict[int, dict], gw: int,
) -> list[dict]:
    """Only the swaps Ollie actually needs to click — dropped-from-XI players
    paired against promoted-to-XI players, position-matched where possible.
    Distinct from `transfers`: this fires even with zero transfers, whenever
    the solver's own start variables disagree with what his app currently
    shows as starting — PHASE3-BRIEF.md Step 1's whole point (22 points left
    on the bench across GW1-2 came from exactly this gap going unreported)."""
    dropped = current_starting - recommended_xi
    promoted = recommended_xi - current_starting
    if not dropped and not promoted:
        return []

    def _pos(eid: int) -> str | None:
        return _OPT_POS.get(elements[eid]["element_type"]) if eid in elements else None

    def _xp(eid: int) -> float:
        return candidate_by_id[eid].horizon_xp if eid in candidate_by_id else 0.0

    remaining_out = list(dropped)
    remaining_in = list(promoted)
    pairs: list[tuple[int, int]] = []
    for pos in ("GK", "DEF", "MID", "FWD"):
        outs = sorted((e for e in remaining_out if _pos(e) == pos), key=_xp)
        ins = sorted((e for e in remaining_in if _pos(e) == pos), key=lambda e: -_xp(e))
        for o, i in zip(outs, ins):
            pairs.append((o, i))
            remaining_out.remove(o)
            remaining_in.remove(i)
    # Formation shape changed (e.g. 3-5-2 -> 4-4-2) — pair what's left regardless of position.
    for o, i in zip(sorted(remaining_out, key=_xp), sorted(remaining_in, key=lambda e: -_xp(e))):
        pairs.append((o, i))

    changes = []
    for out_id, in_id in pairs:
        out_el, in_el = elements.get(out_id), elements.get(in_id)
        out_name = out_el["web_name"] if out_el else str(out_id)
        in_name = in_el["web_name"] if in_el else str(in_id)
        out_fix = _fixture_display(fixtures, out_el["team"], gw, teams) if out_el else "?"
        out_diff = _fixture_difficulty(fixtures, out_el["team"], gw) if out_el else None
        in_fix = _fixture_display(fixtures, in_el["team"], gw, teams) if in_el else "?"
        reason = (
            f"{in_name} projects {_xp(in_id):.1f} xP ({in_fix}) vs "
            f"{out_name}'s {_xp(out_id):.1f} xP "
            f"({out_fix}{f', difficulty {out_diff}' if out_diff is not None else ''})"
        )
        changes.append({"in": in_id, "in_name": in_name, "out": out_id, "out_name": out_name, "reason": reason})
    return changes


def _lineup_section(
    result: SolveResult, current_starting: set[int], elements: dict[int, dict],
    teams: dict[int, dict], fixtures: list[dict], gw: int, candidate_by_id: dict[int, Candidate],
) -> dict:
    """§ output contract addition, PHASE3-BRIEF.md Step 1: the MILP already
    solves for the starting XI and captain — this just returns what it found
    instead of discarding it, plus changes_from_current so Ollie doesn't have
    to diff two 15-man lists himself."""
    pos_order = {"GK": 0, "DEF": 1, "MID": 2, "FWD": 3}
    xi_rows = sorted(
        (_lineup_row(eid, elements, teams, fixtures, gw) for eid in result.xi),
        key=lambda r: (pos_order[r["pos"]], -candidate_by_id[r["element"]].horizon_xp),
    )

    bench_ids = result.squad - result.xi
    bench_outfield = sorted(
        (eid for eid in bench_ids if elements[eid]["element_type"] != 1),
        key=lambda eid: -candidate_by_id[eid].horizon_xp,
    )
    bench_gk = [eid for eid in bench_ids if elements[eid]["element_type"] == 1]
    bench_rows = [
        {**_lineup_row(eid, elements, teams, fixtures, gw), "order": i + 1}
        for i, eid in enumerate(bench_outfield + bench_gk)
    ]

    return {
        "xi": xi_rows,
        "bench": bench_rows,
        "changes_from_current": _lineup_changes(
            current_starting, result.xi, elements, candidate_by_id, fixtures, teams, gw,
        ),
        "formation": "-".join(
            str(sum(1 for r in xi_rows if r["pos"] == pos)) for pos in ("DEF", "MID", "FWD")
        ),
    }


def _captain_section(
    result: SolveResult, candidate_by_id: dict[int, Candidate], elements: dict[int, dict],
    teams: dict[int, dict], fixtures: list[dict], gw: int,
    eo_by_element: dict[int, float] | None = None, mode: str | None = None,
    gw_xp: dict[int, float] | None = None,
    elite_captaincy: dict[int, float] | None = None,
    force_captain: int | None = None,
) -> dict:
    """§ output contract upgrade, PHASE3-BRIEF.md Step 2: captaincy cost 20
    points in GW2 alone (owned both Fernandes and Haaland, captained the
    wrong one) — make the margin and the runner-up visible instead of a
    single unexplained name, and choose vice independently rather than as
    the second-best captain.

    Step 4 / FPL-CONTEXT.md §2.3: when the raw-xP gap isn't clear, league EO
    becomes the tiebreaker instead of the solver's marginal xP edge — pass
    `eo_by_element` (from services.fpl_league.league_eo, computed from live
    rival picks) and `mode` (from services.fpl_league.eo_mode) to enable it.
    Direction depends on mode: neutral/protect match the field (prefer the
    higher-EO option — FPL-CONTEXT.md §2.2's asymmetric-risk argument for
    owning what the field owns at the top of the squad); chase differentiates
    (prefer the lower-EO option). Without both arguments this falls back to
    the solver's own top-xP pick, unchanged.

    gw_xp is each player's xP for *this* gameweek (undiscounted). Captaincy
    only pays out this week, so the pick, the runner-up, the shown xP and
    the clear/close/coin-flip margins (per-GW thresholds) all use it, not the
    5-GW discounted horizon the solver plans transfers on — that showed
    Haaland at "22.2 xP" and could captain a player for fixtures weeks away
    (audit, Oct 2026). Without gw_xp it falls back to horizon_xp.
    """
    def _xp(eid: int) -> float:
        return gw_xp.get(eid, 0.0) if gw_xp is not None else candidate_by_id[eid].horizon_xp

    top_id = max(result.xi, key=lambda eid: (_xp(eid), eid == result.captain))
    starters_by_xp = sorted((eid for eid in result.xi if eid != top_id), key=lambda eid: -_xp(eid))

    def _candidate_row(eid: int) -> dict:
        el = elements[eid]
        return {
            "element": eid,
            "name": el["web_name"],
            "xp": round(_xp(eid), 1),
            "fixture": _fixture_display(fixtures, el["team"], gw, teams),
            "difficulty": _fixture_difficulty(fixtures, el["team"], gw),
        }

    top_xp = _xp(top_id)
    runner_up_id = starters_by_xp[0] if starters_by_xp else None
    runner_up_xp = _xp(runner_up_id) if runner_up_id is not None else top_xp
    gap = top_xp - runner_up_xp
    margin = "clear" if gap >= 2.0 else ("coin-flip" if gap < 0.5 else "close")

    captain_id = top_id
    tiebreak_note = ""
    if margin != "clear" and eo_by_element and mode and runner_up_id is not None:
        prefer_higher = mode != "chase"
        pick_eo = eo_by_element.get(captain_id, 0.0)
        runner_eo = eo_by_element.get(runner_up_id, 0.0)
        should_swap = (runner_eo > pick_eo) if prefer_higher else (runner_eo < pick_eo)
        if should_swap:
            direction = "higher" if prefer_higher else "lower"
            tiebreak_note = (
                f" League EO tiebreak ({mode}): {elements[runner_up_id]['web_name']} preferred over "
                f"{elements[captain_id]['web_name']} — {direction} league effective ownership "
                f"({runner_eo:.0f}% vs {pick_eo:.0f}%)."
            )
            captain_id, runner_up_id = runner_up_id, captain_id

    # Dec 2026: with no league-EO call, a close race goes to whoever the elite
    # captained clearly more last week. The GW2-6 replay captained De Cuyper,
    # Calafiori, Bogle and Saka on noisy early xP; top managers didn't.
    if margin != "clear" and not tiebreak_note and elite_captaincy and runner_up_id is not None:
        pick_share = elite_captaincy.get(captain_id, 0.0)
        runner_share = elite_captaincy.get(runner_up_id, 0.0)
        if runner_share - pick_share >= _ELITE_CAPTAIN_MARGIN:
            tiebreak_note = (
                f" Elite tiebreak: {elements[runner_up_id]['web_name']} preferred over "
                f"{elements[captain_id]['web_name']} — captained by {runner_share:.0%} of top managers "
                f"last week vs {pick_share:.0%}."
            )
            captain_id, runner_up_id = runner_up_id, captain_id

    # Triple Captain week: the armband goes on the player the chip was planned for.
    if force_captain is not None and force_captain in result.xi and force_captain != captain_id:
        tiebreak_note = (
            f" Triple Captain week: armband on {elements[force_captain]['web_name']}, "
            "the player the chip was planned around."
        )
        if runner_up_id == force_captain:
            runner_up_id = captain_id
        captain_id = force_captain

    pick_xp = _xp(captain_id)
    alternatives = [_candidate_row(eid) for eid in ([runner_up_id] if runner_up_id is not None else []) + starters_by_xp[1:2]]

    # Vice is chosen independently of the captain runner-up: prefer the best
    # remaining starter whose fixture falls on a different day, so a captain
    # benched at 14:00 Saturday is still covered by someone playing elsewhen.
    vice_pool = [eid for eid in ([top_id] + starters_by_xp) if eid != captain_id]
    vice_pool.sort(key=lambda eid: -_xp(eid))
    captain_date = _fixture_date_key(fixtures, elements[captain_id]["team"], gw)
    vice = None
    if captain_date is not None:
        vice = next(
            (eid for eid in vice_pool if _fixture_date_key(fixtures, elements[eid]["team"], gw) != captain_date),
            None,
        )
    if vice is None:
        vice = vice_pool[0] if vice_pool else captain_id

    pick_el = elements[captain_id]
    rationale = (
        f"{pick_el['web_name']} projects the highest xP among starters "
        f"{'this gameweek' if gw_xp is not None else 'over the horizon'} ({pick_xp:.1f}), "
        f"{_fixture_display(fixtures, pick_el['team'], gw, teams)} "
        f"(difficulty {_fixture_difficulty(fixtures, pick_el['team'], gw)})."
        f"{tiebreak_note}"
    )

    return {
        "pick": captain_id,
        "pick_name": pick_el["web_name"],
        "xp": round(pick_xp, 1),
        "alternatives": alternatives,
        "vice": vice,
        "vice_name": elements[vice]["web_name"],
        "rationale": rationale,
        "margin": margin,
    }


def _captain_eo_context(conn: sqlite3.Connection, gw: int, candidate_ids: set[int]) -> dict[int, float]:
    """League EO for a set of candidate elements, computed from active rivals'
    *most recently available* picks. Rivals' picks for `gw` itself aren't
    public until `gw`'s own deadline passes — same constraint as Ollie's own
    squad — so this uses gw-1 as the reference week, exactly the "what does
    the field currently look like" signal that's actually available before a
    deadline. Returns {} on GW1 or whenever no rival data has synced yet;
    callers must treat that as "no basis for a tiebreak", not an error."""
    active = get_active_rivals(conn)
    if not active or gw <= 1:
        return {}
    ref_gw = gw - 1
    picks_by_entry: dict[int, list[dict]] = {}
    for rival in active:
        rows = get_rival_picks(conn, ref_gw, rival["entry_id"])
        if rows:
            picks_by_entry[rival["entry_id"]] = [
                {"element_id": r["element_id"], "multiplier": r["multiplier"]} for r in rows
            ]
    if not picks_by_entry:
        return {}
    return {eid: fpl_league.league_eo(picks_by_entry, eid) for eid in candidate_ids}


async def _eo_mode_for_ollie(gw: int) -> str | None:
    """FPL-CONTEXT.md §2.1's mode switch, from Ollie's *current* live league
    position — None (rather than guessing) if standings aren't reachable."""
    try:
        league_data = await fpl_client.league(config.FPL_LEAGUE_ID)
    except fpl_client.FPLError:
        return None
    results = league_data.get("standings", {}).get("results", [])
    mine = next((r for r in results if r["entry"] == config.FPL_TEAM_ID), None)
    if mine is None:
        return None
    is_leading = mine["rank"] == 1
    gws_remaining = max(38 - gw, 0)
    return fpl_league.eo_mode(is_leading, gws_remaining)


def _pair_transfers(transfers_out: list[int], transfers_in: list[int], elements: dict[int, dict]) -> list[dict]:
    """Pair drops with adds by position — squad position counts are exact in the
    solver, so each position's drop/add counts always match 1:1."""
    out_by_pos: dict[str, list[int]] = collections.defaultdict(list)
    for eid in transfers_out:
        out_by_pos[_OPT_POS[elements[eid]["element_type"]]].append(eid)
    in_by_pos: dict[str, list[int]] = collections.defaultdict(list)
    for eid in transfers_in:
        in_by_pos[_OPT_POS[elements[eid]["element_type"]]].append(eid)

    pairs = []
    for pos, outs in out_by_pos.items():
        for o, i in zip(sorted(outs), sorted(in_by_pos.get(pos, []))):
            pairs.append({
                "out": o, "out_name": elements[o]["web_name"],
                "in": i, "in_name": elements[i]["web_name"],
            })
    return pairs


def _option_label(opt_id: str, pairs: list[dict], elements: dict[int, dict], hit: int) -> str:
    if opt_id == "hold" or not pairs:
        return "No transfer"
    label = ", ".join(f"{elements[p['out']]['web_name']} → {elements[p['in']]['web_name']}" for p in pairs)
    if hit:
        label += f" (-{hit})"
    return label


def _option_rationale(opt_id: str, pairs: list[dict], hit: int, xp_delta: float, free_transfers: int, elements: dict[int, dict]) -> str:
    if opt_id == "hold" or not pairs:
        if free_transfers >= 5:
            return "Free transfers are already capped at 5 — use one soon or a rolled transfer goes to waste."
        return f"Bank the transfer; {free_transfers_next_week(free_transfers, 0)} free transfer(s) available next week."

    names_in = ", ".join(elements[p["in"]]["web_name"] for p in pairs)
    line = f"{names_in} projects {xp_delta:+.1f} xP over the next {_HORIZON} gameweeks"
    if hit:
        bar = HIT_COST_PER_TRANSFER + RECOMMENDATION_BIAS_PER_HIT
        net = xp_delta - hit
        if net <= RECOMMENDATION_BIAS_PER_HIT:
            line += f", for a -{hit} hit — below the {bar:.0f}-point bar, shown for completeness, not advised."
        else:
            line += f", for a -{hit} hit — clears the bar for taking it."
    else:
        line += ", using a free transfer."
    return line


def _persist_preference(conn: sqlite3.Connection, kind: str, element_id: int) -> None:
    now = now_utc()
    expires = (now + timedelta(days=_PREFERENCE_EXPIRY_DAYS)).isoformat()
    add_preference(conn, kind, str(element_id), now.isoformat(), expires)


def _active_preference_ids(conn: sqlite3.Connection, kind: str) -> set[int]:
    prune_expired_preferences(conn, now_utc().isoformat())
    rows = get_active_preferences(conn, now_utc().isoformat())
    return {int(r["value"]) for r in rows if r["kind"] == kind}


_OPTION_IDS = {0: "hold", 1: "single", 2: "aggressive"}


def hit_pays_for_itself(points_gain: float, hit: int) -> bool:
    """A plan with a hit is only eligible if its projected POINTS gain over hold
    beats the hit plus the 2-point bias (so > 6 for a -4). Free plans always are."""
    return hit == 0 or points_gain - hit > RECOMMENDATION_BIAS_PER_HIT


def _option_id(transfer_count: int) -> str:
    return _OPTION_IDS.get(transfer_count, f"t{transfer_count}")


async def _gather_signals(conn: sqlite3.Connection, data: dict, gw: int) -> dict:
    """Elite crowd + Solio + field momentum for this recommendation. Reads the
    elite data already synced by the tick (no network here); refreshes Solio
    if stale. Every piece is optional — a missing source just contributes
    nothing, it never blocks the recommendation."""
    elite_gw = fpl_elite.latest_usable_gw(conn, gw - 1)
    own = fpl_elite.ownership(conn, elite_gw) if elite_gw else {}
    mom = fpl_elite.momentum(conn, elite_gw) if elite_gw else {}
    capt = fpl_elite.captaincy(conn, elite_gw) if elite_gw else {}
    total_players = data.get("total_players") or 0
    field = {el["id"]: fpl_elite.field_net_share(el, total_players) for el in data["elements"]}
    try:
        solio_rows = await fpl_external.refresh(conn, gw, data, now_utc())
    except Exception as exc:  # an external feed must never cost Ollie his recommendation
        logger.warning("Solio refresh failed: %s", exc)
        solio_rows = []
    return {
        "elite_gw": elite_gw,
        "elite_sample": len({p["entry_id"] for p in get_elite_picks(conn, elite_gw)}) if elite_gw else 0,
        "own": own, "momentum": mom, "captaincy": capt, "field": field,
        "solio": {r["element_id"]: r for r in solio_rows},
    }


async def _money_position(
    current_squad: set[int], elements: dict[int, dict],
) -> tuple[list[dict], int, int, dict[int, int]]:
    """(history rows, free transfers, bank, selling price per owned player) —
    the financial position every squad decision starts from."""
    history = await fpl_client.entry_history(config.FPL_TEAM_ID)
    past = normalize_history_rows(history)
    free_transfers = compute_free_transfers(past)
    last_row = past[-1] if past else None
    bank = last_row["bank"] if last_row and last_row.get("bank") is not None else 0
    transfer_rows = await fpl_client.transfers(config.FPL_TEAM_ID)
    basis = cost_basis(current_squad, transfer_rows, elements)
    selling_price = {eid: compute_selling_price(basis[eid], elements[eid]["now_cost"]) for eid in current_squad}
    return past, free_transfers, bank, selling_price


def _apply_signals(
    signals: dict, candidates: list[Candidate], raw_predictions: dict[int, dict[int, float]], gw: int,
    horizon_gws: int | None = None,
) -> tuple[list[Candidate], dict[int, float], dict[int, float], set[int]]:
    """Dec 2026 rebuild: plan on Robin's xP blended with Solio for this GW,
    plus the elite-crowd bonus (services/fpl_signals.py). Returns
    (candidates with planning horizon_xp, this-GW blended xP, Robin-only
    this-GW xP, differential ids). The lineup and captain use the this-GW
    xP — points only, no crowd bonus. horizon_gws=1 plans on this week alone
    (Free Hit)."""
    solio = signals["solio"]
    robin_gw_xp = {eid: by_gw.get(gw, 0.0) for eid, by_gw in raw_predictions.items()}
    gw_xp = {
        eid: fpl_signals.blend_gw_xp(x, solio[eid]["xp"] if eid in solio else None)
        for eid, x in robin_gw_xp.items()
    }

    def _raw(eid: int) -> dict[int, float]:
        by_gw = raw_predictions[eid]
        if horizon_gws is None:
            return by_gw
        return {g: v for g, v in by_gw.items() if g < gw + horizon_gws}

    adjusted = [
        dataclasses.replace(c, horizon_xp=fpl_signals.planning_horizon_xp(
            _raw(c.element_id), gw,
            solio[c.element_id]["xp"] if c.element_id in solio else None,
            fpl_signals.crowd_bonus(
                signals["own"].get(c.element_id, 0.0),
                signals["momentum"].get(c.element_id, 0.0),
                signals["field"].get(c.element_id, 0.0),
            ),
        ))
        for c in candidates
    ]
    differential_ids = {
        c.element_id for c in adjusted
        if signals["own"].get(c.element_id, 0.0) < fpl_signals.DIFFERENTIAL_OWNERSHIP
    } if signals["own"] else set()
    return adjusted, gw_xp, robin_gw_xp, differential_ids


def _sources_section(
    signals: dict, result: SolveResult, pairs: list[dict], elements: dict[int, dict],
    robin_gw_xp: dict[int, float], captain_id: int,
) -> dict:
    """What each input says about the recommendation — so Ollie can see when
    Robin, Solio and the elite agree, and when one of them is the odd one out."""
    own, mom, solio = signals["own"], signals["momentum"], signals["solio"]

    def _pct(x: float | None) -> int | None:
        return round(x * 100) if x is not None else None

    incoming = []
    for p in pairs:
        eid = p["in"]
        incoming.append({
            "name": elements[eid]["web_name"],
            "elite_own_pct": _pct(own.get(eid)) if own else None,
            "elite_change_pct": _pct(mom.get(eid)) if mom else None,
            "solio_xp": round(solio[eid]["xp"], 1) if eid in solio else None,
            "robin_xp": round(robin_gw_xp.get(eid, 0.0), 1),
        })

    solio_capt = [r for r in solio.values() if r.get("captain_xp") is not None]
    solio_top = max(solio_capt, key=lambda r: r["captain_xp"])["element_id"] if solio_capt else None
    capt = signals["captaincy"]
    elite_top = max(capt, key=capt.get) if capt else None
    return {
        "elite_gw": signals["elite_gw"],
        "elite_sample": signals["elite_sample"],
        "xi_elite_ownership_pct": round(sum(own.get(e, 0.0) for e in result.xi) * 100) if own else None,
        "incoming": incoming,
        "captain_check": {
            "robin": elements[captain_id]["web_name"],
            "solio": elements[solio_top]["web_name"] if solio_top in elements else None,
            "elite_last_gw": elements[elite_top]["web_name"] if elite_top in elements else None,
        },
        "solio_used": bool(solio),
        "attribution": fpl_external.ATTRIBUTION if solio else None,
    }


_ELITE_CAPTAIN_MARGIN = 0.15  # 15 points more of the elite sample captaining the runner-up
_CHIP_SQUAD_DIFFERENTIALS = 2  # a chip squad may take two calculated punts, not a squad of them


async def get_fpl_chip_squad(conn: sqlite3.Connection, chip: str) -> dict:
    """The best squad for a Wildcard or Free Hit this gameweek, from the same
    solver and signals as the weekly recommendation — so a chip squad is never
    built by hand again (GW1-14: the hand-built GW6 Wildcard cost ~68 points
    over the next six weeks; the GW12 Free Hit scored 4 fewer than the team it
    replaced).

    Wildcard plans on the 5-GW horizon (the squad is kept). Free Hit plans on
    this gameweek only (the squad reverts after it). Both use selling prices +
    bank as the budget, and at most two new differentials."""
    err = _not_configured()
    if err:
        return err
    if chip not in ("wildcard", "freehit"):
        return {"error": "chip must be 'wildcard' or 'freehit'"}
    try:
        data = await fpl_client.bootstrap()
        sync_gameweeks_from_bootstrap(conn, data)
        elements = element_index(data)
        tgw = target_gameweek(conn)
        if tgw is None:
            return {"error": "no upcoming gameweek found"}
        gw = tgw["gw"]
        _squad_gw, owned = owned_element_ids(conn)
        current_squad = set(owned)
        if not current_squad:
            return {"error": "no squad on record yet — chip squads start once your squad has synced"}

        fixtures = await fpl_client.fixtures()
        _past, _ft, bank, selling_price = await _money_position(current_squad, elements)
        candidates, raw_predictions, _ = _build_candidate_pool(data, fixtures, gw, _HORIZON, current_squad)
        signals = await _gather_signals(conn, data, gw)
        candidates, gw_xp, _robin, differential_ids = _apply_signals(
            signals, candidates, raw_predictions, gw, horizon_gws=1 if chip == "freehit" else None,
        )
        kwargs = dict(candidates=candidates, current_squad=current_squad, selling_price=selling_price, bank=bank)
        hold = _solve(**kwargs, free_transfers=1, transfer_count=0)
        try:
            result = _solve(**kwargs, free_transfers=15, differential_ids=differential_ids,
                            max_new_differentials=_CHIP_SQUAD_DIFFERENTIALS)
        except OptimiserInfeasible:
            result = _solve(**kwargs, free_transfers=15)

        positions = {c.element_id: c.position for c in candidates}
        xi, bench = pick_lineup(result.squad, positions, gw_xp)
        result = dataclasses.replace(result, xi=xi)
        captain = max(xi, key=lambda e: gw_xp.get(e, 0.0))
        own = signals["own"]

        warned = {e for e in result.squad if status_flag(elements[e])}
        outcome = validate_solve(result, elements, selling_price, bank, warned_element_ids=warned)
        if not outcome.valid:
            return {"error": "chip squad failed validation: " + "; ".join(outcome.errors)}

        def _row(eid: int) -> dict:
            el = elements[eid]
            return {
                "element": eid, "name": el["web_name"], "pos": positions[eid],
                "price": el["now_cost"] / 10, "xp_this_gw": round(gw_xp.get(eid, 0.0), 1),
                "elite_own_pct": round(own[eid] * 100) if own and eid in own else (0 if own else None),
            }

        pos_order = {"GK": 0, "DEF": 1, "MID": 2, "FWD": 3}
        return {
            "chip": chip,
            "chip_name": _CHIP_NAMES[chip],
            "gameweek": gw,
            "planned_over_gws": 1 if chip == "freehit" else _HORIZON,
            "transfers": _pair_transfers(result.transfers_out, result.transfers_in, elements),
            "xi": sorted((_row(e) for e in xi), key=lambda r: (pos_order[r["pos"]], -r["xp_this_gw"])),
            "bench": [_row(e) for e in bench],
            "captain": elements[captain]["web_name"],
            "projected_gain_vs_current": round(result.total_horizon_xp - hold.total_horizon_xp, 1),
            "xi_elite_ownership_pct": round(sum(own.get(e, 0.0) for e in xi) * 100) if own else None,
            "warnings": [f"{elements[e]['web_name']} flagged: {status_flag(elements[e])}" for e in sorted(warned)],
            "attribution": fpl_external.ATTRIBUTION if signals["solio"] else None,
        }
    except Exception as exc:
        logger.warning("get_fpl_chip_squad failed: %s", exc)
        return {"error": str(exc)}


async def get_fpl_recommendation(
    conn: sqlite3.Connection,
    force_in: list[str] | None = None,
    force_out: list[str] | None = None,
) -> dict:
    """'what should I do this week' / '/fpl' recommendation — the §4 output
    contract: hold/single/aggressive options, one chosen by the solver (not the
    LLM), captain, chip signal, warnings. force_in/force_out are player names
    from THIS turn's message; they're merged with any still-active preferences
    from earlier turns and persisted for `_PREFERENCE_EXPIRY_DAYS`.

    Returns {"error": ...} instead of a recommendation if there's no squad to
    evolve yet, or if the chosen option fails live validation — this module
    never returns a recommendation it isn't sure about (PHASE2-BRIEF.md §4).
    """
    err = _not_configured()
    if err:
        return err
    try:
        data = await fpl_client.bootstrap()
        sync_gameweeks_from_bootstrap(conn, data)
        elements = element_index(data)
        teams = team_index(data)

        tgw = target_gameweek(conn)
        if tgw is None:
            return {"error": "no upcoming gameweek found"}
        gw = tgw["gw"]

        squad_gw, owned = owned_element_ids(conn)
        current_squad = set(owned)
        if not current_squad:
            return {
                "error": "no squad on record yet — recommendations start once your "
                         "squad syncs after a deadline passes (see get_fpl_team)"
            }
        # "What he actually has" per PHASE3-BRIEF.md Step 1 — the starting XI
        # from the last synced picks, independent of anything the solver
        # recommends below. Compared against the solver's own start variables
        # to build changes_from_current.
        current_starting = {p["element_id"] for p in get_my_picks(conn, squad_gw) if p["multiplier"] > 0}

        # Only fetch fixtures/transfers once we know there's a squad to evolve —
        # cheaper, and keeps the "no squad" path down to a single bootstrap call.
        fixtures = await fpl_client.fixtures()

        past, free_transfers, bank, selling_price = await _money_position(current_squad, elements)
        last_row = past[-1] if past else None
        now_cost = {eid: el["now_cost"] for eid, el in elements.items()}

        # Before this feeds a real decision, confirm the squad Robin synced is
        # the one FPL actually holds for that gameweek — refuse if not.
        #
        # This used to compare today's market value + bank with entry_history's
        # value, but that value is recorded at the gameweek, so any price rise
        # since tripped it: on the VM it refused four times this season
        # (computed £101.2m vs £100.8m on 22 Oct) with a perfectly good squad.
        # The value gap is now only logged.
        fpl_picks = await fpl_client.picks(config.FPL_TEAM_ID, squad_gw)
        if fpl_picks is not None:
            fpl_squad = {p["element"] for p in fpl_picks.get("picks", [])}
            if fpl_squad != current_squad:
                logger.error(
                    "FPL squad check failed for GW%d: synced squad differs from FPL's by %d player(s)",
                    squad_gw, len(fpl_squad ^ current_squad) // 2,
                )
                return {"error": (
                    "squad check failed: the squad on record doesn't match FPL's for "
                    f"GW{squad_gw} — refusing to recommend until it re-syncs"
                )}
        reported_value = last_row.get("team_value") if last_row else None
        if reported_value is not None:
            ok, diff = verify_squad_value(now_cost, current_squad, bank, reported_value)
            if not ok:
                logger.info(
                    "FPL: squad value has moved %+.1fm since GW%s's recorded value (price changes)",
                    diff / 10, last_row.get("gw"),
                )

        this_turn_in, in_problems = _resolve_names(force_in or [], elements)
        this_turn_out, out_problems = _resolve_names(force_out or [], elements)
        for eid in this_turn_in:
            _persist_preference(conn, "force_in", eid)
        for eid in this_turn_out:
            _persist_preference(conn, "force_out", eid)
        force_in_ids = this_turn_in | _active_preference_ids(conn, "force_in")
        force_out_ids = this_turn_out | _active_preference_ids(conn, "force_out")
        # A player can't be forced both in and out — an explicit ask this turn wins.
        force_out_ids -= this_turn_in
        force_in_ids -= this_turn_out

        candidates, raw_predictions, predictions_by_version = _build_candidate_pool(
            data, fixtures, gw, _HORIZON, current_squad, force_in=force_in_ids,
        )
        candidate_ids = {c.element_id for c in candidates}
        missing_force_in = force_in_ids - candidate_ids
        if missing_force_in:
            in_problems.append(
                f"{', '.join(elements[e]['web_name'] for e in missing_force_in if e in elements)} "
                "not available to force in"
            )
            force_in_ids -= missing_force_in

        logged_at = now_utc().isoformat()
        for version, predictions in predictions_by_version.items():
            log_xp_predictions(conn, gw, version, logged_at, predictions)

        signals = await _gather_signals(conn, data, gw)
        candidates, gw_xp, robin_gw_xp, differential_ids = _apply_signals(
            signals, candidates, raw_predictions, gw,
        )
        # Points-only horizon (no crowd bonus) — what option gains are SHOWN
        # in. The bonus steers which option is chosen; it isn't points, so
        # quoting it as "+54 xP" (Dec 2026 smoke test) overstated every move.
        points_hx = {
            c.element_id: fpl_signals.planning_horizon_xp(
                raw_predictions[c.element_id], gw,
                signals["solio"][c.element_id]["xp"] if c.element_id in signals["solio"] else None, 0.0,
            )
            for c in candidates
        }

        # League-aware planning (W5): only in protect/chase — neutral, the
        # mode for most of the season, leaves every player's xP untouched.
        league_mode = await _eo_mode_for_ollie(gw)
        if league_mode in ("protect", "chase"):
            league_eo_by_id = _captain_eo_context(conn, gw, {c.element_id for c in candidates})
            if league_eo_by_id:
                candidates = [
                    dataclasses.replace(c, horizon_xp=fpl_league.league_tilt(
                        c.horizon_xp, league_eo_by_id.get(c.element_id, 0.0), league_mode))
                    for c in candidates
                ]

        chips_status = await get_fpl_chips(conn)
        chip_info = chips_status.get("signal", {"play": None, "plan": ""}) if "error" not in chips_status else {"play": None, "plan": ""}
        chip_info = dict(chip_info)
        # Bench Boost still to play inside the horizon: value the bench more,
        # so free transfers start building a bench worth boosting.
        set_last_gw = _SET1_LAST_GW if active_chip_set(gw) == 1 else 38
        bb_pending = (
            "error" not in chips_status
            and "bboost" in chips_status.get("remaining_current_set", [])
            and set_last_gw - gw < _HORIZON
        )
        base_kwargs = dict(
            candidates=candidates, current_squad=current_squad, selling_price=selling_price,
            bank=bank, free_transfers=free_transfers,
            bench_weight=fpl_chips.pending_bench_weight(_HORIZON) if bb_pending else BENCH_WEIGHT,
        )

        def solve(**kwargs) -> SolveResult:
            # The differential cap is a preference, not a rule of the game: if
            # too few well-owned players fit (thin elite data, a forced
            # preference), solve that option without it rather than fail the
            # whole recommendation.
            try:
                return _solve(**kwargs, differential_ids=differential_ids,
                              max_new_differentials=fpl_signals.MAX_NEW_DIFFERENTIALS)
            except OptimiserInfeasible:
                if not differential_ids:
                    raise
                return _solve(**kwargs)

        solve_kwargs = base_kwargs
        # Options run from hold up to every banked transfer (min 2, so one hit
        # option is always shown) — Robin used to stop at 2, so 4-5 banked
        # transfers could never be planned as a batch.
        max_transfers = max(2, min(free_transfers, MAX_FREE_TRANSFERS))
        results_by_id: dict[str, SolveResult] = {}
        try:
            # Forced preferences don't apply to hold — "do nothing" can't include a
            # not-yet-owned player by definition, and forcing a currently-owned
            # player out would make transfer_count=0 infeasible for the same
            # reason. That contradiction is exactly what the cost-of-preference
            # comparison below measures — hold isn't broken by it, it's just exempt.
            results_by_id["hold"] = solve(**solve_kwargs, transfer_count=0)
            for n in range(1, max_transfers + 1):
                try:
                    results_by_id[_option_id(n)] = solve(
                        **solve_kwargs, transfer_count=n, force_in=force_in_ids, force_out=force_out_ids,
                    )
                except OptimiserInfeasible:
                    if n <= 2:
                        raise
                    break  # a bigger batch has no legal squad; smaller ones still stand
        except OptimiserInfeasible as exc:
            logger.error("get_fpl_recommendation: solver infeasible: %s", exc)
            return {"error": f"no legal squad found ({exc}) — check forced preferences aren't contradictory"}

        def _points(r: SolveResult) -> float:
            bw = base_kwargs["bench_weight"]
            return (sum(points_hx.get(e, 0.0) * (2 if e == r.captain else 1) for e in r.xi)
                    + bw * sum(points_hx.get(e, 0.0) for e in r.squad - r.xi))

        hold_xp = results_by_id["hold"].total_horizon_xp
        hold_points = _points(results_by_id["hold"])
        # A hit has to pay for itself in projected POINTS (> 4 + the 2-point
        # bias). The crowd bonus may choose between free options but can't buy
        # a -4: the season replay took 28 points of hits with it, 16 without,
        # and finished 20 points better without.
        eligible = {
            k: r for k, r in results_by_id.items() if hit_pays_for_itself(_points(r) - hold_points, r.hit)
        }
        recommended_id = max(
            eligible, key=lambda k: plan_value(eligible[k], hold_xp, free_transfers),
        )
        warnings = list(in_problems) + list(out_problems)
        options = []
        warned_incoming: set[int] = set()
        for opt_id, result in results_by_id.items():
            pairs = _pair_transfers(result.transfers_out, result.transfers_in, elements)
            xp_delta = _points(result) - hold_points
            for p in pairs:
                flag = status_flag(elements[p["in"]])
                if flag:
                    warned_incoming.add(p["in"])
            options.append({
                "id": opt_id,
                "label": _option_label(opt_id, pairs, elements, result.hit),
                "transfers": pairs,
                "xp_delta": round(xp_delta, 1),
                "hit": result.hit,
                "rationale": _option_rationale(opt_id, pairs, result.hit, xp_delta, free_transfers, elements),
            })
        for eid in warned_incoming:
            warnings.append(f"{elements[eid]['web_name']} flagged: {status_flag(elements[eid])}")

        if force_in_ids:
            try:
                baseline_best = max(
                    (solve(**solve_kwargs, transfer_count=n) for n in range(0, max_transfers + 1)),
                    key=lambda r: plan_value(r, hold_xp, free_transfers),
                )
                forced_best = max(eligible.values(), key=lambda r: plan_value(r, hold_xp, free_transfers))
                cost = max(_points(baseline_best) - _points(forced_best), 0.0)
                if cost > 0.05:
                    names = ", ".join(elements[e]["web_name"] for e in force_in_ids if e in elements)
                    warnings.append(f"Forcing {names} in costs {cost:.1f} xP over the horizon vs the unconstrained best.")
            except OptimiserInfeasible:
                pass  # cost-of-preference is informational only; don't fail the whole recommendation over it

        recommended_result = results_by_id[recommended_id]
        candidate_by_id = {c.element_id: c for c in candidates}
        # Second stage: the solve picked the squad on 5-GW value; the XI and
        # bench are re-picked on THIS gameweek's points (audit finding: a
        # player blanking this week could start on the strength of later fixtures).
        positions = {c.element_id: c.position for c in candidates}
        lineup_xi, _bench = pick_lineup(recommended_result.squad, positions, gw_xp)
        recommended_result = dataclasses.replace(recommended_result, xi=lineup_xi)
        gw_candidate_by_id = {
            eid: dataclasses.replace(c, horizon_xp=gw_xp.get(eid, 0.0)) for eid, c in candidate_by_id.items()
        }
        starters_by_xp = sorted(recommended_result.xi, key=lambda e: -gw_xp.get(e, 0.0))
        captain_candidate_ids = set(starters_by_xp[:3])
        eo_by_element = _captain_eo_context(conn, gw, captain_candidate_ids)
        mode = await _eo_mode_for_ollie(gw) if eo_by_element else None
        # Triple Captain: play it in the planned week, on the planned player —
        # only if he's actually starting this week.
        tc_target = (chips_status.get("targets") or {}).get("3xc") if "error" not in chips_status else None
        force_captain = None
        if (tc_target and tc_target.get("gw") == gw and tc_target.get("element") in recommended_result.xi
                and not chip_info.get("play")):
            chip_info["play"] = "3xc"
            force_captain = tc_target["element"]
        captain_section = _captain_section(
            recommended_result, candidate_by_id, elements, teams, fixtures, gw,
            eo_by_element=eo_by_element, mode=mode, gw_xp=gw_xp,
            elite_captaincy=signals["captaincy"], force_captain=force_captain,
        )
        lineup_section = _lineup_section(
            recommended_result, current_starting, elements, teams, fixtures, gw, gw_candidate_by_id,
        )

        if bb_pending:
            gws = [g for g in range(gw, gw + _HORIZON) if g <= set_last_gw]
            xp_by_gw = {
                eid: {**raw_predictions.get(eid, {}), gw: gw_xp.get(eid, 0.0)} for eid in recommended_result.squad
            }
            bb_plan = fpl_chips.bench_boost_plan(recommended_result.squad, positions, xp_by_gw, gws)
            if bb_plan:
                bb_plan["last_gw"] = set_last_gw
                for row in bb_plan["per_gw"]:
                    row["weak_bench_names"] = [elements[e]["web_name"] for e in row["weak_bench"]]
                chip_info["bench_boost"] = bb_plan
                # Play it when this week is the best left in the window — which
                # is guaranteed by the last gameweek, so it can't expire unused.
                if bb_plan["best_gw"] == gw and not chip_info.get("play"):
                    chip_info["play"] = "bboost"

        # A doubtful player Ollie already owns used to fail validation and kill
        # the whole recommendation (Robin went silent instead). Now he's a
        # warning — the lineup stage already benches him if his xP is low.
        for eid in sorted(recommended_result.xi):
            flag = status_flag(elements[eid])
            if flag and eid not in warned_incoming:
                warned_incoming.add(eid)
                warnings.append(f"{elements[eid]['web_name']} ({flag}) is in the XI — check team news before the deadline.")

        expected_prices = {c.element_id: c.now_cost for c in candidates}
        outcome = validate_solve(
            recommended_result, elements, selling_price, bank,
            warned_element_ids=warned_incoming, expected_prices=expected_prices,
        )
        if not outcome.valid:
            logger.error("FPL recommendation failed validation, not returning it: %s", outcome.errors)
            return {"error": "recommendation failed validation, not sending: " + "; ".join(outcome.errors)}

        chosen_pairs = next(o["transfers"] for o in options if o["id"] == recommended_id)
        sources = _sources_section(
            signals, recommended_result, chosen_pairs, elements, robin_gw_xp, captain_section["pick"],
        )
        if chip_info.get("bench_boost"):
            sources["bench_boost"] = chip_info["bench_boost"]
        log_recommendation(conn, {
            "gw": gw,
            "created_at": now_utc().isoformat(),
            "recommended_id": recommended_id,
            "transfers_json": json.dumps([{"out": p["out"], "in": p["in"]} for p in chosen_pairs]),
            "xi_json": json.dumps(sorted(recommended_result.xi)),
            "bench_json": json.dumps([r["element"] for r in lineup_section["bench"]]),
            "captain": captain_section["pick"],
            "vice": captain_section["vice"],
            "xp_delta": next(o["xp_delta"] for o in options if o["id"] == recommended_id),
            "sources_json": json.dumps(sources),
        })

        return {
            "gameweek": gw,
            "deadline_local": format_deadline_london(tgw["deadline_utc"]),
            "recommended": recommended_id,
            "free_transfers": free_transfers,
            "options": options,
            "lineup": lineup_section,
            "captain": captain_section,
            "chip": chip_info,
            "sources": sources,
            "warnings": warnings,
        }
    except Exception as exc:
        logger.warning("get_fpl_recommendation failed: %s", exc)
        return {"error": str(exc)}


# ── Tool schemas (OpenAI function-calling format) ───────────────────────────

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_fpl_squad",
            "description": (
                "Get Ollie's Fantasy Premier League overview: his squad with prices and "
                "injury/availability flags, points from the last completed gameweek, overall "
                "rank, mini-league position, free transfers available, bank, and the next "
                "deadline with a countdown. Use this for '/fpl' or general FPL status questions."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_team",
            "description": (
                "Get just Ollie's FPL squad, grouped by position (GKP/DEF/MID/FWD), with "
                "captain and vice-captain marked. Use for '/fpl team' or 'what's my FPL squad'."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_league",
            "description": (
                "Get the FPL mini-league table with each manager's rank movement since last "
                "gameweek, plus (once rival data has synced — omitted otherwise, don't treat "
                "that as an error) `my_differentials` (players Ollie owns that no active rival "
                "does), `template_holes` (players 4+ rivals own that Ollie doesn't — real risk "
                "invisible to global ownership figures), `captains_above` (who each manager "
                "currently ranked above Ollie captained last gameweek), and "
                "`chips_used_by_rivals`. Use for '/fpl league', 'how's the mini-league looking', "
                "'what does everyone else own', or 'has anyone used a chip'."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_gw_review",
            "description": (
                "Get the post-gameweek differential report against the mini-league leader: the "
                "points gap decomposed into captain/bench/squad causes (with the solver's own "
                "'detail' text, never rewrite the numbers), plus what each active rival bought "
                "and sold that gameweek and which players 3+ rivals bought at once. Only "
                "available once that gameweek's points and rival picks have synced (post "
                "lockdown) — returns an error before then, relay it plainly. Use for 'why did I "
                "lose to X this week', 'what happened in the league', or 'what did people buy'. "
                "gw must be a FINISHED gameweek — for general 'last week' / 'why did I lose "
                "ground' questions prefer get_fpl_league_analysis with no gw. If this returns "
                "latest_final_gw, retry with that gameweek."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "gw": {"type": "integer", "description": "The gameweek to review, e.g. 2."},
                },
                "required": ["gw"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_league_analysis",
            "description": (
                "Get the league check Robin sends before each deadline: Ollie's last final "
                "gameweek vs his mini-league — points vs the league average, rank movement, the "
                "gap to the leader and to the place above decomposed into captain/bench/squad "
                "causes, his captain and bench, his transfers' net points, players most of the "
                "league owns that he doesn't, and flagged players. Use for 'why did I gain/lose "
                "ground', 'how did I do vs the league', 'what should I change'. Only numbers in "
                "this result may be quoted — paraphrase each cause's `detail`, never recompute. "
                "Returns an error until a gameweek's points are final; relay it plainly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "gw": {
                        "type": ["integer", "null"],
                        "description": "Gameweek to analyse. Omit for the latest final one.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_model_accuracy",
            "description": (
                "How accurate Robin's expected-points models were for a finished gameweek: each "
                "model's (v0 = old points-per-game heuristic, v1 = scoring-rule model used for "
                "recommendations) mean absolute error and bias vs the points players actually "
                "scored. Use for 'how good are your predictions', 'is the new model better'. "
                "Lower error is better; bias > 0 means over-predicting. Errors until a gameweek "
                "with logged predictions has finished — relay that plainly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "gw": {"type": ["integer", "null"], "description": "Finished gameweek. Omit for the latest."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_chips",
            "description": (
                "Get FPL chip status: which of Wildcard/Free Hit/Triple Captain/Bench Boost "
                "have been used in the current chip set, which remain, days left before the "
                "first set expires (GW19 deadline, Fri 1 Jan 2027 18:30), and a 'signal' block with a "
                "rule-based play-this-week flag plus the doctrine plan for remaining chips. "
                "Use for '/fpl chips', 'what chips do I have left', or 'when should I use my "
                "chips' — this already covers that question, no need to also call "
                "get_fpl_calendar for it."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_calendar",
            "description": (
                "Get upcoming blank/double gameweeks — teams with zero or 2+ fixtures in a "
                "gameweek, detected live from the fixture list (never hardcoded), plus which "
                "gameweeks changed shape since the last check (an early reschedule warning). "
                "Use for 'any blanks coming up', 'when's the next double gameweek', or similar."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "horizon": {
                        "type": "integer",
                        "description": "How many gameweeks ahead to check, starting from the next deadline. Defaults to 8.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_chip_squad",
            "description": (
                "Build the best Wildcard or Free Hit squad for the coming gameweek with the "
                "same solver as the weekly recommendation (Robin's xP, Solio projections, the "
                "elite crowd). Use for 'build me a wildcard team', 'what free hit team should "
                "I play', or before any chip squad decision — never build a chip squad from "
                "your own football knowledge. Relay `transfers`, `xi`, `bench`, `captain` and "
                "`projected_gain_vs_current` exactly as returned; never add players."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "chip": {"type": "string", "enum": ["wildcard", "freehit"]},
                },
                "required": ["chip"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_fpl_recommendation",
            "description": (
                "Get this week's FPL transfer recommendation: three options (hold/single/"
                "aggressive) with one chosen by the solver, the recommended starting XI/bench "
                "with the specific lineup swaps to make (`lineup`), captain pick with margin "
                "and an independently-chosen vice, chip signal, and warnings. THE SOLVER PICKS "
                "'recommended' AND WRITES EVERY "
                "RATIONALE — never state a player, price, or xP figure that isn't in this "
                "tool's result, never change which option is recommended, never invent your "
                "own reasoning beyond paraphrasing what's returned. Use for 'what should I do "
                "this week', 'should I captain X' (see the captain section), or any transfer "
                "question. To force a specific player in or out (e.g. 'get me Palmer in'), "
                "pass their name in force_in/force_out — the result's warnings will quote the "
                "xP cost of that preference if there is one. Preferences persist for future "
                "weeks automatically; no need to repeat them."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "force_in": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Player web_names Ollie wants forced into the squad, e.g. ['Palmer'].",
                    },
                    "force_out": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Player web_names Ollie wants forced out of the squad.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fpl_acknowledge",
            "description": (
                "Mark that Ollie has sorted his FPL team for the upcoming deadline — stops the "
                "T-45min/T-15min deadline nudges for that gameweek. Call this for '/fpl done' "
                "or when Ollie confirms he's made his transfers/checked his team."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]
