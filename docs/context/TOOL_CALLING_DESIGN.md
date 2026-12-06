# Tool-Calling Architecture — Design Document

Status: **Implemented.** §1, §3, and §4 (architecture, context system, tool
execution loop) describe the system as it actually works today — verified
against `main.py`, `services/openrouter.py`, and `tools/*.py`. §2 (the tool
catalog) has been regenerated below to match the current `tools/registry.py`
dispatch table; it drifted significantly out of date as tools were added
(FPL didn't exist when this doc was written) and reshaped (e.g. gym's
`log_exercise` was replaced by `log_exercises`, meal gained
`delete_food_log`/`reset_daily_food_log`). §5-§7 are kept as a historical
record of the decisions made during the migration — read them in the past
tense, not as open questions.

## 1. Overview

### 1.1 Current pattern

```
Telegram message
  → main.route_message()
  → agents.router.classify(text)         [LLM call #1: domain classification]
  → bot/handlers/<domain>.handle()
  → agents/<domain>.handle()
  → agent-internal LLM call(s)            [LLM call #2..N: sub-classify / parse]
  → deterministic DB/API code
  → formatted string reply
```

Every domain re-implements its own mini router (`_ROUTER_SYSTEM` in `gym.py`,
`meal.py`, `calendar.py`), its own confirmation state machine
(`services/state.py`), and its own ad-hoc "is this a follow-up" heuristics
(`agents/router.py`'s `_last_domain` fallback). Conversation history
(`services/memory.py`) is only passed to the calendar agent and the general
fallback chat — everywhere else the model sees a single message in isolation.

### 1.2 Target pattern

```
Telegram message
  → main.route_message()
  → build ambient context block (§3.3)     [no LLM call — DB reads only]
  → load last-N history (§3.1)
  → services.openrouter.complete(
        messages=[ambient context, history..., user message],
        system=<single combined system prompt, §3.4>,
        tools=<full tool catalog, §2>,
    )
  → tool-call loop (§4.1): model calls 0..N tools, each tool returns
    structured data, fed back as role:"tool" messages
  → model composes final natural-language reply
  → reply sent to Telegram, (user msg, reply) appended to memory
```

One LLM call per turn (plus however many tool-calls the model chooses to
make within that single `complete()` invocation — those don't count as
separate "turns"). Domain classification, sub-parsing, and confirmation
state machines are replaced by: the model's own tool selection, structured
tool returns, and conversation history.

### 1.3 What stays exactly the same

- SQLite schema and all of `storage/models.py` — no DDL changes except the
  one optional addition flagged in §5.6.
- `services/google_calendar.py`, `services/nutrition.py`, `services/news.py`
  — called from new `tools/` wrappers instead of from `agents/`.
- `bot/scheduler.py` — scheduled jobs remain deterministic, non-LLM (§4.4).
- `data/recipes.py`, `config.py`, `utils/log_scrubber.py`.

---

## 2. Tool Catalog

41 tools across 8 domains, as actually registered in
`tools/registry.py:build_tool_registry`'s dispatch table (9 gym, 12 meal, 2
calendar, 1 news, 1 briefing, 1 reminders, 10 FPL, 3 running).
`ToolRegistry.execute` also records each successful *write* in
`registry.actions`; `main._handle_tool_calling` stores them as a system
note in conversation memory so the next turn knows what's already logged. All tools are
`async def tool_name(conn, **kwargs) -> dict`, `conn` bound once per
incoming message via `functools.partial` (see §4.3) — except
`create_reminder`, which also gets `telegram_context`/`chat_id` bound the
same way. Regenerated from the current code rather than kept as the
original migration plan — return shapes below are the real dict keys each
function returns, verified against `tools/*.py`.

### 2.1 Gym tools (`tools/gym.py`)

#### `log_exercises(exercises: list[dict], session_type: str | null = null, allow_duplicates: bool = false) -> dict`

Logs every exercise in one message as a **single atomic call** — `exercises`
is a list of `{exercise_name, sets, reps, weight_kg, warmup_kg, notes}`
items (even one exercise is a 1-item list). Replaced the original
`log_exercise` (one call per exercise) after that design proved unreliable
in practice: the model didn't always self-issue one call per exercise
mentioned, silently dropping items from multi-exercise messages.

Which of today's sessions it joins (Ollie's rule, Oct 2026): `session_type="run"`
(run-strength/prehab) joins today's run session; any gym type joins
today's non-run session, so a run and gym work on one day stay separate
while different gym types merge; `null` appends to today's latest session.
Otherwise a new session is created (type from `session_type` or the
PPL-cycle fallback). An exercise already in the session (same exercise
after aliases) isn't written again unless `allow_duplicates`: identical
items land in `skipped_duplicates`, ones with different numbers in
`needs_confirmation` (Ollie says correction or extra work) — the model had
been re-sending earlier messages' exercises, and logging corrections or the
day's plan as new rows (VM data, Sept 2026).
**Returns:** `{"logged": bool, "session_id": int|null, "session_type": str, "exercises": [{"log_id": int, "exercise": str, "sets": int, "reps": int, "weight_kg": float|null, "warmup_kg": float|null, "notes": str|null}], "skipped_duplicates": [...], "needs_confirmation": [{..., "already_logged": {...}}], "session_so_far": [{"log_id", "exercise", "sets", "reps", "weight_kg"}], "note"?: str}` or `{"error": str}` (every item validated before any write, so a malformed item writes nothing rather than partially logging).

