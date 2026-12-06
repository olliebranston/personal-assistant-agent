# Gym Context

## Goals

**Until 25 April 2027 the London Marathon comes first** (bronze sub-3:50 /
silver sub-3:45 / gold sub-3:30). The gym supports it: upper-body PBs are
welcome if they come, but nothing in the gym should compromise the running.

| Goal | Current | Target |
|------|---------|--------|
| Marathon time | 3:50 PB (2023) | Sub-3:50 / 3:45 / 3:30, London Marathon 25 Apr 2027 |
| Bench press | ~60–70kg | 100kg — keep pushing if it comes |
| Back squat | ~80–100kg | 150kg — parked until after April (no leg weights in the marathon block) |
| Physique | 105kg, 197cm | Lean, strong core and torso over bulk during the marathon block |

See `docs/context/Running-CONTEXT.md` for the full 20-week plan, paces,
rules and the circuit progression. This file covers the gym side.


---

## Weekly Structure

Marathon block (Dec 2026 – Apr 2027). Gym is mornings, Mon–Fri, roughly 4
days; runs are mostly evenings (often running home via Regent's Park).

| Day | AM | PM |
|---|---|---|
| Mon | Upper A (push) + core | Easy run (from week 5) |
| Tue | Circuit | Tue run |
| Wed | Upper B (pull) + core | – |
| Thu | Rest / mobility | Zone 2 run |
| Fri | Circuit | – |
| Sat | Rest, or time trial (weeks 7, 11) | – |
| Sun | Long run | – |

- At most 2 upper sessions and 2 circuits a week; the circuit count varies
  by week (0 in race week) — see the progression table in
  Running-CONTEXT.md. No Saturday circuit.
- Priorities: every run and the week's first circuit are essential.
  Upper-body gym, the second circuit and the circuit add-ons are optional.
- Commute is normally a 10-minute cycle (sometimes a walk, or a run when it
  doubles as a plan run). It's untracked, like competitive sport (golf,
  padel, tennis, football), which counts as active recovery, not training.

No injuries. Ollie is cautious about injury as running volume builds —
the circuit progression starts with no jumps and builds up deliberately.

---

## Training Split — Marathon Block

Push and pull stay (with a core finisher each); leg weights are replaced by
the stability circuit (high-step rotations, walkout push-ups, jump squats,
mountain climber push-ups, reverse lunges — 45s on / 15s off, rounds per
week from the plan, calf-raise + step-up add-ons). The legs plan below is
kept for reference and history but isn't in the weekly rotation.

Robin picks the session from weekly quotas, not a rolling PPL cycle:
`tools/gym.py:_due_session` takes today's default from the week above, and
if that category's quota is met offers the other one, or "rest". A missed
Monday push shows up on Wednesday. Push vs pull alternates from the last
upper session logged.

### Exercise Ordering Rule

Every session follows this order (enforced structurally by the ordered list
in `tools/gym.py:_SESSION_PLANS`, not left to the LLM to infer per session):

1. **Start with the session's signature compound/bodyweight movement** —
   push starts with dips, pull starts with pull-ups, legs starts with
   squats/Bulgarian split squats.
2. **Then the rest of the compound, multi-muscle movements**, most
   challenging/most-muscle-groups first (e.g. DB bench press, bent over DB
   rows, Romanian deadlifts, leg press) — before any isolation work.
3. **Isolation exercises last.** Within the isolation tail, group by
   equipment where more than one isolation exercise shares it (e.g. two
   dumbbell exercises back to back); when equipment doesn't group cleanly,
   order by muscle group, generally mirroring the muscle sequence the
   compounds already worked (e.g. push: chest → shoulders → triceps).
4. **Core finisher last** (marathon block).

### Push — Chest, Shoulders, Triceps

**Standard session (Ollie, Oct 2026; core finisher added Dec 2026), exactly
as `tools/gym.py:_SESSION_PLANS["push"]` returns it via `get_session_plan`.**
Targets come from logged history (progression); the sets×reps shown are
only the fallback for an exercise with no history yet. Swapping exercises
in or out on the day is fine — this is the default, not a constraint.
1. Dips — 4×10
2. DB bench press (flat; also logged as "DB press", "DB bench") — 3×8
3. Pec fly — 3×8
4. Machine raises (machine lateral raises) — 3×8
5. Overhead tricep extensions (also logged as "overhead rope extensions") — 3×8
6. Pallof press — 3×10 each side (core finisher — or dead bugs / plank
   variations). Rope pulldowns were traded out for it; still a swap option.

