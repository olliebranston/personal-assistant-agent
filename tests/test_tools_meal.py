"""Tests for the meal/nutrition tools (tools/meal.py) — TOOL_CALLING_DESIGN.md §2.2."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import pytest

from storage.models import (
    EXERCISE_SET_DDL,
    FOOD_LOG_DDL,
    GYM_SESSION_DDL,
    MEAL_PLAN_DDL,
    USER_FOOD_DDL,
    WEIGHT_LOG_DDL,
    get_food_logs_for_date,
    log_weight as db_log_weight,
)
from tools.meal import (
    correct_food_log,
    delete_food_log,
    get_daily_macros,
    get_food_log,
    get_weight_trend,
    log_food,
    log_weight,
    repeat_meal,
    reset_daily_food_log,
    set_user_food_macros,
)


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(GYM_SESSION_DDL)
    conn.execute(EXERCISE_SET_DDL)
    conn.execute(FOOD_LOG_DDL)
    conn.execute(WEIGHT_LOG_DDL)
    conn.execute(MEAL_PLAN_DDL)
    conn.execute(USER_FOOD_DDL)
    conn.commit()
    return conn


async def _fake_lookup_macros(query: str, quantity_g: float) -> dict:
    """Stand-in for services.nutrition.lookup_macros using the real fallback table,
    without making a network call to USDA."""
    from services.nutrition import _fallback_lookup

    fallback = _fallback_lookup(query)
    if fallback:
        protein_per_100g, kcal_per_100g = fallback
        scale = quantity_g / 100.0
        return {
            "description": query,
            "quantity_g": quantity_g,
            "protein_g": round(protein_per_100g * scale, 1),
            "kcal": round(kcal_per_100g * scale, 0),
            "source": "reference",
        }
    return {
        "description": query,
        "quantity_g": quantity_g,
        "protein_g": 0.0,
        "kcal": 0.0,
        "source": "estimated",
    }


@pytest.fixture(autouse=True)
def _patch_lookup_macros(monkeypatch):
    monkeypatch.setattr("tools.meal.lookup_macros", _fake_lookup_macros)


# ── log_food ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_log_food_writes_immediately_and_returns_correct_macros():
    conn = _make_conn()
    today = date.today().isoformat()

    result = await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")

    assert result["logged"] is True
    assert result["protein_g"] == 20.0  # 10.0g/100g * 200g
    assert result["kcal"] == 118.0      # 59.0kcal/100g * 200g
    assert result["meal_slot"] == "breakfast"

    logs = get_food_logs_for_date(conn, today)
    assert len(logs) == 1
    assert logs[0]["description"] == "200g Greek yoghurt"
    assert logs[0]["protein_g"] == 20.0
    assert logs[0]["kcal"] == 118.0

    assert result["daily_totals"]["protein_g"] == 20.0
    assert result["daily_totals"]["kcal"] == 118.0
    assert result["daily_totals"]["protein_target"] == 230
    assert result["daily_totals"]["kcal_target"] == 2950  # rest day, no gym session today


@pytest.mark.asyncio
async def test_log_food_returns_source_field():
    conn = _make_conn()

    reference = await log_food(conn, food_name="oats", grams=80)
    assert reference["source"] == "reference"

    estimated = await log_food(conn, food_name="some completely unknown food xyz", grams=100)
    assert estimated["source"] == "estimated"
    assert estimated["protein_g"] == 0.0
    assert estimated["kcal"] == 0.0
    assert estimated["needs_input"] is True
    assert "needs_input" not in reference


# ── daily_totals.summary_line / turn_totals ─────────────────────────────────


@pytest.mark.asyncio
async def test_daily_totals_summary_line_matches_the_numbers():
    conn = _make_conn()

    result = await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")

    totals = result["daily_totals"]
    assert totals["summary_line"] == (
        f"{totals['protein_g']:.0f}g protein / {totals['kcal']:.0f} kcal "
        f"(target {totals['kcal_target']} kcal)"
    )


@pytest.mark.asyncio
async def test_log_food_turn_totals_accumulate_across_calls_sharing_one_dict():
    conn = _make_conn()
    turn_totals = {"protein_g": 0.0, "kcal": 0.0}

    first = await log_food(conn, food_name="Greek yoghurt", grams=200, turn_totals=turn_totals)
    second = await log_food(conn, food_name="oats", grams=80, turn_totals=turn_totals)

    # Regression test: the running "Today" total previously got confused with
    # a single entry's own macros — this asserts the turn accumulator is the
    # true running sum across both calls, not just the latest one.
    expected_protein = first["protein_g"] + second["protein_g"]
    expected_kcal = first["kcal"] + second["kcal"]
    assert second["turn_totals"]["protein_g"] == pytest.approx(expected_protein)
    assert second["turn_totals"]["kcal"] == pytest.approx(expected_kcal)
    assert second["turn_totals"]["summary_line"] == (
        f"{expected_protein:.0f}g protein, {expected_kcal:.0f} kcal"
    )
    # daily_totals is unaffected by turn scoping — it's the true DB sum.
    assert second["daily_totals"]["protein_g"] == pytest.approx(expected_protein)


@pytest.mark.asyncio
async def test_log_food_turn_totals_is_none_when_not_supplied():
    conn = _make_conn()

    result = await log_food(conn, food_name="oats", grams=80)

    assert result["turn_totals"] is None


# ── user_foods calibration table ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_log_food_uses_user_override_and_never_calls_lookup_macros(monkeypatch):
    from storage.models import upsert_user_food

    conn = _make_conn()
    upsert_user_food(conn, "my weird protein bar", 30.0, 200.0, "2026-06-01T00:00:00")

    async def _raise_if_called(*args, **kwargs):
        raise AssertionError("lookup_macros should not be called when a user override exists")

    monkeypatch.setattr("tools.meal.lookup_macros", _raise_if_called)

    result = await log_food(conn, food_name="my weird protein bar", grams=50)

    assert result["source"] == "user_defined"
    assert result["protein_g"] == 15.0  # 30.0g/100g * 50g
    assert result["kcal"] == 100.0      # 200.0kcal/100g * 50g


@pytest.mark.asyncio
async def test_set_user_food_macros_stores_and_fixes_todays_entry():
    conn = _make_conn()

    logged = await log_food(conn, food_name="some completely unknown food xyz", grams=100)
    assert logged["needs_input"] is True

    result = await set_user_food_macros(
        conn, food_name="some completely unknown food xyz",
        protein_per_100g=20.0, kcal_per_100g=150.0,
    )

    assert result["stored"] is True
    assert result["updated_log"]["protein_g"] == 20.0  # 20.0g/100g * 100g
    assert result["updated_log"]["kcal"] == 150.0
    assert result["daily_totals"]["protein_g"] == 20.0


@pytest.mark.asyncio
async def test_set_user_food_macros_calibration_is_used_on_next_log(monkeypatch):
    conn = _make_conn()
    await log_food(conn, food_name="some completely unknown food xyz", grams=100)
    await set_user_food_macros(
        conn, food_name="some completely unknown food xyz",
        protein_per_100g=20.0, kcal_per_100g=150.0,
    )

    async def _raise_if_called(*args, **kwargs):
        raise AssertionError("lookup_macros should not be called once calibrated")

    monkeypatch.setattr("tools.meal.lookup_macros", _raise_if_called)

    result = await log_food(conn, food_name="some completely unknown food xyz", grams=50)

    assert result["source"] == "user_defined"
    assert result["protein_g"] == 10.0  # 20.0g/100g * 50g


@pytest.mark.asyncio
async def test_set_user_food_macros_falls_back_to_parsing_legacy_row_with_null_grams():
    # Simulates a pre-migration row (grams/food_name columns NULL) — the only
    # path that still needs to parse the description string.
    conn = _make_conn()
    conn.execute(
        "INSERT INTO food_logs (date, meal_slot, description, protein_g, kcal, source) "
        "VALUES (?, 'other', '150g mystery meat', 0.0, 0.0, 'estimated')",
        (date.today().isoformat(),),
    )
    conn.commit()

    result = await set_user_food_macros(
        conn, food_name="mystery meat", protein_per_100g=20.0, kcal_per_100g=200.0,
    )

    assert result["updated_log"]["protein_g"] == 30.0  # 20.0g/100g * 150g (parsed from description)
    assert result["updated_log"]["kcal"] == 300.0


# ── correct_food_log ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_correct_food_log_updates_quantity_and_reruns_lookup():
    conn = _make_conn()
    today = date.today().isoformat()

    await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")

    result = await correct_food_log(conn, food_name="yoghurt", field="quantity_g", new_value=300)

    assert result["updated"] is True
    assert result["before"]["protein_g"] == 20.0
    assert result["before"]["kcal"] == 118.0
    assert result["after"]["protein_g"] == 30.0   # 10.0g/100g * 300g
    assert result["after"]["kcal"] == 177.0       # 59.0kcal/100g * 300g
    assert result["after"]["source"] == "reference"
    assert result["after"]["description"] == "300g Greek yoghurt"

    assert result["daily_totals"]["protein_g"] == 30.0
    assert result["daily_totals"]["kcal"] == 177.0

    logs = get_food_logs_for_date(conn, today)
    assert len(logs) == 1
    assert logs[0]["description"] == "300g Greek yoghurt"


@pytest.mark.asyncio
async def test_correct_food_log_empty_food_name_matches_most_recent():
    conn = _make_conn()

    await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")
    await log_food(conn, food_name="oats", grams=80, meal_slot="breakfast")

    result = await correct_food_log(conn, food_name="", field="quantity_g", new_value=100)

    assert result["updated"] is True
    assert result["before"]["description"] == "80g oats"
    assert result["after"]["description"] == "100g oats"
    assert result["after"]["protein_g"] == 17.0   # 17.0g/100g * 100g
    assert result["after"]["kcal"] == 389.0       # 389.0kcal/100g * 100g


# ── delete_food_log / reset_daily_food_log ──────────────────────────────────


@pytest.mark.asyncio
async def test_delete_food_log_by_id_removes_row_and_updates_totals():
    conn = _make_conn()
    today = date.today().isoformat()

    logged = await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")
    await log_food(conn, food_name="oats", grams=80, meal_slot="breakfast")

    result = await delete_food_log(conn, log_id=logged["id"])

    assert result["deleted"] is True
    assert result["removed"]["id"] == logged["id"]
    logs = get_food_logs_for_date(conn, today)
    assert len(logs) == 1
    assert logs[0]["food_name"] == "oats"
    # Only oats (80g) should remain in the total — the yoghurt row is gone.
    assert result["daily_totals"]["protein_g"] == 13.6


@pytest.mark.asyncio
async def test_delete_food_log_by_name_errors_when_ambiguous_and_deletes_nothing():
    """Regression test for the actual reported bug: a duplicate entry could
    not be reliably removed, and attempts to do so risked adding more rows
    instead. Deletion must refuse to guess among duplicates."""
    conn = _make_conn()
    today = date.today().isoformat()

    await log_food(conn, food_name="protein bar", grams=60, meal_slot="snack")
    # allow_duplicate: these tests need a duplicate already in the log, which
    # log_food's own guard would otherwise (correctly) hold back.
    await log_food(conn, food_name="protein bar", grams=60, meal_slot="snack", allow_duplicate=True)

    result = await delete_food_log(conn, food_name="protein bar")

    assert "error" in result
    assert len(result["candidates"]) == 2
    logs = get_food_logs_for_date(conn, today)
    assert len(logs) == 2  # nothing was deleted


@pytest.mark.asyncio
async def test_delete_food_log_by_id_succeeds_even_with_duplicates_present():
    conn = _make_conn()
    today = date.today().isoformat()

    first = await log_food(conn, food_name="protein bar", grams=60, meal_slot="snack")
    await log_food(conn, food_name="protein bar", grams=60, meal_slot="snack", allow_duplicate=True)

    result = await delete_food_log(conn, log_id=first["id"])

    assert result["deleted"] is True
    logs = get_food_logs_for_date(conn, today)
    assert len(logs) == 1
    assert logs[0]["id"] != first["id"]


@pytest.mark.asyncio
async def test_delete_food_log_unknown_id_returns_error():
    conn = _make_conn()
    await log_food(conn, food_name="oats", grams=80)

    result = await delete_food_log(conn, log_id=999999)

    assert "error" in result


@pytest.mark.asyncio
async def test_delete_food_log_by_name_does_not_match_mid_word_substring():
    # Found by adversarial review: a plain substring test lets a short needle
    # like "oat" match unrelated entries such as "goat cheese" mid-word.
    # Deletion is irreversible, so it must not silently remove the wrong
    # entry just because the needle happens to appear inside another word.
    conn = _make_conn()
    today = date.today().isoformat()

    await log_food(conn, food_name="goat cheese", grams=30)

    result = await delete_food_log(conn, food_name="oat")

    assert "error" in result
    logs = get_food_logs_for_date(conn, today)
    assert len(logs) == 1  # goat cheese entry untouched


@pytest.mark.asyncio
async def test_reset_daily_food_log_clears_all_and_returns_zeroed_totals():
    conn = _make_conn()
    today = date.today().isoformat()

    await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")
    await log_food(conn, food_name="oats", grams=80, meal_slot="breakfast")

    result = await reset_daily_food_log(conn)

    assert result["reset"] is True
    assert result["removed_count"] == 2
    assert result["daily_totals"]["protein_g"] == 0.0
    assert result["daily_totals"]["kcal"] == 0.0
    assert get_food_logs_for_date(conn, today) == []


# ── get_food_log ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_food_log_returns_all_entries_for_date_with_totals():
    conn = _make_conn()
    today = date.today().isoformat()

    await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")
    await log_food(conn, food_name="oats", grams=80, meal_slot="breakfast")

    result = await get_food_log(conn, date=today)

    assert result["date"] == today
    assert len(result["entries"]) == 2
    descriptions = {e["description"] for e in result["entries"]}
    assert descriptions == {"200g Greek yoghurt", "80g oats"}

    assert result["totals"]["protein_g"] == 20.0 + 13.6   # 17.0g/100g * 80g = 13.6
    assert result["totals"]["kcal"] == 118.0 + 311.0      # 389.0kcal/100g * 80g = 311.2 -> 311.0


# ── repeat_meal ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_repeat_meal_targets_correct_slot_not_an_intervening_snack():
    """Log breakfast, then an unplanned snack, then lunch (in that order) —
    'same lunch' the next day must reuse the lunch entry, not the snack that
    was logged after it. Regression test: meal_slot must be matched
    explicitly, never inferred positionally/by recency."""
    conn = _make_conn()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    today = date.today().isoformat()

    await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")
    await log_food(conn, food_name="protein bar", grams=60, meal_slot="snack")
    await log_food(conn, food_name="oats", grams=80, meal_slot="lunch")

    # Move all three of "today's" entries back to yesterday so repeat_meal
    # (which defaults to copying from yesterday) has something to find.
    conn.execute("UPDATE food_logs SET date = ? WHERE date = ?", (yesterday, today))
    conn.commit()

    result = await repeat_meal(conn, meal_slot="lunch")

    assert result["logged"] is True
    assert result["meal_slot"] == "lunch"
    assert len(result["items"]) == 1
    assert result["items"][0]["food_name"] == "oats"

    todays_logs = get_food_logs_for_date(conn, today)
    assert len(todays_logs) == 1
    assert todays_logs[0]["meal_slot"] == "lunch"
    assert todays_logs[0]["description"] == "80g oats"
    assert todays_logs[0]["protein_g"] != 60  # not the protein bar's macros


@pytest.mark.asyncio
async def test_repeat_meal_no_matching_slot_returns_error():
    conn = _make_conn()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    today = date.today().isoformat()

    await log_food(conn, food_name="Greek yoghurt", grams=200, meal_slot="breakfast")
    conn.execute("UPDATE food_logs SET date = ? WHERE date = ?", (yesterday, today))
    conn.commit()

    result = await repeat_meal(conn, meal_slot="lunch")

    assert "error" in result
    assert get_food_logs_for_date(conn, today) == []


@pytest.mark.asyncio
async def test_repeat_meal_recalculates_macros_from_current_calibration():
    conn = _make_conn()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    conn.execute(
        "INSERT INTO food_logs (date, meal_slot, description, protein_g, kcal, "
        "source, grams, food_name) VALUES (?, 'dinner', '150g mystery meat', 0.0, 0.0, "
        "'estimated', 150, 'mystery meat')",
        (yesterday,),
    )
    conn.commit()

    from storage.models import upsert_user_food
    upsert_user_food(conn, "mystery meat", 20.0, 200.0, "2026-06-01T00:00:00")

    result = await repeat_meal(conn, meal_slot="dinner")

    assert result["logged"] is True
    assert result["items"][0]["protein_g"] == 30.0  # 20.0g/100g * 150g, from calibration
    assert result["items"][0]["source"] == "user_defined"


# ── get_daily_macros ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_daily_macros_returns_correct_targets():
    conn = _make_conn()

    result = await get_daily_macros(conn)

    assert result["protein_target"] == 230
    assert result["kcal_target"] == 2950  # rest day, no gym session today
    assert result["is_weights_day"] is False
    assert result["protein_g"] == 0.0
    assert result["kcal"] == 0.0


@pytest.mark.asyncio
async def test_get_daily_macros_treats_a_run_day_as_a_training_day():
    # Runs are most of the marathon block's training load — a run day gets
    # the elevated "weights" calorie target, not the rest-day one.
    conn = _make_conn()
    from storage.models import GymSession, insert_session
    insert_session(conn, GymSession(date=date.today().isoformat(), session_type="run"))

    result = await get_daily_macros(conn)

    assert result["kcal_target"] == 3300
    assert result["is_weights_day"] is True


@pytest.mark.asyncio
async def test_get_daily_macros_treats_a_circuit_day_as_a_training_day():
    conn = _make_conn()
    from storage.models import GymSession, insert_session
    insert_session(conn, GymSession(date=date.today().isoformat(), session_type="circuit"))

    result = await get_daily_macros(conn)

    assert result["kcal_target"] == 3300
    assert result["is_weights_day"] is True


# ── log_weight ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_log_weight_rejects_values_outside_range():
    conn = _make_conn()

    too_light = await log_weight(conn, weight_kg=30)
    assert "error" in too_light

    too_heavy = await log_weight(conn, weight_kg=300)
    assert "error" in too_heavy

    ok = await log_weight(conn, weight_kg=104.2)
    assert ok["logged"] is True
    assert ok["weight_kg"] == 104.2


# ── get_weight_trend ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_weight_trend_returns_entries_newest_first():
    conn = _make_conn()
    today = date.today()

    db_log_weight(conn, (today - timedelta(days=14)).isoformat(), 100.0)
    db_log_weight(conn, (today - timedelta(days=7)).isoformat(), 102.0)
    db_log_weight(conn, today.isoformat(), 104.0)

    result = await get_weight_trend(conn)

    assert [e["date"] for e in result["entries"]] == [
        today.isoformat(),
        (today - timedelta(days=7)).isoformat(),
        (today - timedelta(days=14)).isoformat(),
    ]
    assert result["latest_weight_kg"] == 104.0
    assert result["trend_kg_per_week"] == 2.0


# ── Duplicate guard + wider edits (22 Oct 2026 audit) ───────────────────────
# VM data: whole meals were logged again on a follow-up message (14 Sept
# breakfast twice; 1 Sept lunch three times), and edits only reached today.


@pytest.mark.asyncio
async def test_log_food_holds_the_same_food_already_logged_in_that_slot_today():
    conn = _make_conn()
    today = date.today().isoformat()
    first = await log_food(conn, food_name="eggs", grams=150, meal_slot="breakfast")

    again = await log_food(conn, food_name="eggs", grams=150, meal_slot="breakfast")

    assert again["logged"] is False
    assert again["possible_duplicate"] is True
    assert again["existing"]["id"] == first["id"]
    assert len(get_food_logs_for_date(conn, today)) == 1


@pytest.mark.asyncio
async def test_log_food_same_food_twice_within_one_message_is_allowed():
    # One message can legitimately mention the same item twice; the guard is
    # for re-logging on a *later* message.
    conn = _make_conn()
    turn_ids: set[int] = set()
    await log_food(conn, food_name="oats", grams=100, meal_slot="breakfast", turn_logged_ids=turn_ids)

    second = await log_food(conn, food_name="oats", grams=100, meal_slot="breakfast", turn_logged_ids=turn_ids)

    assert second["logged"] is True


@pytest.mark.asyncio
async def test_log_food_allow_duplicate_logs_a_confirmed_repeat():
    conn = _make_conn()
    await log_food(conn, food_name="whey protein", grams=30, meal_slot="shake")

    again = await log_food(conn, food_name="whey protein", grams=30, meal_slot="shake", allow_duplicate=True)

    assert again["logged"] is True


@pytest.mark.asyncio
async def test_log_food_same_food_in_a_different_slot_is_not_a_duplicate():
    conn = _make_conn()
    await log_food(conn, food_name="eggs", grams=150, meal_slot="breakfast")

    lunch = await log_food(conn, food_name="eggs", grams=150, meal_slot="lunch")

    assert lunch["logged"] is True


@pytest.mark.asyncio
async def test_correct_food_log_by_id_on_an_earlier_date_and_kcal_field():
    conn = _make_conn()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    conn.execute(
        "INSERT INTO food_logs (date, meal_slot, description, protein_g, kcal, source, grams, food_name) "
        "VALUES (?, 'dinner', '200g salmon', 40.0, 400.0, 'usda', 200, 'salmon')",
        (yesterday,),
    )
    conn.commit()
    log_id = get_food_logs_for_date(conn, yesterday)[0]["id"]

    result = await correct_food_log(conn, log_id=log_id, field="kcal", new_value=416, date=yesterday)

    assert result["updated"] is True
    assert result["after"]["kcal"] == 416.0
    assert get_food_logs_for_date(conn, yesterday)[0]["kcal"] == 416.0


@pytest.mark.asyncio
async def test_correct_food_log_rejects_more_protein_than_the_food_weighs():
    # VM: "220g salmon" ended up at 880g protein.
    conn = _make_conn()
    logged = await log_food(conn, food_name="salmon", grams=220, meal_slot="dinner")

    result = await correct_food_log(conn, log_id=logged["id"], field="protein_g", new_value=880)

    assert "error" in result
    assert get_food_logs_for_date(conn, date.today().isoformat())[0]["protein_g"] != 880


@pytest.mark.asyncio
async def test_delete_food_log_on_an_earlier_date():
    conn = _make_conn()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    for _ in range(2):
        conn.execute(
            "INSERT INTO food_logs (date, meal_slot, description, protein_g, kcal, source, grams, food_name) "
            "VALUES (?, 'breakfast', '150g eggs', 18.0, 210.0, 'reference', 150, 'eggs')",
            (yesterday,),
        )
    conn.commit()
    dup_id = get_food_logs_for_date(conn, yesterday)[1]["id"]

    result = await delete_food_log(conn, log_id=dup_id, date=yesterday)

    assert result["deleted"] is True
    assert len(get_food_logs_for_date(conn, yesterday)) == 1
