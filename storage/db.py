"""SQLite connection management and schema initialisation. Call init_db() once at startup."""

import sqlite3
from pathlib import Path

from storage.models import (
    ACKNOWLEDGEMENTS_DDL,
    ELITE_ENTRIES_DDL,
    ELITE_PICKS_DDL,
    EXERCISE_SET_DDL,
    EXTERNAL_PROJECTION_DDL,
    FOOD_LOG_DDL,
    GAMEWEEK_DDL,
    GAMEWEEK_SHAPE_DDL,
    GYM_SESSION_DDL,
    MEAL_PLAN_DDL,
    MY_HISTORY_DDL,
    MY_PICKS_DDL,
    NOTIFICATIONS_SENT_DDL,
    PLAYER_SNAPSHOT_DDL,
    PREFERENCE_DDL,
    RECOMMENDATION_DDL,
    RIVAL_HISTORY_DDL,
    RIVAL_PICKS_DDL,
    RIVALS_DDL,
    RUN_LOG_DDL,
    USER_FOOD_DDL,
    WEIGHT_LOG_DDL,
    XP_PREDICTION_DDL,
    migrate_food_logs,
    migrate_my_history,
)

DB_PATH = Path("assistant.db")


def get_connection() -> sqlite3.Connection:
    """Open (or reuse) the SQLite file and return a connection.

    row_factory=sqlite3.Row means every fetched row supports both dict-style
    (row["column"]) and index-style access. PRAGMA foreign_keys enforces the
    session_id FK in exercise_sets at the database level.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Create all tables if they don't already exist. Safe to call every startup."""
    conn = get_connection()
    conn.execute(GYM_SESSION_DDL)
    conn.execute(EXERCISE_SET_DDL)
    conn.execute(RUN_LOG_DDL)
    conn.execute(FOOD_LOG_DDL)
    conn.execute(WEIGHT_LOG_DDL)
    conn.execute(MEAL_PLAN_DDL)
    conn.execute(USER_FOOD_DDL)
    conn.execute(GAMEWEEK_DDL)
    conn.execute(MY_PICKS_DDL)
    conn.execute(MY_HISTORY_DDL)
    conn.execute(PLAYER_SNAPSHOT_DDL)
    conn.execute(NOTIFICATIONS_SENT_DDL)
    conn.execute(ACKNOWLEDGEMENTS_DDL)
    conn.execute(XP_PREDICTION_DDL)
    conn.execute(PREFERENCE_DDL)
    conn.execute(GAMEWEEK_SHAPE_DDL)
    conn.execute(RIVALS_DDL)
    conn.execute(RIVAL_PICKS_DDL)
    conn.execute(RIVAL_HISTORY_DDL)
    conn.execute(ELITE_ENTRIES_DDL)
    conn.execute(ELITE_PICKS_DDL)
    conn.execute(EXTERNAL_PROJECTION_DDL)
    conn.execute(RECOMMENDATION_DDL)
    conn.commit()
    migrate_food_logs(conn)
    migrate_my_history(conn)
    conn.close()