Logged-name variants are matched by `_EXERCISE_ALIAS_GROUPS` in
`tools/gym.py`, so history logged under any of them reaches the plan.

**Other options — swap in on the day:**
- Cable pec fly, incline dumbbell bench, close-grip dumbbell bench
- Barbell bench press (target: 100kg), overhead press
- Chest press machine
- Cable/machine lateral raises — 3×10 (rotate with DB raises)
- Skullcrushers — 4×8
- Tricep extension (cable or machine) — 3×10 ← drop set candidate
- Ab finishers (2–3 exercises, tack on at end): ab crunches, sit-ups, plank

---

### Pull — Back, Biceps, Rear Delts

**Standard session (Ollie, Oct 2026; core finisher added Dec 2026), exactly
as `tools/gym.py:_SESSION_PLANS["pull"]` returns it** (same rules as push:
history drives targets, 3×8 is only the no-history fallback, swaps fine):
1. Pull-ups — 4×5–8
2. Bent over DB rows (also logged as "DB bent over rows", "bent over rows") — 3×8
3. Delt fly — 3×8
4. Face pulls — 3×8
5. Incline DB bicep curls (also logged as "incline DB curls") — 3×8
6. Dead bugs — 3×10 each side (core finisher — or Pallof press / plank
   variations). Rope pull-ups were traded out for it; still a swap option.

**Wider options to swap in on the day:**

**Vertical pulls:**
- Pull-ups / chin-ups — 4×5–8
- Cable pulldowns — 4×8–10

**Horizontal rows:**
- Bent over bar rows — 5×10
- Single dumbbell rows — 4×10 *(pull towards hip, not chest)*
- Machine rows — 4×8 *(shoulder-width grip — keeps it a back exercise)*
- Cable rows — 4×8 *(same width cue)*
- T-bar rows — 3×8–10 (rotate in for variety)

