"""External projections — Solio Analytics' public agent feed.

FPL-CONTEXT.md §0 said it in August: a homegrown xP model won't beat the
public projection models, and the GW1-14 post-mortem bore that out. Solio
publishes this-GW projections at /api/data/latest.json and explicitly
allows agents to read /api/data/ (robots.txt + llms.txt, Dec 2026), asking
only for attribution as "Solio Analytics" with a link.

Scope, honestly: the feed is a shortlist, not a full projection table — the
top ~30 projected players, top captains, differentials, goal/assist/bonus/
DefCon leaders and transfer trends for the next gameweek only. So Robin uses
it to (a) cross-check its own captain and XI, (b) report agreement, and
(c) nudge the projections of the players it does cover. Players outside the
feed keep Robin's own numbers.

Never fatal: any fetch/parse problem logs and returns nothing.
"""

from __future__ import annotations

import logging
import sqlite3
import unicodedata
from datetime import datetime, timedelta

import httpx

from storage.models import get_external_projections, replace_external_projections

logger = logging.getLogger(__name__)

SOURCE = "solio"
ATTRIBUTION = "Solio Analytics (fpl.solioanalytics.com)"
_URL = "https://fpl.solioanalytics.com/api/data/latest.json"
_HEADERS = {"User-Agent": "RobinFPL/1.0 (personal Telegram assistant)", "Accept": "application/json"}
_REFRESH = timedelta(hours=4)  # the feed's own refresh cadence
# Every list in the feed whose rows carry a per-player prPoints.
_PLAYER_LISTS = (
    "topProjected", "topCaptains", "topDifferentials", "topGoals", "topAssists",
    "topBonus", "topDefCon", "topTransfersIn", "topTransfersOut",
)


def normalise_name(name: str) -> str:
    """'Muharemović' / 'B.Fernandes' -> 'muharemovic' / 'bfernandes' — matched all
    63 feed names to FPL web_names in testing (6 Dec 2026)."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return ascii_name.casefold().replace(".", "").replace(" ", "").replace("-", "").replace("'", "")


def parse_feed(feed: dict, bootstrap: dict) -> tuple[int | None, list[dict], list[str]]:
    """-> (gameweek, rows [{element_id, xp, captain_xp}], unmatched names)."""
    team_by_short = {t["short_name"]: t["id"] for t in bootstrap.get("teams", [])}
    index = {(normalise_name(e["web_name"]), e["team"]): e["id"] for e in bootstrap.get("elements", [])}

    rows: dict[int, dict] = {}
    unmatched: list[str] = []
    for key in _PLAYER_LISTS:
        for r in feed.get(key) or []:
            if r.get("prPoints") is None:
                continue
            eid = index.get((normalise_name(r.get("name", "")), team_by_short.get(r.get("team"))))
            if eid is None:
                unmatched.append(f"{r.get('name')} ({r.get('team')})")
                continue
            row = rows.setdefault(eid, {"element_id": eid, "xp": float(r["prPoints"]), "captain_xp": None})
            if key == "topCaptains" and r.get("captainProjPoints") is not None:
                row["captain_xp"] = float(r["captainProjPoints"])
    return feed.get("gameweek"), list(rows.values()), sorted(set(unmatched))


async def fetch_feed() -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.get(_URL, headers=_HEADERS)
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Solio feed unavailable: %s", exc)
        return None


async def refresh(conn: sqlite3.Connection, gw: int, bootstrap: dict, now: datetime) -> list[dict]:
    """Return this gameweek's Solio rows, re-fetching if the stored copy is older
    than the feed's 4-hour cadence. A feed for a different gameweek (e.g. just
    after a deadline, before Solio rolls over) is ignored, not stored."""
    stored = get_external_projections(conn, gw, SOURCE)
    if stored:
        fetched_at = datetime.fromisoformat(stored[0]["fetched_at"])
        if now - fetched_at < _REFRESH:
            return stored

    feed = await fetch_feed()
    if feed is None:
        return stored
    feed_gw, rows, unmatched = parse_feed(feed, bootstrap)
    if feed_gw != gw:
        logger.info("Solio feed is for GW%s, not GW%d — not using it", feed_gw, gw)
        return stored
    if unmatched:
        logger.info("Solio: %d name(s) not matched to FPL players: %s", len(unmatched), ", ".join(unmatched))
    if rows:
        replace_external_projections(conn, gw, SOURCE, now.isoformat(), rows)
        return get_external_projections(conn, gw, SOURCE)
    return stored
