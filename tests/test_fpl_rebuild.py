"""Tests for the Dec 2026 FPL rebuild: elite-crowd signal, Solio feed, signal
blend, transfer-count/FT-value choice, this-GW lineup stage, non-blocking
validation, recommendation logging and the post-deadline reconciliation.
All offline — every network call is monkeypatched."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from bot import fpl_jobs
from services import fpl_client, fpl_elite, fpl_external, fpl_signals
from services.fpl_optimiser import (
    Candidate,
    SolveResult,
    free_transfers_next_week,
    pick_lineup,
    plan_value,
    solve,
)
from storage.models import (
    FPL_SIGNAL_DDLS,
    add_elite_entries,
    get_latest_recommendation,
    log_recommendation,
    replace_elite_picks,
    replace_my_picks,
)
from tests.fpl_fixtures import legal_squad_ids
from tests.test_tools_fpl_phase2 import _seed_current_squad, _wired  # noqa: F401 — pytest fixture
from tools.fpl import get_fpl_chip_squad, get_fpl_recommendation, reconcile_with_recommendation


def _signal_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for ddl in FPL_SIGNAL_DDLS:
        conn.execute(ddl)
    conn.commit()
    return conn


def _seed_elite(conn, gw: int, squads: dict[int, list[int]], captains: dict[int, int] | None = None) -> None:
    add_elite_entries(conn, [{"entry_id": e, "source_page": 1, "sampled_at": "x"} for e in squads])
    for entry_id, squad in squads.items():
        replace_elite_picks(conn, gw, entry_id, [
            {"element_id": el, "multiplier": 1, "is_captain": int((captains or {}).get(entry_id) == el)}
            for el in squad
        ])


# ── services/fpl_elite.py ────────────────────────────────────────────────────


def test_ownership_momentum_and_captaincy_from_the_sample():
    conn = _signal_conn()
    _seed_elite(conn, 3, {1: [10, 20], 2: [10, 30], 3: [10, 30], 4: [20, 30]})
    _seed_elite(conn, 4, {1: [10, 30], 2: [10, 30], 3: [10, 30], 4: [10, 30]}, captains={1: 10, 2: 10, 3: 30})

    own = fpl_elite.ownership(conn, 4)
    assert own[10] == 1.0 and own[30] == 1.0 and 20 not in own
    mom = fpl_elite.momentum(conn, 4)
    assert mom[10] == pytest.approx(0.25)
    assert mom[20] == pytest.approx(-0.5)
    capt = fpl_elite.captaincy(conn, 4)
    assert capt[10] == pytest.approx(0.5) and capt[30] == pytest.approx(0.25)
    assert fpl_elite.latest_usable_gw(conn, 10) == 4


def test_momentum_is_empty_when_last_week_is_barely_synced():
    """A half-synced week would read as everyone selling everything."""
    conn = _signal_conn()
    _seed_elite(conn, 4, {1: [10], 2: [10], 3: [10], 4: [10]})
    replace_elite_picks(conn, 3, 1, [{"element_id": 10, "multiplier": 1, "is_captain": 0}])  # 1 of 4 synced
    assert fpl_elite.momentum(conn, 4) == {}


@pytest.mark.asyncio
async def test_sync_gw_respects_the_call_budget_and_skips_404s(monkeypatch):
    conn = _signal_conn()
    add_elite_entries(conn, [{"entry_id": e, "source_page": 1, "sampled_at": "x"} for e in range(1, 6)])
    calls = []

    async def _picks(entry_id, gw):
        calls.append(entry_id)
        if entry_id == 2:
            return None  # not available — retried next tick
        return {"picks": [{"element": 99, "multiplier": 1, "is_captain": True}]}

    monkeypatch.setattr(fpl_client, "picks", _picks)
    monkeypatch.setattr(fpl_elite, "_CALL_SPACING_SEC", 0)

    assert await fpl_elite.sync_gw(conn, 7, max_calls=3) == 3
    assert calls == [1, 2, 3]
    assert await fpl_elite.sync_gw(conn, 7, max_calls=10) == 3  # 2 (retry), 4, 5
    assert fpl_elite.coverage(conn, 7) == pytest.approx(0.8)


@pytest.mark.asyncio
async def test_ensure_sample_draws_once(monkeypatch):
    conn = _signal_conn()
    pages = []

    async def _page(league_id, page):
        pages.append(page)
        return {"standings": {"results": [{"entry": page * 1000 + i} for i in range(3)]}}

    monkeypatch.setattr(fpl_client, "league_page", _page)
    assert await fpl_elite.ensure_sample(conn, "now") == 6
    assert await fpl_elite.ensure_sample(conn, "now") == 6
    assert pages == list(fpl_elite.SAMPLE_PAGES)


def test_field_net_share_is_clamped():
    el = {"transfers_in_event": 2_000_000, "transfers_out_event": 0}
    assert fpl_elite.field_net_share(el, 10_000_000) == pytest.approx(0.06)
    assert fpl_elite.field_net_share({"transfers_in_event": 0, "transfers_out_event": 100_000}, 10_000_000) == pytest.approx(-0.01)
    assert fpl_elite.field_net_share(el, 0) == 0.0


# ── services/fpl_external.py (Solio) ─────────────────────────────────────────

_BOOT = {
    "teams": [{"id": 1, "short_name": "LEE"}, {"id": 2, "short_name": "MUN"}],
    "elements": [
        {"id": 11, "web_name": "Muharemović", "team": 1},
        {"id": 22, "web_name": "B.Fernandes", "team": 2},
    ],
}


def _feed(gw: int = 15) -> dict:
    return {
        "gameweek": gw,
        "topProjected": [
            {"name": "Muharemovic", "team": "LEE", "prPoints": 4.1},
            {"name": "Nobody", "team": "MUN", "prPoints": 3.0},
        ],
        "topCaptains": [{"name": "B.Fernandes", "team": "MUN", "prPoints": 5.7, "captainProjPoints": 11.4}],
    }


def test_parse_feed_matches_accents_and_keeps_captain_projection():
    gw, rows, unmatched = fpl_external.parse_feed(_feed(), _BOOT)
    by_id = {r["element_id"]: r for r in rows}
    assert gw == 15
    assert by_id[11]["xp"] == pytest.approx(4.1) and by_id[11]["captain_xp"] is None
    assert by_id[22]["captain_xp"] == pytest.approx(11.4)
    assert unmatched == ["Nobody (MUN)"]


@pytest.mark.asyncio
async def test_refresh_caches_for_four_hours_and_ignores_other_gameweeks(monkeypatch):
    conn = _signal_conn()
    fetches = []
    feed = {"value": _feed(15)}

    async def _fetch():
        fetches.append(1)
        return feed["value"]

    monkeypatch.setattr(fpl_external, "fetch_feed", _fetch)
    t0 = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)

    assert len(await fpl_external.refresh(conn, 15, _BOOT, t0)) == 2
    assert len(await fpl_external.refresh(conn, 15, _BOOT, t0 + timedelta(hours=1))) == 2
    assert len(fetches) == 1  # served from the stored copy

    feed["value"] = _feed(16)  # Solio rolled over early: keep the GW15 copy
    rows = await fpl_external.refresh(conn, 15, _BOOT, t0 + timedelta(hours=5))
    assert len(fetches) == 2 and len(rows) == 2

    assert await fpl_external.refresh(conn, 14, _BOOT, t0) == []  # nothing for a GW it never covered


# ── services/fpl_signals.py ──────────────────────────────────────────────────


def test_horizon_blends_solio_only_this_week_and_skips_bonus_on_blanks():
    raw = {5: 4.0, 6: 0.0, 7: 4.0}
    plain = fpl_signals.planning_horizon_xp(raw, 5, None, 0.0)
    with_solio = fpl_signals.planning_horizon_xp(raw, 5, 6.0, 0.0)
    assert with_solio - plain == pytest.approx(fpl_signals.SOLIO_WEIGHT * 2.0)
    with_bonus = fpl_signals.planning_horizon_xp(raw, 5, None, 1.0)
    d = fpl_signals.HORIZON_DISCOUNT
    assert with_bonus - plain == pytest.approx(1.0 + d ** 2)  # no bonus for the GW6 blank


def test_crowd_bonus_clamps_elite_momentum():
    assert fpl_signals.crowd_bonus(0.0, 0.9, 0.0) == pytest.approx(fpl_signals.crowd_bonus(0.0, 0.3, 0.0))
    assert fpl_signals.crowd_bonus(1.0, 0.0, 0.0) == pytest.approx(fpl_signals.ELITE_OWN_WEIGHT)


# ── services/fpl_optimiser.py additions ──────────────────────────────────────

_POS = ["GK", "GK", "DEF", "DEF", "DEF", "DEF", "DEF", "MID", "MID", "MID", "MID", "MID", "FWD", "FWD", "FWD"]


def _pool() -> tuple[list[Candidate], set[int]]:
    """A cheap, weak current squad (ids 1-15, one club each) plus, per
    position slot, a strong 'differential' (100+) and a slightly weaker
    'template' option (200+), all affordable."""
    cands, squad = [], set()
    for i, pos in enumerate(_POS):
        cands.append(Candidate(i + 1, i + 1, pos, 40, 1.0))
        squad.add(i + 1)
        cands.append(Candidate(100 + i, 16 + i % 4, pos, 40, 9.0))
        cands.append(Candidate(200 + i, 20 - i % 4, pos, 40, 8.0))
    return cands, squad


def test_new_differentials_are_capped_but_owned_ones_dont_break_hold():
    cands, squad = _pool()
    diffs = {c.element_id for c in cands if c.element_id >= 100 and c.element_id < 200} | {1, 2, 3}
    sp = {e: 40 for e in squad}
    hold = solve(cands, squad, sp, bank=0, free_transfers=5, transfer_count=0,
                 differential_ids=diffs, max_new_differentials=1)
    assert hold.squad == squad
    capped = solve(cands, squad, sp, bank=0, free_transfers=5, transfer_count=4,
                   differential_ids=diffs, max_new_differentials=1)
    assert len(set(capped.transfers_in) & diffs) <= 1
    assert len(capped.transfers_in) == 4


def test_free_transfers_next_week_caps_at_five():
    assert free_transfers_next_week(1, 0) == 2
    assert free_transfers_next_week(1, 1) == 1
    assert free_transfers_next_week(5, 0) == 5
    assert free_transfers_next_week(5, 1) == 5  # the first move at the cap is free
    assert free_transfers_next_week(3, 5) == 1


def test_plan_value_makes_a_small_gain_beat_rolling_only_at_the_cap():
    hold = SolveResult(squad=set(), xi=set(), captain=0, vice=0, total_horizon_xp=50.0)
    small = SolveResult(squad=set(), xi=set(), captain=0, vice=0, transfers_out=[1], transfers_in=[2],
                        total_horizon_xp=51.0)
    assert plan_value(hold, 50.0, 1) > plan_value(small, 50.0, 1)
    assert plan_value(small, 50.0, 5) > plan_value(hold, 50.0, 5)


def test_pick_lineup_uses_this_week_and_stays_legal():
    squad = set(range(1, 16))
    positions = dict(zip(sorted(squad), _POS))
    gw_xp = {e: 5.0 for e in squad}
    gw_xp.update({3: 0.0, 4: 0.0, 13: 9.0, 14: 9.0, 15: 9.0, 1: 1.0, 2: 6.0})
    xi, bench = pick_lineup(squad, positions, gw_xp)
    assert len(xi) == 11 and 2 in xi and 1 not in xi
    assert {13, 14, 15} <= xi and 3 not in xi and 4 not in xi
    assert bench[-1] == 1 and len(bench) == 4


# ── tools/fpl.get_fpl_recommendation ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_recommendation_is_logged_with_sources(_wired):  # noqa: F811
    conn, bootstrap, _ = _wired
    squad = _seed_current_squad(conn, bootstrap)
    for gw in range(1, 10):
        _seed_elite(conn, gw, {e: sorted(squad) for e in range(1, 6)})

    result = await get_fpl_recommendation(conn)

    assert "error" not in result, result
    src = result["sources"]
    assert src["elite_sample"] == 5
    assert src["xi_elite_ownership_pct"] is not None
    logged = get_latest_recommendation(conn, result["gameweek"])
    assert logged["recommended_id"] == result["recommended"]
    assert logged["captain"] == result["captain"]["pick"]
    assert len(json.loads(logged["xi_json"])) == 11


@pytest.mark.asyncio
async def test_a_doubtful_owned_player_no_longer_blocks_the_recommendation(_wired):  # noqa: F811
    conn, bootstrap, _ = _wired
    squad = _seed_current_squad(conn, bootstrap)
    for el in bootstrap["elements"]:
        if el["id"] in squad and el["element_type"] == 3:
            el["status"], el["chance_of_playing_next_round"] = "d", 75
    result = await get_fpl_recommendation(conn)
    assert "error" not in result, result


@pytest.mark.asyncio
async def test_options_extend_to_every_banked_transfer(monkeypatch, _wired):  # noqa: F811
    conn, bootstrap, _ = _wired
    _seed_current_squad(conn, bootstrap)
    value = sum(e["now_cost"] for e in bootstrap["elements"] if e["id"] in legal_squad_ids()) + 5

    async def _history(team_id):
        return {"current": [
            {"event": g, "points": 50, "total_points": 50 * g, "overall_rank": 1, "bank": 5, "value": value,
             "event_transfers": 0, "event_transfers_cost": 0}
            for g in range(1, 5)
        ], "chips": []}

    monkeypatch.setattr(fpl_client, "entry_history", _history)
    result = await get_fpl_recommendation(conn)
    assert result["free_transfers"] == 4
    assert {o["id"] for o in result["options"]} == {"hold", "single", "aggressive", "t3", "t4"}


# ── reconciliation + message formatting ──────────────────────────────────────


@pytest.mark.asyncio
async def test_reconcile_compares_robin_with_what_was_fielded(monkeypatch):
    conn = _signal_conn()
    for ddl in ("CREATE TABLE my_picks (gw INTEGER, element_id INTEGER, position INTEGER, is_captain INTEGER, "
                "is_vice INTEGER, multiplier INTEGER, PRIMARY KEY (gw, element_id))",):
        conn.execute(ddl)
    log_recommendation(conn, {
        "gw": 15, "created_at": "2026-12-11T18:00:00", "recommended_id": "aggressive",
        "transfers_json": json.dumps([{"out": 1, "in": 101}, {"out": 2, "in": 102}]),
        "xi_json": json.dumps([101, 102, 3]), "bench_json": "[]", "captain": 101, "vice": 3,
        "xp_delta": 4.0, "sources_json": "{}",
    })
    replace_my_picks(conn, 15, [
        {"element_id": 101, "position": 1, "is_captain": 0, "is_vice": 0, "multiplier": 1},
        {"element_id": 2, "position": 2, "is_captain": 1, "is_vice": 0, "multiplier": 2},
        {"element_id": 3, "position": 3, "is_captain": 0, "is_vice": 1, "multiplier": 1},
    ])

    async def _live(gw):
        return {101: 10, 102: 6, 2: 2, 3: 1}

    monkeypatch.setattr(fpl_client, "live", _live)
    rec = await reconcile_with_recommendation(conn, 15)
    assert rec["transfers_followed"] == 1 and rec["transfers_recommended"] == 2
    assert rec["captain_followed"] is False
    assert rec["robin_xi_points"] == 10 + 6 + 1 + 10
    assert rec["your_points"] == 10 + 4 + 1
    assert await reconcile_with_recommendation(conn, 16) is None


def test_sources_lines_show_each_input():
    lines = fpl_jobs._sources_lines({
        "elite_gw": 14, "elite_sample": 100, "xi_elite_ownership_pct": 590,
        "incoming": [{"name": "Wirtz", "elite_own_pct": 55, "elite_change_pct": 12, "solio_xp": 4.7, "robin_xp": 4.1}],
        "captain_check": {"robin": "Haaland", "solio": "Haaland", "elite_last_gw": "B.Fernandes"},
        "attribution": fpl_external.ATTRIBUTION,
    })
    text = "\n".join(lines)
    assert "590%" in text and "Wirtz: elite 55% (+12), Solio 4.7, Robin 4.1" in text
    assert "Captain: Robin Haaland, Solio Haaland, elite last week B.Fernandes" in text
    assert "Solio Analytics" in text
    assert fpl_jobs._sources_lines(None) == []


# ── Bench Boost planning + chip squads (GW19 stage) ──────────────────────────


def test_bench_boost_plan_picks_the_strongest_bench_week_and_names_dead_weight():
    from services.fpl_chips import bench_boost_plan, pending_bench_weight
    from services.fpl_optimiser import BENCH_WEIGHT

    squad = set(range(1, 16))
    positions = dict(zip(sorted(squad), _POS))
    xp = {e: {15: 5.0, 16: 5.0, 17: 5.0} for e in squad}
    for e in (1, 7, 12, 15):  # bench GK, DEF, MID, FWD — strongest bench in GW17
        xp[e] = {15: 0.5, 16: 1.0, 17: 3.0}
    xp[1] = {15: 0.0, 16: 0.0, 17: 0.0}  # a keeper who never plays
    plan = bench_boost_plan(squad, positions, xp, [15, 16, 17])
    assert plan["best_gw"] == 17
    gw17 = next(r for r in plan["per_gw"] if r["gw"] == 17)
    assert gw17["bench_xp"] == pytest.approx(9.0) and gw17["weak_bench"] == [1]
    assert BENCH_WEIGHT < pending_bench_weight(5) < 1


@pytest.mark.asyncio
async def test_chip_squads_are_legal_and_free_hit_ignores_later_weeks(_wired):  # noqa: F811
    conn, bootstrap, _ = _wired
    _seed_current_squad(conn, bootstrap)
    for chip in ("wildcard", "freehit"):
        result = await get_fpl_chip_squad(conn, chip)
        assert "error" not in result, result
        assert len(result["xi"]) == 11 and len(result["bench"]) == 4
        assert result["projected_gain_vs_current"] >= 0
    assert (await get_fpl_chip_squad(conn, "freehit"))["planned_over_gws"] == 1
    assert "error" in await get_fpl_chip_squad(conn, "bboost")


def test_bench_boost_lines():
    lines = fpl_jobs._bench_boost_lines({
        "best_gw": 17, "last_gw": 19,
        "per_gw": [{"gw": 16, "bench_xp": 4.0, "weak_bench_names": []},
                   {"gw": 17, "bench_xp": 9.3, "weak_bench_names": ["Dubravka"]}],
    })
    assert lines[0] == "Bench Boost (expires GW19): bench xP GW16 4.0 · GW17 9.3 — best GW17."
    assert "Dubravka" in lines[1]
    assert fpl_jobs._bench_boost_lines(None) == []


# ── services/fpl_backtest.py (pure; the CLI in scripts/ does the fetching) ───


def _bt_dataset() -> dict:
    """Two midfielders with identical form. The elite are buying B (owned in
    GW3, not GW2), and B goes on to outscore A."""
    def hist(pts_before, pts_after):
        h = {g: {"pts": pts_before, "minutes": 90, "transfers_balance": 0} for g in range(1, 4)}
        h.update({g: {"pts": pts_after, "minutes": 90, "transfers_balance": 0} for g in range(4, 7)})
        return h
    return {
        "players": {1: {"pos": 3, "cost": 60, "hist": hist(5, 2)}, 2: {"pos": 3, "cost": 60, "hist": hist(5, 8)}},
        "elite_own": {2: {1: 0.5}, 3: {1: 0.5, 2: 0.6}},
        "total_players": 10_000_000,
    }


def test_backtest_credits_a_signal_that_picks_the_better_player():
    from services.fpl_backtest import Strategy, evaluate, form

    data = _bt_dataset()
    assert form(data["players"][1], 4) == 5.0
    report = evaluate(data, [Strategy("form only"), Strategy("crowd", 1.0, 3.0, 0.0)], [4], top_n=1)
    assert report["crowd"]["avg_points"] == 24  # picked B: 8 x 3 weeks
    assert report["crowd"]["lift_vs_form"] > 0 and report["crowd"]["weeks_ahead"] == 1


def test_backtest_only_uses_elite_data_visible_before_the_deadline():
    """Picks for deadline 4 may use elite GW3 (visible) but never GW4."""
    from services.fpl_backtest import Strategy, score

    data = _bt_dataset()
    data["elite_own"][4] = {1: 1.0}  # the future — must not change the GW4 score
    s = Strategy("own", own_weight=1.0)
    assert score(1, data["players"][1], 4, data, s) == pytest.approx(5.0 + 0.5)


# ── Season-replay fixes (Dec 2026): hits on points, TC armband, elite tiebreak ──


def _captain_fixture():
    from tests.fpl_fixtures import synthetic_bootstrap, synthetic_fixtures
    from tools.fpl import element_index, team_index

    boot = synthetic_bootstrap(num_gws=5)
    elements, teams = element_index(boot), team_index(boot)
    squad = legal_squad_ids()
    xi = set(sorted(squad)[:11])
    result = SolveResult(squad=squad, xi=xi, captain=min(xi), vice=max(xi))
    a, b, c = sorted(xi)[:3]
    gw_xp = {e: 1.0 for e in xi}
    gw_xp.update({a: 6.0, b: 5.5, c: 2.0})  # a and b within the 2-point "close" band
    return result, elements, teams, synthetic_fixtures(num_gws=5), gw_xp, a, b, c


def test_elite_captaincy_breaks_a_close_call_but_not_a_clear_one():
    from tools.fpl import _captain_section

    result, elements, teams, fixtures, gw_xp, a, b, _c = _captain_fixture()
    kw = dict(gw_xp=gw_xp)
    assert _captain_section(result, {}, elements, teams, fixtures, 1, **kw)["pick"] == a
    swapped = _captain_section(result, {}, elements, teams, fixtures, 1, elite_captaincy={a: 0.1, b: 0.5}, **kw)
    assert swapped["pick"] == b and "Elite tiebreak" in swapped["rationale"]
    small_gap = _captain_section(result, {}, elements, teams, fixtures, 1, elite_captaincy={a: 0.3, b: 0.4}, **kw)
    assert small_gap["pick"] == a
    gw_xp[a] = 9.0  # now a clear pick: the elite can't overrule it
    assert _captain_section(result, {}, elements, teams, fixtures, 1, elite_captaincy={b: 0.9}, **kw)["pick"] == a


def test_triple_captain_week_puts_the_armband_on_the_planned_player():
    from tools.fpl import _captain_section

    result, elements, teams, fixtures, gw_xp, a, _b, c = _captain_fixture()
    cap = _captain_section(result, {}, elements, teams, fixtures, 1, gw_xp=gw_xp, force_captain=c)
    assert cap["pick"] == c and "Triple Captain" in cap["rationale"]
    assert cap["vice"] != c


def test_a_hit_must_pay_for_itself_in_points_not_crowd_bonus():
    """Season replay: letting the crowd bonus justify -4s cost 12 points of
    extra hits and finished 20 points worse. Only projected points count."""
    from tools.fpl import hit_pays_for_itself

    assert hit_pays_for_itself(0.5, 0)          # free moves are always eligible
    assert not hit_pays_for_itself(5.9, 4)      # +5.9 points doesn't clear 4 + 2
    assert hit_pays_for_itself(6.1, 4)
    assert not hit_pays_for_itself(9.9, 8)      # two hits need > 8 + 2
    assert hit_pays_for_itself(10.1, 8)
