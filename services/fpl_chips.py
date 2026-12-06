"""Chip planning from projections — the Bench Boost window.

GW1-14 lesson: every rival who played Bench Boost banked +17 to +35 over the
gameweek average with it; Ollie's was still unused at GW14 with a bench of a
0-minute keeper and 1-2 point fodder, so playing it then was worth ~5 points.
The fix is two-sided: pick the best week from projections, and make the
squad solve value the bench more while the chip is still to be played.

Pure functions — tools/fpl.py supplies the squad and per-GW projections.
"""

from __future__ import annotations

from services.fpl_optimiser import BENCH_WEIGHT, pick_lineup

# A bench player projecting under this in the chosen week is "dead weight"
# for a Bench Boost — worth a free transfer to fix before playing it.
WEAK_BENCH_XP = 1.5


def pending_bench_weight(horizon: int) -> float:
    """Bench weight for the squad solve while Bench Boost sits inside the
    planning horizon: one of the `horizon` gameweeks scores the bench in full,
    so on average the bench is worth BENCH_WEIGHT + (1 - BENCH_WEIGHT)/horizon."""
    return BENCH_WEIGHT + (1 - BENCH_WEIGHT) / horizon


def bench_boost_plan(
    squad: set[int], positions: dict[int, str], xp_by_gw: dict[int, dict[int, float]], gws: list[int],
) -> dict | None:
    """Bench xP of `squad` for each gameweek in `gws` (the bench being whoever
    the best XI for that week leaves out). Returns {best_gw, per_gw: [{gw,
    bench_xp, weak_bench}]}, or None with no gameweeks to plan."""
    per_gw = []
    for gw in gws:
        gw_xp = {e: xp_by_gw.get(e, {}).get(gw, 0.0) for e in squad}
        _xi, bench = pick_lineup(squad, positions, gw_xp)
        per_gw.append({
            "gw": gw,
            "bench_xp": round(sum(gw_xp[e] for e in bench), 1),
            "weak_bench": [e for e in bench if gw_xp[e] < WEAK_BENCH_XP],
        })
    if not per_gw:
        return None
    best = max(per_gw, key=lambda r: r["bench_xp"])
    return {"best_gw": best["gw"], "per_gw": per_gw}
