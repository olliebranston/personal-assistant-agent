"""The elite-crowd signal — what high-ranked FPL managers own, buy and captain.

Why this exists (GW1-14 post-mortem, Dec 2026): Ollie's transfers that moved
WITH an 80-manager elite sample averaged +8.1 points over the next 5 GWs;
moves AGAINST it averaged -14.0. Players the elite bought outscored players
they sold in 8 of 9 weeks — and still by +3.8 pts/player over 3 GWs when
copied a full week late, which is the best this signal can ever be (picks
only become public after each deadline). It's the strongest free signal
found, and Robin's homegrown xP never used it.

The sample is fixed once (elite_entries) and reused, so a week-on-week
ownership change is real buying/selling, not a change in who's sampled.
Everything here reads from SQLite except the two sync functions.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3

from services import fpl_client
from storage.models import (
    add_elite_entries,
    elite_entries_synced,
    get_elite_entries,
    get_elite_picks,
    replace_elite_picks,
)

logger = logging.getLogger(__name__)

OVERALL_LEAGUE_ID = 314
# Page 1 = the top 50 overall; page 200 = around rank 10,000. Both tiers
# showed the same chip/ownership behaviour in the post-mortem sample, and two
# tiers stop the signal being one cluster of 50 near-identical teams.
SAMPLE_PAGES = (1, 200)
# Picks calls per 5-minute tick — ~100 calls per gameweek, spread over a few
# ticks rather than hammering an unofficial API (FPL-CONTEXT.md §3.1).
MAX_CALLS_PER_TICK = 35
_CALL_SPACING_SEC = 0.3
# A gameweek counts as usable once this share of the sample has synced.
_MIN_COVERAGE = 0.8

# Leading-indicator scale: field net transfers this GW as a share of all
# managers. 500k net buys of 11m managers = 0.045. Clamped so one viral week
# can't dominate.
_FIELD_SHARE_CLAMP = 0.06


async def ensure_sample(conn: sqlite3.Connection, now_iso: str) -> int:
    """Draw the elite sample if there isn't one yet. Returns the sample size."""
    existing = get_elite_entries(conn)
    if existing:
        return len(existing)
    rows = []
    for page in SAMPLE_PAGES:
        try:
            data = await fpl_client.league_page(OVERALL_LEAGUE_ID, page)
        except fpl_client.FPLError as exc:
            logger.warning("FPL elite: standings page %d unavailable: %s", page, exc)
            continue
        for r in data.get("standings", {}).get("results", []):
            rows.append({"entry_id": r["entry"], "source_page": page, "sampled_at": now_iso})
    if rows:
        add_elite_entries(conn, rows)
        logger.info("FPL elite: sampled %d managers from pages %s", len(rows), SAMPLE_PAGES)
    return len(rows)


async def sync_gw(conn: sqlite3.Connection, gw: int, max_calls: int = MAX_CALLS_PER_TICK) -> int:
    """Fetch picks for sample members not yet synced for `gw`, up to `max_calls`.
    Returns the number of calls attempted (so callers can budget API calls per
    tick) — 0 once the gameweek is complete. A missing (404) or failing entry
    is skipped and retried on a later tick."""
    entries = get_elite_entries(conn)
    done = elite_entries_synced(conn, gw)
    todo = [e for e in entries if e not in done][:max_calls]
    fetched = 0
    for entry_id in todo:
        try:
            data = await fpl_client.picks(entry_id, gw)
        except fpl_client.FPLError as exc:
            logger.warning("FPL elite: GW%d picks failed for %d: %s", gw, entry_id, exc)
            continue
        if data is None:
            continue
        rows = [
            {"element_id": p["element"], "multiplier": p["multiplier"], "is_captain": int(bool(p["is_captain"]))}
            for p in data.get("picks", [])
        ]
        if rows:
            replace_elite_picks(conn, gw, entry_id, rows)
            fetched += 1
        await asyncio.sleep(_CALL_SPACING_SEC)
    if fetched:
        logger.info("FPL elite: synced %d more managers for GW%d", fetched, gw)
    return len(todo)


def coverage(conn: sqlite3.Connection, gw: int) -> float:
    sample = len(get_elite_entries(conn))
    if not sample:
        return 0.0
    return len(elite_entries_synced(conn, gw)) / sample


def latest_usable_gw(conn: sqlite3.Connection, up_to_gw: int) -> int | None:
    """The newest gameweek <= up_to_gw with enough of the sample synced."""
    for gw in range(up_to_gw, 0, -1):
        if coverage(conn, gw) >= _MIN_COVERAGE:
            return gw
    return None


def ownership(conn: sqlite3.Connection, gw: int) -> dict[int, float]:
    """element_id -> share of synced elite squads (0-1) owning him in `gw`."""
    picks = get_elite_picks(conn, gw)
    managers = {p["entry_id"] for p in picks}
    if not managers:
        return {}
    counts: dict[int, int] = {}
    for p in picks:
        counts[p["element_id"]] = counts.get(p["element_id"], 0) + 1
    return {eid: n / len(managers) for eid, n in counts.items()}


def captaincy(conn: sqlite3.Connection, gw: int) -> dict[int, float]:
    """element_id -> share of synced elite managers who captained him in `gw`."""
    picks = get_elite_picks(conn, gw)
    managers = {p["entry_id"] for p in picks}
    if not managers:
        return {}
    counts: dict[int, int] = {}
    for p in picks:
        if p["is_captain"]:
            counts[p["element_id"]] = counts.get(p["element_id"], 0) + 1
    return {eid: n / len(managers) for eid, n in counts.items()}


def momentum(conn: sqlite3.Connection, gw: int) -> dict[int, float]:
    """Ownership change into `gw` from gw-1 (e.g. +0.15 = 15% more of the sample
    bought him). Empty if either gameweek isn't usable — a half-synced week
    would read as mass selling."""
    if gw < 2 or coverage(conn, gw) < _MIN_COVERAGE or coverage(conn, gw - 1) < _MIN_COVERAGE:
        return {}
    now, before = ownership(conn, gw), ownership(conn, gw - 1)
    return {eid: now.get(eid, 0.0) - before.get(eid, 0.0) for eid in set(now) | set(before)}


def field_net_share(element: dict, total_players: int) -> float:
    """This gameweek's live net transfers for a player as a share of all managers
    — the pre-deadline leading indicator that covers the one-week lag in the
    elite picks. Clamped to ±_FIELD_SHARE_CLAMP."""
    if not total_players:
        return 0.0
    net = (element.get("transfers_in_event") or 0) - (element.get("transfers_out_event") or 0)
    share = net / total_players
    return max(-_FIELD_SHARE_CLAMP, min(_FIELD_SHARE_CLAMP, share))