#### `correct_exercise_log(log_id | exercise_name, date?, new_exercise_name?, sets?, reps?, weight_kg?, warmup_kg?, notes?) -> dict`

Edits one logged entry in place; only the fields given change
(`weight_kg: null` means bodyweight, distinct from "not given"). Targets by
`log_id`, or by name on `date` (default today) — several name matches return
`{"candidates": [...], "message": str}` and change nothing.
**Returns:** `{"updated": true, "date": str, "before": {...}, "after": {...}}`.

#### `delete_exercise_log(log_id | exercise_name, date?) -> dict`

Same targeting as `correct_exercise_log`. Deleting a session's last
exercise also removes the now-empty session (it would otherwise count in
the rotation); run sessions are kept since their runs live in `run_logs`.
**Returns:** `{"deleted": true, "date": str, "removed": {...}, "session_removed": bool}`.

#### `get_last_session(session_type: str) -> dict`

**Returns:** `{"found": bool, "date": str|null, "session_type": str, "exercises": [{"exercise": str, "sets": int, "reps": int, "weight_kg": float|null, "notes": str|null}]}`

#### `get_exercise_history(exercise_name: str, limit: int = 5) -> dict`

Recent logged sets for one exercise, newest first — matches across known
abbreviations (`normalize_exercise_name`, e.g. "incline db bench" ↔
"incline dumbbell bench") and the explicit `_EXERCISE_ALIAS_GROUPS` (e.g.
"DB bench" ↔ "DB bench press"), not just an exact string.
**Returns:** `{"exercise": str, "entries": [{"date": str, "sets": int, "reps": int, "weight_kg": float|null, "notes": str|null}]}`

#### `get_exercise_progression(exercise_name: str) -> dict`

Computes the next sets/reps/weight recommendation from history (the
`_PROGRESSION_CYCLE`/`_PROGRESSION_INCREMENT_KG` rule — see
`Gym-CONTEXT.md`'s Progressive Overload section). Uses the same
name-matching as `get_exercise_history`.
**Returns (found):** `{"exercise": str, "found": true, "basis": {"date": str, "weight_kg": float, "sets": int, "reps": int}, "recommended_weight_kg": float, "recommended_sets": int, "recommended_reps": int}`. **Returns (no weighted history):** `{"exercise": str, "found": false}`.

#### `get_next_session_type() -> dict`

The gym session due today. In the marathon block (Dec 2026 – Apr 2027)
it's worked out from weekly quotas, not a rolling PPL cycle: 2 upper
sessions plus that week's circuit count from `tools/running.py:_MARATHON_PLAN`
(0 in race week). Today's default comes from `GYM_WEEK` (Mon push, Tue
circuit, Wed pull, Fri circuit); if that category's quota is met it offers
the other, else `"rest"`. Push vs pull alternates from the last upper
session logged. Outside the plan: plain push/pull alternation.
**Returns:** `{"session_type": "push"|"pull"|"circuit"|"rest", "cycle_position": str|null (e.g. "circuit 1/2 this week"), "make_up": "push"|"pull"|null, "circuit"?: {"rounds": int, "notes": str, "addons": bool}}` — `make_up` names a missed upper session on a rest day (never Sunday).

#### `get_session_plan(session_type: str) -> dict`

