"""How Robin combines its three inputs into the numbers the solver plans on.

Dec 2026 rebuild principle: Robin is a synthesiser, not an oracle.
  1. Elite crowd (services/fpl_elite.py) — WHO to own. Strongest measured
     signal, but a week stale.
  2. Solio Analytics (services/fpl_external.py) — this-GW projection from a
     proper public model, for the players its feed covers.
  3. Robin's own v1 xP (services/fpl_xp_v1.py) — full coverage and the
     5-GW horizon, so it's the base everything else adjusts.
Plus field transfer momentum (bootstrap transfers_in/out_event) as the
pre-deadline leading indicator that covers the elite lag.

All weights are priors, deliberately in one place: scripts/fpl_backtest.py
replays GW history to check them, and any change here should be justified by
it (the "patches with side-effects" lesson from GW1-14).

Units: everything is expected points per gameweek.
"""

from __future__ import annotations

from services.fpl_xp import HORIZON_DISCOUNT

# Solio's share of the blend for players it covers this gameweek.
SOLIO_WEIGHT = 0.6
# Template prior: +1.0 pt/GW for a player 100% of the elite own. The asymmetric
# risk argument (FPL-CONTEXT.md §2.2) made into a number.
ELITE_OWN_WEIGHT = 1.0
# Elite buying: +0.15 ownership change -> +0.45 pt/GW. Clamped at ±0.3.
ELITE_MOMENTUM_WEIGHT = 3.0
_MOMENTUM_CLAMP = 0.3
# Field net-transfer share (already clamped to ±0.06 upstream) -> up to ±0.6 pt/GW.
FIELD_MOMENTUM_WEIGHT = 10.0

# Below this elite ownership a purchase counts as a differential.
DIFFERENTIAL_OWNERSHIP = 0.10
# How many differential purchases one plan may make. 1 = a single calculated
# punt is allowed; a squad of them (the GW6 Wildcard) is not.
MAX_NEW_DIFFERENTIALS = 1


def blend_gw_xp(robin_xp: float, solio_xp: float | None) -> float:
    if solio_xp is None:
        return robin_xp
    return SOLIO_WEIGHT * solio_xp + (1 - SOLIO_WEIGHT) * robin_xp


def crowd_bonus(
    elite_own: float, elite_momentum: float, field_share: float,
    own_weight: float | None = None, momentum_weight: float | None = None, field_weight: float | None = None,
) -> float:
    """Per-gameweek bonus from what the crowd owns and is buying. The weight
    overrides exist for scripts/fpl_backtest.py's weight sweep — production
    always uses the module constants."""
    mom = max(-_MOMENTUM_CLAMP, min(_MOMENTUM_CLAMP, elite_momentum))
    return (
        (ELITE_OWN_WEIGHT if own_weight is None else own_weight) * elite_own
        + (ELITE_MOMENTUM_WEIGHT if momentum_weight is None else momentum_weight) * mom
        + (FIELD_MOMENTUM_WEIGHT if field_weight is None else field_weight) * field_share
    )


def planning_horizon_xp(
    raw_by_gw: dict[int, float], start_gw: int, solio_xp: float | None, bonus_per_gw: float,
) -> float:
    """Discounted horizon value the squad solve plans on: this-GW xP blended
    with Solio, later GWs from Robin's model, plus the crowd bonus on every
    gameweek the player actually plays (a blank earns no bonus)."""
    total = 0.0
    for i, (gw, xp) in enumerate(sorted(raw_by_gw.items())):
        if gw == start_gw:
            xp = blend_gw_xp(xp, solio_xp)
        plays = xp > 0
        total += (xp + (bonus_per_gw if plays else 0.0)) * (HORIZON_DISCOUNT ** i)
    return total
