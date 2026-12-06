"""Backtest of Robin's crowd signals on past gameweeks — pure logic.

The rule from the GW1-14 post-mortem: the GW1-14 trouble came from rules
added one at a time with nothing measuring the overall result. A change to the
weights in services/fpl_signals.py should be checked here first.

What it measures: before each deadline g, rank every player who played in
g-1 by a score using only information available then, take the top N per
position, and record what they actually scored over g..g+2. A strategy's
"lift" is its picks' average points minus the form-only baseline's picks.
That isolates the signal: if adding the elite crowd doesn't lift the picks
above form alone, it isn't helping.

It ranks buys, it doesn't replay full squads: historical Solio data and
Robin's as-of-the-time xP inputs aren't available, so recent form stands in
for "the model". That's a deliberate limit — it tests the crowd terms, which
are the part being tuned.

Dataset shape (built by scripts/fpl_backtest.py from the public API):
    players: {id: {"pos": 1-4, "cost": tenths, "hist": {gw: {"pts", "minutes", "transfers_balance"}}}}
    elite_own: {gw: {id: share 0-1}}
    total_players: int
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass

from services.fpl_elite import field_net_share
from services.fpl_signals import crowd_bonus

FORM_WINDOW = 4
OUTCOME_WINDOW = 3


@dataclass(frozen=True)
class Strategy:
    name: str
    own_weight: float = 0.0
    momentum_weight: float = 0.0
    field_weight: float = 0.0


def form(player: dict, gw: int) -> float:
    """Average points over the FORM_WINDOW gameweeks before `gw` — the
    stand-in for a projection model, using only pre-deadline information."""
    pts = [player["hist"].get(g, {}).get("pts", 0) for g in range(max(1, gw - FORM_WINDOW), gw)]
    return sum(pts) / len(pts) if pts else 0.0


def outcome(player: dict, gw: int) -> int:
    return sum(player["hist"].get(g, {}).get("pts", 0) for g in range(gw, gw + OUTCOME_WINDOW))


def score(player_id: int, player: dict, gw: int, data: dict, s: Strategy) -> float:
    """Form plus the production crowd bonus, with the elite data one week
    stale (picks for gw-1 are the newest visible before deadline gw) and the
    field momentum from gw's own pre-deadline transfers."""
    own_now = data["elite_own"].get(gw - 1, {})
    own_before = data["elite_own"].get(gw - 2, {})
    momentum = own_now.get(player_id, 0.0) - own_before.get(player_id, 0.0) if own_before else 0.0
    row = player["hist"].get(gw, {})
    field = field_net_share(
        {"transfers_in_event": max(row.get("transfers_balance", 0), 0),
         "transfers_out_event": max(-row.get("transfers_balance", 0), 0)},
        data["total_players"],
    )
    bonus = crowd_bonus(own_now.get(player_id, 0.0), momentum, field,
                        own_weight=s.own_weight, momentum_weight=s.momentum_weight, field_weight=s.field_weight)
    return form(player, gw) + bonus


def picks_for_gw(data: dict, gw: int, s: Strategy, top_n: int, max_cost: int | None = None) -> list[int]:
    eligible = [
        (pid, p) for pid, p in data["players"].items()
        if p["hist"].get(gw - 1, {}).get("minutes", 0) > 0 and (max_cost is None or p["cost"] <= max_cost)
    ]
    chosen = []
    for pos in (1, 2, 3, 4):
        group = [(pid, p) for pid, p in eligible if p["pos"] == pos]
        group.sort(key=lambda t: -score(t[0], t[1], gw, data, s))
        chosen += [pid for pid, _ in group[:top_n]]
    return chosen


def evaluate(data: dict, strategies: list[Strategy], gws: list[int], top_n: int = 5,
             max_cost: int | None = None) -> dict[str, dict]:
    """{strategy: {"avg_points": mean outcome of its picks, "lift_vs_form": vs the
    first strategy, "weeks_ahead": GWs where it beat the first strategy}}. The first
    strategy is the baseline — pass form-only first."""
    per_gw: dict[str, list[float]] = {s.name: [] for s in strategies}
    for gw in gws:
        for s in strategies:
            ids = picks_for_gw(data, gw, s, top_n, max_cost)
            if ids:
                per_gw[s.name].append(statistics.mean(outcome(data["players"][i], gw) for i in ids))
    base = per_gw[strategies[0].name]
    report = {}
    for s in strategies:
        vals = per_gw[s.name]
        report[s.name] = {
            "avg_points": round(statistics.mean(vals), 2) if vals else None,
            "lift_vs_form": round(statistics.mean(v - b for v, b in zip(vals, base)), 2) if vals else None,
            "weeks_ahead": sum(1 for v, b in zip(vals, base) if v > b),
            "weeks": len(vals),
        }
    return report