For push/pull/legs, merges `get_exercise_progression` per exercise
in-process (the model doesn't need to chain separate calls) — each item
carries `basis: "progression"` (real weight computed) or `"static"` (no
history yet, static target). `circuit` returns this week's rounds and
notes from the marathon plan (add-ons dropped in the taper, empty in race
week); `short` returns the static plan as-is, no `basis` field. The old
`run` plan is retired — runs come from `get_training_week`.
**Returns:** `{"session_type": str, "exercises": [{"exercise": str, "sets": int, "reps": int|str, "weight_kg": float|null, "notes": str|null, "basis": "progression"|"static"}]}`

#### `get_weekly_gym_summary() -> dict`

**Returns:** `{"week_start": str, "sessions": [{"date": str, "session_type": str, "exercise_count": int}], "session_count": int}`

### 2.2 Meal & nutrition tools (`tools/meal.py`)

Robin tracks **protein (g) and total kcal only** — there is no
`carbs_g`/`fat_g` field anywhere in this schema, deliberately (see
`Mealplan-CONTEXT.md`). Every macro-total result also carries a
pre-formatted `summary_line` string (and `log_food`/`repeat_meal` an
additional turn-scoped `turn_totals` block) — the system prompt requires
copying these verbatim rather than the model re-summing figures itself,
since that hand-arithmetic was the root cause of a real "today's total"
bug.

#### `log_food(food_name: str, grams: float, meal_slot: str | null = null, allow_duplicate: bool = false) -> dict`

Writes immediately — no confirmation step (§5.1's recommendation, adopted) —
except that the same food at the same grams already in that slot today is
held, returning `{"logged": false, "possible_duplicate": true, "existing":
{...}, "message": str}`, unless `allow_duplicate` (the VM log showed whole
meals re-logged on a follow-up message; there's no timestamp column, so
"same slot, same day" is the window). Items logged earlier in the same
message don't count — the registry binds a per-turn `turn_logged_ids` set.
**Returns:** `{"logged": true, "id": int, "food_name": str, "grams": float, "protein_g": float, "kcal": float, "source": "usda"|"reference"|"user_defined"|"estimated", "meal_slot": str, "daily_totals": {...macros vs target, see get_daily_macros...}, "turn_totals": {"protein_g": float, "kcal": float, "summary_line": str}|null, "needs_input"?: true}`

#### `correct_food_log(food_name: str = "", field: "quantity_g"|"protein_g"|"kcal" = "quantity_g", new_value: float = 0, log_id: int | null = null, date: str | null = null) -> dict`

Fixes a value on an entry already logged — today by default, or `date`'s.
Targets `log_id` exactly, else matches `food_name` as a substring (empty
string = most recent). Edits one row in place; never removes a row (see
`delete_food_log` for that). A `protein_g` above the entry's own weight is
rejected (the VM log had "220g salmon" at 880g protein).
**Returns:** `{"updated": true, "date": str, "before": {...}, "after": {...}, "daily_totals": {...}}` or `{"error": str}`.

#### `delete_food_log(log_id: int | null = null, food_name: str = "", date: str | null = null) -> dict`

Removes an entry entirely — for a duplicate or mistaken log, never for
fixing a value. Today by default, or `date`'s. Prefer `log_id` (exact); if only `food_name` is given and
more than one entry matches, this returns the candidates and deletes
nothing rather than guessing.
**Returns:** `{"deleted": true, "removed": {...}, "daily_totals": {...}}` or `{"error": str, "candidates"?: [...]}`.

#### `reset_daily_food_log(date: str | null = null) -> dict`

Deletes every entry for a date (default today) — irreversible; the prompt
requires confirming with Ollie first.
**Returns:** `{"reset": true, "date": str, "removed_count": int, "daily_totals": {...}}`.

#### `set_user_food_macros(food_name: str, protein_per_100g: float, kcal_per_100g: float) -> dict`

Stores a calibrated value (checked before USDA on every future lookup) and
fixes today's most recent matching entry — used after `log_food` returns
`needs_input: true`.
**Returns:** `{"stored": true, "food_key": str, "updated_log": {...}|null, "daily_totals"?: {...}}`.

#### `get_food_log(date: str) -> dict`

**Returns:** `{"date": str, "entries": [{"id": int, "description": str, "meal_slot": str, "protein_g": float, "kcal": float, "source": str}], "totals": {"protein_g": float, "kcal": float}}`

#### `repeat_meal(meal_slot: str, source_date: str | null = null) -> dict`

Re-logs a prior day's meal (default yesterday) for one slot — matches
strictly on `meal_slot`, never recency, so an intervening snack can't be
mistaken for the meal being repeated. Re-runs the nutrition lookup per
item so any calibration since then is reflected.
**Returns:** `{"logged": true, "meal_slot": str, "source_date": str, "items": [...], "daily_totals": {...}, "turn_totals": {...}|null}` or `{"error": str}`.

#### `get_daily_macros(date: str | null = null) -> dict`

**Returns:** `{"date": str, "protein_g": float, "kcal": float, "protein_target": int, "kcal_target": int, "protein_remaining": float, "kcal_remaining": float, "is_weights_day": bool, "summary_line": str}`

#### `get_weekly_macro_summary() -> dict`

**Returns:** `{"week_start": str, "days": [{"date": str, "protein_g": float, "kcal": float, "entries": int}], "avg_protein_g": float, "avg_kcal": float, "day_count": int}`

#### `get_recipe(recipe_name: str) -> dict`

**Returns (found):** `{"found": true, "name": str, "slug": str, "category": str, "serves": int, "time_mins": int, "protein_g": int, "kcal": int|null, "ingredients": [...], "method": [...]}`. **Returns (not found):** `{"found": false, "query": str, "available_weekday_dinners": [str], "available_weekend_dinners": [str]}`.

#### `suggest_meal(meal_type: "breakfast"|"lunch"|"dinner"|"snack") -> dict`

**Returns:** `{"meal_type": str, "suggestion": str, "recipe_slug": str|null, "rotation_day": str|null}`

#### `generate_meal_plan(week_start: str | null = null) -> dict`

**Returns:** `{"week_start": str, "days": {"<weekday>": {"breakfast": str, "lunch": str, "dinner": str}}}` (also persists the plan to `meal_plans`).

#### `log_weight(weight_kg: float) -> dict`

Rejects values outside 50-250kg.
**Returns:** `{"logged": true, "date": str, "weight_kg": float, "trend_kg_per_week": float|null}` or `{"error": str}`.

#### `get_weight_trend(limit: int = 8) -> dict`

**Returns:** `{"entries": [{"date": str, "weight_kg": float}], "trend_kg_per_week": float|null, "latest_weight_kg": float|null}`

*(There is no `get_shopping_list` tool — the shopping list is generated as
part of the Friday scheduled job / `generate_meal_plan`, not a standalone
callable tool. An earlier version of this doc planned one; it was never built.)*

### 2.3 Calendar tools (`tools/calendar.py`)

#### `get_calendar_events(time_min: str, time_max: str) -> dict`

**Returns:** `{"events": [{"summary": str, "start": str, "end": str, "location": str|null, "all_day": bool, "calendar": str}]}` or `{"error": "calendar_unavailable"}`.

#### `create_calendar_event(summary: str, start: str, end: str, location: str = "", all_day: bool = false) -> dict`

Only called after Ollie confirms in his next message — propose-then-wait
per §3.2c, driven by the system prompt, no code-level state machine.
**Returns:** `{"created": true, "summary": str, "start": str, "end": str, "location": str|null, "calendar": str}` or `{"error": "calendar_unavailable"|"create_failed"}`.

### 2.4 News tool (`tools/news.py`)

#### `get_news() -> dict`

**Returns:** `{"chelsea": [...], "world": [...], "horses": {...}, "today_calendar": [{"summary": str, "start_time": str, "location": str|null}]}` — each source wrapped so one failing fetch (e.g. a dead RSS feed) doesn't fail the others.

### 2.5 Reminders (`tools/reminders.py`)

#### `create_reminder(text: str, when: str) -> dict`

The one tool bound to `telegram_context`/`chat_id` in addition to `conn`
(see §4.3) since it needs `job_queue` to schedule the callback.
**Returns:** `{"scheduled": true, "text": str, "fire_at": str}` or `{"error": "invalid_time"|"time_in_past", "detail"?: str}`.

### 2.6 Composite / briefing (`tools/briefing.py`)

#### `get_morning_briefing_data() -> dict`

Assembles calendar/gym/nutrition/news data for the morning briefing job in
one call — each source individually wrapped so a failure in one (e.g. the
racing API being rate-limited) doesn't block the rest; falls back to the
`_DEFAULT_*` constants in `tools/briefing.py` per source.

### 2.7 FPL tools (`tools/fpl.py`)

Ten tools added after this document was originally written — Fantasy
Premier League squad/team management, mini-league comparison, and
recommendations, per `FPL-CONTEXT.md`'s doctrine. Each returns a
domain-specific dict too large to usefully flatten here; read
`tools/fpl.py`'s own `TOOL_SCHEMAS` descriptions for exact shapes. Names
and purpose:

- `get_fpl_squad()` — current 15-man squad with live prices/status, each
  player's sell price (FPL's half-the-rise rule), and the bank labelled as of
  the last deadline (the public API shows nothing newer).
- `get_fpl_team()` — starting XI/bench, formation, captain/vice.
- `get_fpl_league()` — mini-league standings plus rival-relative EO,
  differentials, template holes, captains above Ollie in the league.
- `get_fpl_gw_review(gw: int)` — points breakdown for a past gameweek.
- `get_fpl_league_analysis(gw: int | null = null)` — `build_pre_deadline_facts`:
  the latest final gameweek vs the whole mini-league (league average, rank
  movement, gap to the leader and the place above split into
  captain/bench/squad causes, captain, bench, transfers' net points, league
  template holes, flagged players). The same facts open the T-24h briefing
  as their own message, with an AI summary on top only if every number in
  it appears in the facts (`bot/fpl_jobs._pre_deadline_summary`).
- `get_fpl_model_accuracy(gw: int | null = null)` — each logged xP model's mean
  absolute error and bias vs actual points for a finished gameweek, on the
  players every model predicted (also logged when a gameweek goes final).
- `get_fpl_chips()` — chip usage/availability across both halves of the season.
- `get_fpl_calendar(horizon: int = 8)` — blank/double gameweek detection ahead.
- `get_fpl_recommendation()` — the full transfer/captaincy/chip
  recommendation, validated against live data by `services/fpl_validate.py`
  before being returned (the "hallucination firewall" — see
  `FPL-CONTEXT.md` §4.1) — never fabricated by the model. Transfers are
  planned on 5-gameweek discounted xP; the captain, runner-up and margin
  use this gameweek's xP only (Oct 2026). It refuses only if the synced
  squad differs from FPL's picks, not on price moves. Planning xP is the v1
  scoring-rule model (`services/fpl_xp_v1.py`, Oct 2026: FPL's own scoring
  table from bootstrap `game_config`, per-90 xG/xA/xGC/saves/defensive
  actions, shrunk per-start bonus/cards/penalty rates), v0 where per-90
  stats are missing; both are logged. A small league-ownership tilt applies
  only in protect/chase mode.
- `fpl_acknowledge()` — marks the current gameweek's reminder ladder as
  actioned, stopping further nudges.

### 2.8 Running tools (`tools/running.py`)

Running tools plus the London Marathon 2027 plan (`Running-CONTEXT.md`;
the plan data itself is `_MARATHON_PLAN` in `tools/running.py`). Structured
run data (distance/duration/pace) lives in the `run_logs` table, separate
from `exercise_sets` — `sets`/`reps` there are `INTEGER` and don't fit a
run. Circuits and other gym work go through `log_exercises`.

#### `log_run(run_type: str, distance_km: float | null = null, duration_min: float | null = null, perceived_effort: int | null = null, notes: str | null = null) -> dict`

Logs a completed run (`run_type` one of easy/tempo/interval/long/race/
hills/marathon_pace) to `run_logs`, computing `avg_pace_sec_per_km` when
both distance and duration are given. Also finds-or-creates today's
`gym_sessions` row with `session_type="run"` — never joining a gym session
logged the same day (they stay separate, Oct 2026). Run rows count as a
training day for calorie targets but don't use up a gym quota.

#### `get_recent_runs(run_type: str | null = null, limit: int = 10) -> dict`

Recent logged runs, newest first, optionally filtered by `run_type`.

#### `get_weekly_running_summary() -> dict`

This week's (Monday-based) logged runs — total distance, count per
`run_type`. Mirrors `get_weekly_gym_summary`.

#### `get_training_week(week_offset: int = 0) -> dict`

The marathon-plan week containing today (Europe/London) plus
`week_offset` weeks, merged with what's been logged. Outside the 20 weeks
(7 Dec 2026 – 25 Apr 2027) returns `{"in_plan": false, "date", "plan_starts", "race_date"}`.
**Returns (in plan):** `{"in_plan": true, "week": int, "of_weeks": 20, "week_start": str, "week_end": str, "lighter_week": bool, "race_date": str, "days": [{"date", "day", "run": {"km", "session"}|null, "gym": str, "logged_runs": [...], "logged_gym": [str]}], "planned_km": float|null, "logged_km": float, "circuits": {"prescribed", "rounds", "notes", "addon", "logged"}, "upper": {"prescribed": 2, "logged"}, "long_run": {"planned_km", "recommended_km", "reason"}, "target_pace": {"pace", "goal"}, "paces": {...}, "rules": [str]}`.
`long_run.recommended_km` applies the missed-long-run rule: if the most
recent build week's long run (lighter/race weeks never count; "done" = any
run that week ≥90% of the planned km) wasn't logged, repeat the last
completed one rather than jumping ahead — except from week 18 (5 Apr),
when the taper always follows the plan. Session text says "TP"; the pace
is in `target_pace` only, so resetting it after the half is one edit.

