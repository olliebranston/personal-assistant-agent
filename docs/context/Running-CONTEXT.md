# Running Context — London Marathon 2027

Companion to `docs/context/Gym-CONTEXT.md`. Like every file in
`docs/context/`, this is a human/design reference: nothing reads it at
runtime.

**Where things live:**
- **The plan:** `tools/running.py` (`_MARATHON_PLAN`, `TARGET_PACE`, `_TRAINING_RULES`). Robin reads it through `get_training_week`.
- **The gym side:** `tools/gym.py` (`_due_session`, `_SESSION_PLANS["circuit"]`).
- **The prose:** `main.py`'s `_ROBIN_SYSTEM` RUNNING KNOWLEDGE block.

If this doc changes, those need updating too for it to have any effect.

---

## Goals

**Race:** London Marathon, **Sun 25 April 2027**. It's a one-off two-day event that year, and Ollie's day is the Sunday.

| Medal | Target |
|-------|--------|
| Bronze | sub-3:50 |
| Silver | sub-3:45 |
| Gold | sub-3:30 |

**Starting point (Dec 2026):**
- About two 7km runs in the previous 2 months.
- ~3h/week of cycling until September 2026.
- 2023 marathon: 3:50 on 3 runs a week and almost no gym. He paced it badly and faded.
- No past running injuries. Avoiding them is a priority.

**Build:**
- 197cm and 105kg, so heavy for a runner.
- The circuits and core work are there to make the body impact-ready, and to keep the torso lean and strong rather than bulky.

**Dropped:** the sub-20 5k goal for end of 2026. The marathon takes priority.

---

## How this plan was built (Dec 2026)

