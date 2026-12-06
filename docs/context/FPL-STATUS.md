# FPL module — status and handover

**Last updated:** 6 Dec 2026, after GW14 (Dec 2026 rebuild). Read this first in any new session.

Companion docs: `FPL-CONTEXT.md` (strategy doctrine, config, league) and
`docs/history/PHASE1-BRIEF.md`/`PHASE2-BRIEF.md`/`PHASE3-BRIEF.md` (build history).

---

## Season position (GW14)

Team 6748844 "Reece lightning", league 1342398 "FPL Rugby league", 8 managers.

- **8th of 8: 729 points.** 7th has 769; the leader has 910 (overall rank ~30k).
- Globally Ollie is about average: rank 4.63m of 11.4m. The league is unusually strong.
- **Target:** a top 20–25% overall pace. At GW14 the top 25% had 778 points and the top 20% had 792.

## What went wrong in GW1–14 (post-mortem, 6 Dec)

1. **The GW6 Wildcard and the GW12 Free Hit were built by hand in Claude chat, not by Robin.**
   - GW6–11 lost 68 points against the league median.
   - The Free Hit scored 49; the team it replaced would have scored 53.
2. **Transfers against the elite crowd lost points.** Ollie's moves were checked against an 80-manager elite sample:

   | Moves | Count | Average over the next 5 GWs |
   |---|---|---|
   | WITH the elite | 12 | +8.1 points |
   | AGAINST the elite | 4 | −14.0 points |

   The worst was Konsa → Diop: −36.
3. **Robin's recommendations refused to run from about GW3 to GW9** (the money-check bug, fixed 22 Oct). Recommendations were never logged, so "did following Robin help?" couldn't be answered.
4. **Bench Boost was still unused at GW14**, with a dead bench.

## The Dec 2026 rebuild

Principle: Robin is the place that combines sources, not an oracle.

| Area | Where | What it does |
|---|---|---|
| Elite crowd | `services/fpl_elite.py` | Fixed sample of ~100 managers (Overall league pages 1 and 200). Synced after each deadline, capped per tick. Gives ownership, momentum and captaincy. |
| Solio projections | `services/fpl_external.py` | Agent-allowed public feed. Top ~30 players only, refreshed at most every 4 hours. Never fatal. |
| Signal blend | `services/fpl_signals.py` | Robin v1 xP, with Solio blended in for this GW, plus a crowd bonus. All weights are in one place. |
| Transfer options | `tools/fpl.py` | Options from hold up to every banked free transfer (`t3`/`t4`/`t5`). Chosen on `plan_value`: a banked FT is worth 1.5 xP, and the first move at the 5-FT cap is free. |
| Differential cap | `tools/fpl.py` | At most 1 new buy under 10% elite ownership. If no legal squad fits under the cap, Robin relaxes it rather than failing. |
| Lineup | `tools/fpl.py` | XI, bench and captain re-picked on this-GW xP after the 5-GW squad solve. |
| Flagged players | `tools/fpl.py` | A doubtful player Ollie owns now gives a warning instead of blocking the whole recommendation. |
| Recommendation log | `recommendations` table | Every recommendation is logged. The GW review prints "You vs Robin": transfers followed, captain, and what Robin's XI would have scored. |
| Bench Boost | `services/fpl_chips.py` | Plans the week with the best bench xP to the end of the chip window. Values the bench more while the chip is pending. Says "play this week" when this week is the best left, which guarantees it's used by the last week. |
| Chip squads | `get_fpl_chip_squad` tool | Wildcard and Free Hit squads from the same solver. |
| Backtest | `services/fpl_backtest.py` + `scripts/fpl_backtest.py` | Ranks buys by each signal before each deadline and scores them on the next 3 GWs. |

**First backtest (6 Dec, deadlines GW3–11):**
- Production weights beat form-only picks in 8 of 9 weeks, by +0.35 points per pick.
- Most of the gain comes from the pre-deadline field momentum.
- A weight sweep favoured heavier crowd weights (best +0.78), but only on 9 weeks of data with a cruder base model. **Weights were not retuned. Re-run after GW17** (`.venv/Scripts/python scripts/fpl_backtest.py <cache_dir>`).

## Open items

- **Live check on the next Thursday briefing:**
  - the Sources block appears
  - the elite sample has synced (check `elite_picks`)
  - the Solio line appears
- **Season-long "You vs Robin" scorecard:** Sprint 3 in the Dec 2026 plan.
- **Set-2 chip plan:** Sprint 3. Blank and double gameweeks (GW25–37) are known from `services/fpl_calendar.py`.
- **League chase mode** (`services/fpl_league.py:81-97`): currently only active with fewer than 10 GWs left.

## Standing reminders

- **The GW19 deadline (set-1 expiry) is Fri 1 Jan 2027, 18:30 GMT.** Earlier docs said 2 Jan; that was wrong.
- **GW33 (Sat 24 Apr 2027) collides with the FA Cup semi-finals.** It's the second-set Free Hit target, with doubles across GW34–37.
- Never build a chip squad by hand; use `get_fpl_chip_squad`.
- Captaincy is the single biggest lever. Revisit it every week, not once a season.