---

## 3. Context System

### 3.1 Conversation history (last-N)

- **Current:** `services/memory.py`, `maxlen=6` (3 user/assistant pairs), in-memory only, passed to the LLM in 2 of 6 code paths (calendar agent, general fallback).
- **Proposed:** bump to **`maxlen=10`** (5 pairs), passed on **every** `complete()` call (the whole point of the redesign — see §1.2).
- **What gets stored:** only the user-facing turns — the incoming user message and the model's *final* natural-language reply. Intermediate `tool_calls` / `role:"tool"` messages from the tool-call loop (§4.1) are **not** persisted to `services/memory` — they're regenerated fresh each turn from the ambient context block (§3.3) and a new tool-call loop. Rationale: tool results can go stale fast (macro totals, calendar events) and persisting them risks the model citing outdated numbers from 5 messages ago instead of calling the tool again.
- **Why 10, not 6 or 20:** multi-step flows (logging several exercises, a meal correction following a log, a calendar proposal + confirmation) typically span 2-4 user/assistant pairs. 5 pairs comfortably covers "propose → confirm" plus a couple of follow-ups without ballooning the prompt — each pair is now also slightly heavier (the assistant's reply may reference tool results inline). Revisit if prompt size becomes a problem with a smaller model's context window.

### 3.2 Session detection ("is this a continuation?")

Today this is handled by three separate, partial mechanisms: `services/state.py` (explicit pending-confirmation state machines for food logs, gym session offers, and calendar event creation) and `agents/router.py`'s per-user `_last_domain` fallback for short follow-ups. All three go away. Replacements:

**(a) Conversation history does most of the work.** With the model seeing the last 5 exchanges on every call, "yes", "log it", "actually make it 300g" are interpretable in context without any router/state machinery — the model has the full prior exchange in front of it.

**(b) Ambient context surfaces "is there an open gym session today?"** (§3.3) so the model knows whether `log_exercise` should append to today's session or start a new one.

**(c) Confirmation flows become propose-then-wait, governed by the system prompt.** For `create_calendar_event` (and any other action worth double-checking), the system prompt instructs the model to state the proposed action in plain language and wait for an affirmative reply before calling the tool — exactly the "yes/no" pattern that exists today, but driven by conversation history instead of `services/state.py`. No code-level state machine is needed because the proposal *is* the model's previous message, sitting right there in history.

**(d) Gym "open session" heuristic — no schema change required.** `log_exercise`'s implementation queries `storage/models.get_recent_sessions` for a `gym_session` row dated today; if one exists, append the new `exercise_set` to it (inferring `session_type` from that row if the model didn't specify one); if not, create a new session row, using `session_type` from the tool argument or falling back to `get_next_session_type()`. This mirrors the *effect* of today's `_log_workout`, which already groups same-day logs into one session — just decomposed into per-exercise calls. A `status` column (open/closed) was considered but isn't needed: "today's session" is an unambiguous enough proxy, and is simpler (§5.6 notes this as the one schema change considered and rejected by default).

