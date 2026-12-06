"""Backtest Robin's crowd signals against past gameweeks (manual tool, not a test).

    .venv/Scripts/python scripts/fpl_backtest.py <cache_dir>

Downloads (once, cached in <cache_dir>) every player's per-GW history and a
fixed elite sample's picks from the public FPL API, then prints how each
signal strategy's picks scored (services/fpl_backtest.py has the method).
The first run makes ~1,500 polite requests (~8 min); reruns use the cache.

Use it before changing a weight in services/fpl_signals.py: the change
should raise "lift_vs_form" here, or the commit should say why not.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import fpl_backtest, fpl_elite, fpl_signals  # noqa: E402

_BASE = "https://fantasy.premierleague.com/api/"
_HEADERS = {"User-Agent": "RobinFPL/1.0 (personal assistant backtest)"}
_ELITE_PER_PAGE = 30  # 60 managers across the two sample pages


def _get(url: str, path: Path) -> dict | list | None:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    for attempt in range(3):
        try:
            raw = urllib.request.urlopen(urllib.request.Request(url, headers=_HEADERS), timeout=30).read()
            path.write_bytes(raw)
            time.sleep(0.25)
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001 — retry, then give up on this one file
            if "404" in str(exc):
                return None
            time.sleep(2 * (attempt + 1))
    return None


def build_dataset(cache: Path) -> tuple[dict, list[int]]:
    cache.mkdir(parents=True, exist_ok=True)
    boot = _get(_BASE + "bootstrap-static/", cache / "bootstrap.json")
    finished = [e["id"] for e in boot["events"] if e["finished"]]

    players = {}
    for el in boot["elements"]:
        summ = _get(f"{_BASE}element-summary/{el['id']}/", cache / f"es_{el['id']}.json") or {}
        hist = {
            h["round"]: {"pts": h["total_points"], "minutes": h["minutes"], "transfers_balance": h["transfers_balance"]}
            for h in summ.get("history", [])
        }
        players[el["id"]] = {"pos": el["element_type"], "cost": el["now_cost"], "hist": hist}

    entries = []
    for page in fpl_elite.SAMPLE_PAGES:
        st = _get(f"{_BASE}leagues-classic/{fpl_elite.OVERALL_LEAGUE_ID}/standings/?page_standings={page}",
                  cache / f"ov_{page}.json")
        entries += [r["entry"] for r in st["standings"]["results"][:_ELITE_PER_PAGE]]
    elite_own = {}
    for gw in finished:
        counts, managers = {}, 0
        for e in entries:
            pk = _get(f"{_BASE}entry/{e}/event/{gw}/picks/", cache / f"pk_{e}_{gw}.json")
            if not pk:
                continue
            managers += 1
            for p in pk["picks"]:
                counts[p["element"]] = counts.get(p["element"], 0) + 1
        elite_own[gw] = {k: v / managers for k, v in counts.items()} if managers else {}

    data = {"players": players, "elite_own": elite_own, "total_players": boot.get("total_players", 0)}
    # Need 2 weeks of elite history before g and OUTCOME_WINDOW finished weeks from g.
    gws = [g for g in finished if g >= 3 and g + fpl_backtest.OUTCOME_WINDOW - 1 <= max(finished)]
    return data, gws


def main() -> None:
    cache = Path(sys.argv[1] if len(sys.argv) > 1 else "fpl_backtest_cache")
    data, gws = build_dataset(cache)
    S = fpl_backtest.Strategy
    production = S("production", fpl_signals.ELITE_OWN_WEIGHT, fpl_signals.ELITE_MOMENTUM_WEIGHT,
                   fpl_signals.FIELD_MOMENTUM_WEIGHT)
    strategies = [
        S("form only"),
        S("+ elite ownership (lagged)", own_weight=fpl_signals.ELITE_OWN_WEIGHT),
        S("+ elite momentum (lagged)", own_weight=fpl_signals.ELITE_OWN_WEIGHT,
          momentum_weight=fpl_signals.ELITE_MOMENTUM_WEIGHT),
        production,
    ]
    sweep = [S(f"own {o} / mom {m} / field {f}", o, m, f)
             for o in (0.5, 1.0, 2.0) for m in (0.0, 3.0, 6.0) for f in (0.0, 10.0, 20.0)]
    print(f"Gameweeks evaluated (deadline g, points g..g+2): {gws}\n")
    for label, max_cost in (("all prices", None), ("£7.5m and under", 75)):
        print(f"== Top 5 per position, {label} ==")
        for name, r in fpl_backtest.evaluate(data, strategies, gws, max_cost=max_cost).items():
            print(f"{name:32} avg {r['avg_points']:6.2f}  lift {r['lift_vs_form']:+5.2f}  "
                  f"ahead {r['weeks_ahead']}/{r['weeks']}")
        print()
    print("== Weight sweep (all prices), best 8 by lift ==")
    swept = fpl_backtest.evaluate(data, [strategies[0]] + sweep, gws)
    for name, r in sorted(((n, r) for n, r in swept.items() if n != "form only"),
                          key=lambda t: -t[1]["lift_vs_form"])[:8]:
        print(f"{name:32} lift {r['lift_vs_form']:+5.2f}  ahead {r['weeks_ahead']}/{r['weeks']}")


if __name__ == "__main__":
    main()