v1 was built around a "no run >10% longer than your longest in 30 days" guardrail ([2025 cohort study](https://pmc.ncbi.nlm.nih.gov/articles/PMC12421110)). It capped the long run at 25–28km, and Ollie rejected it. Don't reinstate that rule.

v2 was rebuilt from published plans:
- [Runna 3-runs-a-week beginner plan](https://www.justgiving.com/wp-content/uploads/2025/11/runna-justgiving_sample_16-week-marathon-plan_beginner_3_km-2.pdf): long run 7km→32km in 13 weeks.
- [TCS London Improver](https://www.londonmarathonevents.co.uk/sites/default/files/2025-10/2026_TCSLM_Improver_Training_Plan.pdf) and [Advanced](https://www.londonmarathonevents.co.uk/sites/default/files/2025-10/2026_TCSLM_Advanced_Training_Plan.pdf) plans (Martin Yelling): 16 weeks, a half marathon about 6 weeks out, and a longest run of 32–35km 3 weeks out with marathon-pace (MP) blocks.
- [Hal Higdon Intermediate 1](https://www.halhigdon.com/training-programs/marathon-training/intermediate-1-marathon/): a step-back week every 3rd week.

v2 was then independently reviewed and revised into **v3**, which is what's below. v3 fixed:
- paces too aggressive for the goal
- too hard a start
- no recovery around the peak
- a heavy taper
- circuits badly placed next to the long run

Lighter weeks are there because every published plan has them. Fitness is banked in the recovery, and they absorb Christmas, illness and missed runs.

---

## The 20-week plan

TP = target marathon pace. Distances are km including warm-up and cool-down. **Bold = lighter week.**

| Wk | Week of | Mon easy | Tue | Thu zone 2 | Sat | Sun long | Total |
|---|---|---|---|---|---|---|---|
| 1 | 7 Dec 2026 | – | 5 easy | 5 + 4 strides | – | 7 | 17 |
| 2 | 14 Dec | – | 5 + 6 strides | 6 | – | 8 | 19 |
| 3 | 21 Dec | – | 5 easy | 5 | – | 9 | 19 |
| 4 | 28 Dec | – | 6: 6×1min brisk | 6 | – | 10 | 22 |
| 5 | 4 Jan 2027 | 4 | 6: 8×1min brisk | 6 | – | 12 | 28 |
| 6 | 11 Jan | 5 | 7: Primrose Hill 6×60s | 8 | – | 14 | 34 |
| **7** | 18 Jan | – | 6 easy + strides | 5 | 8: parkrun time trial | 10 | 29 |
| 8 | 25 Jan | 5 | 8: 5×800m | 9 | – | 16 | 38 |
| 9 | 1 Feb | 6 | 9: 3×8min tempo | 10 | – | 18 | 43 |
| 10 | 8 Feb | 6 | 9: 5×1km at 5k–10k effort | 10 | – | 20 | 45 |
| **11** | 15 Feb | – | 6 easy + strides | 8 | 8: parkrun time trial | 14 | 36 |
| 12 | 22 Feb | 7 | 10: 3×10min tempo | 12 | – | 23 | 52 |
| 13 | 1 Mar | 7 | 10: 30min at TP | 12 | – | 25, last 5 at TP | 54 |
| **14** | 8 Mar | 5 | 7 easy + strides | 6 | – | 21: half marathon race, Sun 14 Mar | 39 |
| 15 | 15 Mar | 5 | 9 easy (recover from race) | 12 | – | 26 easy | 52 |
| 16 | 22 Mar | 8 | 11: 40min at TP | 13 | – | 22 incl. 10 at TP | 54 |
| 17 | 29 Mar | 7 | 11: 3×10min tempo | 10 | – | 32, last 6 at TP; stop at 3h20. Dress rehearsal | 60 |
| 18 | 5 Apr | 6 | 9: 3×2km at TP | 9 | – | 18 | 42 |
| 19 | 12 Apr | 5 | 8: 20min at TP | 7 | – | 12 | 32 |
| 20 | 19 Apr | – | 6 incl. 12min at TP | 4 easy + strides | – | **RACE, Sun 25 Apr** | – |

Weeks 18–20 are the taper. The half marathon needs to be a **flat** course on or near Sun 14 Mar; a hilly one makes the result misleading.

---

## Paces

- **Easy / zone 2:** by heart rate on the Garmin Forerunner 55, conversational. Roughly 6:10–6:45/km for now.
- **Long run:** roughly 6:00–6:30/km.
- **Fast reps:** by effort until the week 7 time trial, then current 5k pace.
- **Tempo:** comfortably hard. After week 7, 5k pace + 20–25s/km.
- **TP:** **5:17/km (silver)** until the half, then set by the half result (table below).

Each TP is set about 2 minutes under its goal time, rather than exactly at goal pace. Two things eat the margin. First, the slow first 5km costs 25–50s. Second, watches in London read 0.5–1% long, from tall buildings, Canary Wharf, and not running the tangents. Pace bare goal pace (e.g. 5:20 → 3:45:02) and a perfectly run race finishes just outside each target. Ollie chose the buffer, Dec 2026.

| Half time | Race target | TP |
|---|---|---|
| 1:37 or faster | Gold, sub-3:30 | 4:56/km |
| 1:37–1:41 | 3:35–3:40 (beats silver) | ~5:07/km |
| 1:41–1:44 | Silver, sub-3:45 | 5:17/km |
| 1:44–1:46 | Bronze, sub-3:50 | 5:24/km |
| Over 1:46 | Reassess with Ollie | – |

The cut-offs are judgement calls, and Ollie kept them. A stricter set (≤1:35 / 1:40 / 1:43 / 1:45) would match the "real marathons are ~10 min slower than the Riegel prediction" correction exactly. After the half, change `TARGET_PACE` in `tools/running.py` and deploy.

---

## Rules

- **Missed long run:** repeat the last completed one rather than jumping ahead. From Sun 4 Apr, never make one up; carry on with the taper. `get_training_week`'s `long_run.recommended_km` applies this:
  - A week's long run counts as done if any run logged that week reaches ≥90% of the planned km.
  - Lighter and race weeks are never the reference.
- **Missed weekday run:** skip it.
- **Pain that changes his stride:** stop, rest, and don't make the session up. If it lasts more than a few days, suggest a physio.
- **Gels:** on every training run of 20km or more, and in the half.
- **Race pacing** (the 2023 mistake):
  - First 5km 5–10s/km slower than TP.
  - Hold TP to 32km. Only push after that.
  - Pace from the official km/mile markers, not the watch's average.

---

## Weekly structure (gym + runs)

| Day | AM | PM |
|---|---|---|
| Mon | Upper A (push) + core | Easy run (from wk 5) |
| Tue | Circuit | Tue run (often run home via Regent's Park) |
| Wed | Upper B (pull) + core | – |
| Thu | Rest / mobility | Zone 2 run (long way home via Regent's Park) |
| Fri | Circuit | – |
| Sat | Rest, or the time trial (wks 7, 11) | – |
| Sun | Long run | – |

**Gym limits:**
- At most 2 upper-body sessions and 2 circuits a week.
- No Saturday circuit, so legs are fresh for the long run.
- Leg weight training is dropped for the block.

Robin works this out from weekly quotas rather than a rolling rotation (`tools/gym.py:_due_session`):
- A missed Monday push shows up on Wednesday.
- A rest day can offer a missed upper session as a make-up, except on Sunday.
- Race week never offers a circuit.

**Commute:** normally a 10-minute cycle, sometimes a walk. Any weekday run can double as the commute: a longer route in, or home via Regent's Park. Every Sunday at 6pm Robin sends the week ahead (`bot/scheduler.py:_sunday_week_ahead`), listing each run with its pace and priority and flagging which could be the commute.

**Not logged:** cycling and competitive sport (golf, padel, tennis, football). Neither counts as a run. Saturday was a 45–75min bike ride in v3; Ollie dropped it (Dec 2026) in favour of rest.

**Priorities (Ollie, Dec 2026):**
- **Essential:** every run, and the week's first circuit (the "key session").
- **Optional:** upper-body gym, the second circuit, the circuit add-ons and strides. These are the first things to drop on a busy week.

**Pace on every run:** `get_training_week` gives each run its own pace. TP (5:17/km) is race pace, used only for sections marked TP (first in week 13). Easy and long runs are slower; see Paces.

### The circuit (stability, proprioception, impact prep)

High-step rotations, walkout push-ups, jump squats, mountain climber push-ups, reverse lunges.
- **Timing:** 45s on / 15s off each, so 5 minutes a round.
- **Rounds:** round 1 is a gentle warm-up. Rest 30–60s between rounds. Finish with a few minutes' walk or jog.
- **Add-on after each circuit:** 2–3 sets of calf raises plus step-ups or split squats. Skip the add-ons in weeks 18–20.
- **Logging:** as one `log_exercises` item named `circuit`, with sets = rounds completed, reps = 0, details in notes. The add-ons log as normal exercises.

| Weeks | Circuits | Rounds | Notes |
|---|---|---|---|
| 1 | 2 | 2 | No jumps: bodyweight squats instead of jump squats |
| 2 | 2 | 3 | Jump squats in 1 round only |
| 3–4 | 2 (1 ok at Christmas) | 3 | Controlled jumps |
| 5–6 | 2 | 4 | Not all-out |
| 7 | 1 (Tue) | 3 | Lighter week |
| 8–10, 12–13 | 2 | 5 | Last round all-out on Tuesday only; Friday controlled |
| 11, 14 | 1 (Tue) | 3 | Lighter weeks |
| 15–17 | 2 | 3 | Controlled. Wk 15's Tuesday (2 days after the half) is 2 controlled rounds |
| 18–19 | 1 (Tue) | 2 | Light |
| 20 | 0 | – | Race week |

---

## Later (not built yet)

- Importing runs from Garmin Connect instead of logging by hand.
- Automatic TP from the half result.
- Revisiting the `short` gym session type (bucket 3 trim).

---

*Last updated: December 2026*