### 3.3 Ambient structured context block

A block of **structured, always-current** data, rebuilt from the DB on every incoming message (no caching across messages — cheap, all local SQLite reads) and injected as a separate message (not part of conversation history, so it never goes stale *within* history — each turn gets a fresh one). Contents:

```json
{
  "today": "2026-06-14",
  "day_name": "Sunday",
  "current_time": "14:32",
  "daily_macros": {"calories": 1820, "protein_g": 142, "target_calories": 2950, "target_protein_g": 230},
  "last_workout": {"date": "2026-06-12", "session_type": "pull"},
  "open_session_today": null,
  "latest_weight_kg": 81.4
}
```

- `daily_macros` → `get_daily_macros(today)` data, so "how much protein have I got left" often needs **zero** tool calls.
- `last_workout` / `open_session_today` → support §3.2(d) without a tool round-trip.
- `latest_weight_kg` → small, cheap, frequently relevant to meal/training questions.
- Calendar events and news are **not** included here — they require external API calls (Google Calendar, RSS/racing feeds), which aren't "cheap local reads" and would slow down *every* message even when irrelevant. These stay tool calls (`get_calendar_events`, `get_news`).

### 3.4 System prompt shape (summary)

```
[Persona — "You are Robin..." tone, from today's _GENERAL_SYSTEM]
[Profile & constants — protein/kcal targets, progression rule, 5k goal, dinner policy]
[Date-math rules — for calendar/reminder/history date resolution, from _QUERY_SYSTEM/_CREATE_SYSTEM/_REMINDER_SYSTEM]
[Confirmation rule — propose-then-wait for create_calendar_event, §3.2c]
[Session-continuation rule — use open_session_today / last_workout from ambient context, §3.2d]
[News-summarisation rules — from _CHELSEA_SYSTEM/_WORLD_SYSTEM]
---
[Ambient context block — §3.3, regenerated per message, as a system or tool-role message]
[Last 10 history messages — §3.1]
[Current user message]
```