**Rear delts (don't skip — shoulder health):**
- Face pulls — 4×10
- Cable delt fly — 4×8
- Machine delt fly — 4×10 (rotate with cable version)

**Biceps:**
- Bar bicep curls — 4×10
- Incline dumbbell curls — 4×10 *(long head stretch)*
- EZ bar curls — 4×8 (rotate with bar curls)
- Machine / dumbbell curls — 3×8–10 ← drop set candidate

**Back accessories (rotate in, not every session):**
- Shrugs — 3×10
- Upright rows — 4×10
- Dumbbell pullover — 3×10
- Front facing rows — 4×8

---

### Legs — Quads, Hamstrings, Glutes, Calves

*Parked for the marathon block — not in the weekly rotation until after
25 April 2027. Kept as reference and so leg history stays readable.*

**Primary compounds:**
- Squats (Smith machine) — 5×8 (working weight: ~80–100kg, target: 150kg)
- Bulgarian split squats — 4×10 *(do these early — they're brutal)*
- Leg press — 4×8
- Goblet squats — 4×10 (rotate in as higher-rep finisher)

**Hamstrings / posterior chain:**
- Romanian deadlifts — 4×10 *(hip hinge, bar close, soft knee)*
- Bent-over bell lifts — 5×8 *(brace hard)*
- Hamstring curls machine — 3×8
- Lunges — 3×10 each leg

**Isolation:**
- Quad extensions — 4×8–10
- Hip extensions / abductors — 4×10
- Calf raises — 4×15 ← natural 15+ rep set, slow eccentric

> **Time-tight legs session:** Squats + Bulgarians + RDLs + hamstring curls. That's the non-negotiable core.

---

## Short Sessions (<30 mins) — Flexible Options

No fixed prescription. Pick based on what was missed or what needs work:

- **Missed a muscle group?** Run a focused blast: 5–6 exercises, one area, minimal rest.
- **Cardio focus?** Not during the marathon block — runs come from the plan (`get_training_week`).
- **Full-body circuit?** Compound-only: bench / rows / squats / press, 3×8 each, move fast.
- **Weak point work?** Whatever's lagging — arms, rear delts, calves tend to get dropped from full sessions.

---

## Running

Everything running — the 20-week London Marathon plan, paces, rules,
half-marathon target table and circuit progression — lives in
`docs/context/Running-CONTEXT.md` and `tools/running.py`. The 5k sub-20
goal was dropped in Dec 2026; the marathon takes priority.

---

## Key Principles

**Volume:**
- 10 sets/week per muscle = maximum growth signal
- 1–4 sets returns ~64% of the benefit — with 2 upper sessions a week you're in this range, which is fine for the marathon block
- If growth is a priority, running PPL twice (6 days) unlocks full volume — not realistic right now

**Rep ranges:**
- ¼ of sets should be 15+ reps
- Natural candidates: calf raises, lateral raises, cable flyes, rope pulldowns at higher reps
- Don't add exercises just to hit this — push reps on something you're already doing

**Drop sets:**
- Drop 20% → failure, drop another 20% → failure
- Fast to execute, still triggers growth
- Best on isolation finishers: tricep extensions, machine curls, pec fly, rope pulldowns
- Don't use on heavy compounds — fatigue cost too high

**Form cues (from training logs):**
- Diagonal/twist grip on bars: rotate bar to diagonal in the palm so force travels down the forearm
- Machine rows + cable rows: shoulder-width grip to keep it a back exercise
- Dumbbell rows: pull towards hip, not chest — better lat recruitment
- Form before weight, always

**Progressive overload:**
- This is the most important variable for both strength goals (bench 100kg, squat 150kg)
- The routine is the easy part; the tracking is where the actual gains come from
- The actual rule Robin applies (`tools/gym.py:_PROGRESSION_CYCLE`/
  `_PROGRESSION_INCREMENT_KG`): sets×reps advance through a fixed 4-step
  cycle at a given weight — 3×8 → 3×10 → 4×8 → 4×10. Completing 4×10 bumps
  the weight by +2.5kg and resets to 3×8 at the new weight. The
  recommendation is always based on the most advanced (weight, cycle-step)
  ever logged for an exercise, not just the last session, so one off day
  doesn't drag the target backwards — see `get_exercise_progression`.

---

## Exercise Library (Full List by Muscle)

All exercises logged across training sessions, plus rotation candidates.
**This is history/variety material, not what `get_session_plan` returns** —
the tool encodes a fixed 6-exercise rotation per session type
(`tools/gym.py:_SESSION_PLANS`, per the Push/Pull/Legs sections above); this
library is the broader set an exercise might be logged under or rotated
into, not a literal menu the bot picks from live.

### Chest
Close grip dumbbell bench, incline dumbbell bench, chest press machine, bench press, cable pec fly, pec fly machine, dips (forward lean), diamond press-ups

### Shoulders
Overhead press, military press, shoulder press machine, converging shoulder press, axle press, dumbbell overhead press, dumbbell lateral raises, cable lateral raises, machine lateral raises, upright row, raises (light, 5kg)

### Triceps
Rope pulldowns, rope tricep extension, tricep press machine, tricep extension machine, skullcrushers, dumbbell tricep extension, diamond press-ups

### Back
Bent over bar rows, bent over dumbbell rows, single dumbbell rows, machine rows, cable rows, front facing rows, T-bar rows, cable pulldowns (machine + cable), pull-ups, chin-ups, dumbbell pullover, shrugs, upright row

### Biceps
Bar bicep curls, machine bicep curls, dumbbell bicep curls, EZ bar curls, incline dumbbell curls, rope pull-ups

### Rear Delts
Face pulls, cable delt fly, machine delt fly

### Legs
Squats (Smith machine), Bulgarian split squats, lunges, goblet squats, leg press, Romanian deadlifts, bent-over bell lifts, hamstring curls, quad extensions, hip extensions, calf raises

### Core
Ab crunches, sit-ups, plank, crunches

---

## Weight Notation (from logs)

- `s[X]` = starting weight for that set (warm-up or first working set)
- Main number = working weight in kg
- Example: `s35 70 5×8` = start at 35kg, working sets at 70kg, 5 sets of 8 reps
- Where lbs noted, convert: 75 lbs ≈ 34kg

---

*Last updated: December 2026*