Tool definitions themselves (§2, 41 tools) are passed via the API's native
`tools=[...]` parameter, not inlined into the prompt text — this is what
lets the model do structured argument-extraction natively instead of via
`_extract_json` + a hand-rolled JSON schema in prose.

---

## 4. Tool Execution Model

### 4.1 The tool-call loop

`services/openrouter.py:complete()` gains a loop. New signature:

```python
async def complete(
    messages: list[dict],
    system: str = "",
    history: list[dict] | None = None,
    tools: list[dict] | None = None,
    tool_executor: Callable[[str, dict], Awaitable[dict]] | None = None,
    max_attempts: int = 3,
    max_tool_iterations: int = 5,
) -> str:
```

`tools=None` (the default) preserves exactly today's behaviour — every
existing call site (`agents/router.py`, the per-domain agents during
migration, `_set_reminder`, `_general_response`) keeps working unchanged.
This is what makes the migration incremental (§7).

When `tools` is supplied:

```
full_messages = [system] + history + messages
loop up to max_tool_iterations times:
    response = chat.completions.create(model=..., messages=full_messages, tools=tools)
    msg = response.choices[0].message
    if msg.tool_calls:
        full_messages.append(msg)  # assistant turn with tool_calls
        for call in msg.tool_calls:
            args = json.loads(call.function.arguments)
            result = await tool_executor(call.function.name, args)
            full_messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result),
            })
        continue  # let the model see tool results and respond/call again
    return msg.content  # plain text — done
# max_tool_iterations exceeded
logger.warning("Tool loop exceeded %d iterations", max_tool_iterations)
return msg.content or "Sorry, I got stuck working on that — try rephrasing."
```

`max_tool_iterations=5` is a safety cap against runaway loops (a tool that
always errors and a model that keeps retrying it). 5 covers realistic
multi-tool turns (e.g. log 3 exercises + get_weekly_gym_summary +
final reply = 4 round trips) with headroom.

### 4.2 Tool error convention

Every tool function returns `{"error": "<human-readable message>"}` on
failure instead of raising — e.g. `get_recipe("nonexistent")` returns
`{"found": false}` (a non-error "not found"), while a USDA API timeout in
`log_food` returns `{"error": "nutrition lookup failed, try again"}`. The
model sees this in the `role:"tool"` message and can explain the problem to
Ollie or try a fallback, rather than the whole turn crashing.

The dispatch wrapper in `tool_executor` additionally catches *any*
unexpected exception from a tool implementation and converts it to
`{"error": str(exc)}` — one buggy tool can't take down the whole message
handler. This mirrors the existing per-handler `try/except` blocks in
`agents/*.py`, just centralised in one place.

### 4.3 Tool registry & per-request wiring

A new `tools/` package, one module per domain (`tools/gym.py`,
`tools/meal.py`, `tools/calendar.py`, `tools/news.py`,
`tools/reminders.py`, `tools/briefing.py`), each exporting:

- the async tool implementations (`(conn, **kwargs) -> dict`, except
  `create_reminder`, §2.5), and
- a `TOOL_SCHEMAS: list[dict]` — OpenAI-format function-calling schemas
  (name, description, JSON-schema parameters) for registration.

`main.py:route_message()` becomes roughly:

```python
conn = get_connection()
try:
    context_block = build_ambient_context(conn)        # §3.3
    history = memory.get(user_id)                       # §3.1, maxlen=10
    registry = build_tool_registry(conn, context, chat_id)  # binds create_reminder
    reply = await complete(
        messages=[context_block, {"role": "user", "content": text}],
        system=SYSTEM_PROMPT,                            # §3.4
        history=history,
        tools=registry.schemas,
        tool_executor=registry.execute,
    )
finally:
    conn.close()
memory.add(user_id, "user", text)
memory.add(user_id, "assistant", reply)
await update.message.reply_text(reply)
```

`build_tool_registry` is the one place that knows about the `create_reminder`
special case (§2.5) — it closes over `context` (for `job_queue`) and
`chat_id`, while every other tool just gets `conn`.

### 4.4 Scheduled jobs & `get_morning_briefing_data()`

Two options for how `bot/scheduler.py:_morning_briefing` consumes the new
`get_morning_briefing_data()` tool:

- **Option A — stay fully deterministic (no LLM call).** The job calls
  `get_morning_briefing_data()` directly and formats the message with the
  same `"\n".join(sections)` logic it uses today. Zero behaviour change,
  zero new failure modes on a time-critical 07:45 job, easiest to test.
- **Option B — one composition LLM call.** The job calls
  `get_morning_briefing_data()`, then makes a single *no-tools* `complete()`
  call with that structured data + a "write today's briefing" system prompt,
  for more natural/varied phrasing day to day.

**Recommendation: Option A.** The morning briefing's value is being
reliable and scannable at 07:45 every day; LLM composition adds latency,
cost, and a new way for the job to fail (API outage = no briefing) for a
purely cosmetic upgrade. `get_morning_briefing_data()` is still useful
on-demand (Ollie asks "give me my briefing" mid-morning), where it goes
through the normal tool-calling loop and gets composed naturally anyway.
Revisit Option B later if the static format becomes a genuine complaint.

The other six scheduled jobs (`_midmorning_checkin`, `_lunch_prompt`,
`_evening_dinner_prompt`, `_end_of_day_summary`, `_friday_meal_plan`,
`_sunday_batch_cook`) are unaffected by the redesign — none call the LLM
today and none need to. As a pure internal-consistency refactor (not
required, can be deferred past §7's migration), they could call the new
`tools/meal.py` / `tools/gym.py` functions instead of `agents/meal.py` /
`agents/gym.py` helpers once those exist, since the underlying logic moves
there anyway.

---

## 5. Decisions for Your Review

These are the judgment calls made while drafting the catalog above. Flagging
each explicitly per your instruction — none of these are implemented yet.

### 5.1 `log_food`: immediate write vs. staged confirmation

**Today:** `agents/meal.py` stages a parsed food log via `services/state.py`
and waits for "yes" before writing — except for an "auto-confirmed" path
(per the recent "Show per-item breakdown in auto-confirmed food logs"
commit), which already writes immediately and just *shows* the breakdown.

**Proposed:** `log_food` always writes immediately and returns the computed
macros; the model relays them ("Logged 150g chicken breast — 247 kcal /
46g protein"). A misparse (wrong food or grams) is fixed with
`correct_food_log` after the fact.

**Tradeoff:** removes a confirmation round-trip, but a misparse becomes a
follow-up correction instead of a pre-write catch. Given the auto-confirm
path already exists and corrections are common/cheap, **I'd recommend
immediate-write** — it's also simpler (no `services/state.py` dependency at
all, §6). Flagging because it's a visible UX change either way.

### 5.2 "Repeat yesterday's meal": exact copy vs. re-derived

**Today:** `_repeat_yesterday_meal` presumably re-logs yesterday's
food/grams.

**Composition approach (as designed above):** `get_food_log(yesterday)` →
`log_food(food_name, grams)` for each entry. This re-runs
`lookup_macros`, which could return slightly different values than what was
logged yesterday (USDA data drift, or fallback-vs-API differences).

**Alternative:** a dedicated `repeat_meal(date, meal_slot)` tool that copies
`food_log` rows verbatim — including the *already-computed* macro values —
guaranteeing exact parity with today's behaviour. This would be a 22nd tool.

**My take:** USDA macro values for the same food/gram amount essentially
never change day-to-day, so composition's drift risk is theoretical. I'd
skip the dedicated tool unless you've seen this drift matter in practice —
but it's a cheap addition if you want exact parity guaranteed.

### 5.3 `create_calendar_event` all-day support — required code change

`services/google_calendar.py:create_event` currently only builds
`{"dateTime": ..., "timeZone": "Europe/London"}`. Supporting `all_day=true`
needs a small additive branch: when `all_day`, build
`{"start": {"date": "YYYY-MM-DD"}, "end": {"date": "YYYY-MM-DD"}}` (no
`dateTime`/`timeZone`). This is the **one place** the tool catalog needs new
capability beyond wrapping what exists — small, but worth flagging since
it's not "purely" a restructure.

### 5.4 Does `config.OPENROUTER_MODEL` support tool calling?

Default is `"openrouter/free"`. Many free-tier OpenRouter models don't
reliably support OpenAI-style `tools`/`tool_choice` (some silently ignore
`tools`, some hallucinate malformed `tool_calls`). **Before implementation,
this needs checking** against whatever model is actually configured in
`.env` — may need to pin a tool-calling-capable model (e.g. a Claude or
GPT-4o-mini variant via OpenRouter) for this code path specifically, even if
other paths keep using the free model. This is the single highest-risk
unknown in this whole plan — worth resolving first, since it determines
whether the tool-call loop (§4.1) is viable at all on the current model.

### 5.5 Scheduled jobs: deterministic vs. LLM composition

Covered in §4.4 — recommendation is to keep all 7 scheduled jobs fully
deterministic (Option A), at least initially.

### 5.6 Gym session grouping: heuristic vs. schema change

Covered in §3.2(d). Recommendation is the "today's `gym_session` row, if any"
heuristic — no DDL change. A `status` (open/closed) column was considered
(e.g. to let "I'm done for today" explicitly close a session) but adds a
migration and a new failure mode (forgetting to close → tomorrow's first set
appends to yesterday's "open" session under the date heuristic anyway, so
the heuristic is actually *more* robust here, not less). Not recommending
this column.

---

## 6. What Becomes Obsolete / What's Reused

### Removed entirely

- `agents/router.py` — `classify`, `get_last_domain`, `set_last_domain`,
  `_SYSTEM`. The model does intent routing itself via tool selection.
- `services/state.py` — all pending-confirmation state machines, replaced
  by conversation-history-driven propose-then-wait (§3.2c).
- The per-domain `_ROUTER_SYSTEM` / sub-parser prompts in `agents/gym.py`,
  `agents/meal.py`, `agents/calendar.py` (`_QUERY_SYSTEM`, `_CREATE_SYSTEM`,
  `_LOG_PARSER_SYSTEM`, `_FOOD_PARSER_SYSTEM`, `_CORRECT_PARSER_SYSTEM`,
  `_RECIPE_EXTRACT_SYSTEM`, `_WEIGHT_EXTRACT_SYSTEM`) — their *logic*
  (date math, target rules, etc.) gets folded into the single system prompt
  (§3.4) or into tool implementations directly.
- `agents/news.py:handle` — its two summarisation LLM calls (`_CHELSEA_SYSTEM`,
  `_WORLD_SYSTEM`) are dropped; `get_news()` returns raw items (§2.4).
- `bot/handlers/*.py` (`calendar.py`, `gym.py`, `meal.py`, `news.py`) — the
  `/calendar`, `/gym`, `/meal`, `/news` command handlers collapse into
  `route_message`, which now handles everything uniformly (a `/gym` command
  can just feed the literal text "gym" into the same pipeline).
- `main.py:_set_reminder` — logic moves into `tools/reminders.py:create_reminder`.

### Reused as-is

- `storage/db.py`, `storage/models.py` — unchanged, called from `tools/`
  instead of `agents/`.
- `services/nutrition.py`, `services/news.py` — unchanged.
- `services/google_calendar.py` — unchanged except the `all_day` addition
  to `create_event` (§5.3).
- `data/recipes.py`, `config.py`, `utils/log_scrubber.py` — unchanged.
- `bot/scheduler.py` — unchanged structure (§4.4); optionally repoints
  helper calls from `agents/*` to `tools/*` later.

### Restructured

- `services/memory.py` — same module, `maxlen` 6 → 10 (§3.1).
- `services/openrouter.py` — `complete()` gains `tools`/`tool_executor`/loop
  (§4.1), backward-compatible (`tools=None` ⇒ today's behaviour).
- `main.py` — `route_message` rewritten per §4.3; `main()`'s handler
  registration shrinks (no more per-domain command handlers, see above).

### New (as actually built — see §2 for the current, real catalog)

- `tools/gym.py`, `tools/meal.py`, `tools/calendar.py`, `tools/news.py`,
  `tools/reminders.py`, `tools/briefing.py`, and `tools/fpl.py` (added later,
  postdates this doc) — 32 tool implementations + `TOOL_SCHEMAS`.
- `tools/registry.py` — aggregates schemas + dispatch, builds the
  per-request `tool_executor` (binds `create_reminder`'s `context`/`chat_id`,
  and a per-message `turn_totals` accumulator into `log_food`/`repeat_meal`).
- `tools/context.py` — the ambient context block builder (§3.3), as predicted.
- The single combined system prompt (§3.4) lives inline in `main.py` as
  `_ROBIN_SYSTEM` — there is no separate `tools/prompts.py` file.

---

## 7. Suggested Migration Order

1. **Extend `services/openrouter.complete()`** with the tool-call loop
   (§4.1-4.2). Purely additive — `tools=None` keeps every existing call site
   working unchanged. Can be merged and deployed with zero behaviour change.
2. **Resolve §5.4** (model tool-calling support) — spike this first, since
   it gates everything else.
3. **Build `tools/` one domain at a time**, each tool testable standalone
   against the current DB/services before any prompt wiring.
4. **Build the ambient context block (§3.3)** and bump `services/memory`
   to `maxlen=10`.
5. **Wire `route_message` to the new loop for one domain first** (suggest
   gym — smallest catalog, no confirmation flows), with `agents/router.py`
   still handling everything else as a fallback during transition.
6. **Cut over remaining domains** (meal, calendar, news, reminders),
   validating propose-then-wait (§3.2c) carefully for calendar.
7. **Remove** `agents/router.py`, `services/state.py`, `bot/handlers/*.py`,
   and the old `agents/*.py` `handle()`/prompt constants.
8. *(Optional, deferred)* repoint `bot/scheduler.py` helpers from `agents/*`
   to `tools/*` for consistency — no behaviour change.

