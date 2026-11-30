"""SQLite persistence layer for tide data, moorings, observations, and calendar events."""

import sqlite3
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import contextmanager
from typing import Optional

from app.config import DB_PATH, ensure_dirs, to_utc_str, compute_cycle_number

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tide_data (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    height_m REAL NOT NULL,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL,
    station TEXT NOT NULL,
    is_approximate_time INTEGER DEFAULT 0,
    is_approximate_height INTEGER DEFAULT 0,
    fetched_at TEXT NOT NULL,
    UNIQUE(timestamp, station, source)
);

CREATE TABLE IF NOT EXISTS moorings (
    mooring_id INTEGER PRIMARY KEY,
    boat_name TEXT DEFAULT '',
    draught_m REAL NOT NULL DEFAULT 1.0,
    drying_height_m REAL NOT NULL DEFAULT 2.0,
    safety_margin_m REAL NOT NULL DEFAULT 0.3,
    timezone TEXT NOT NULL DEFAULT 'Europe/London',
    wind_offset_enabled INTEGER DEFAULT 0,
    barometric_enabled INTEGER DEFAULT 0,
    shallow_direction TEXT DEFAULT '',
    shallow_extra_depth_m REAL DEFAULT 0.0,
    calendar_enabled INTEGER DEFAULT 0,
    use_observations INTEGER DEFAULT 0,
    pin_hash TEXT DEFAULT '',
    tender_access_enabled INTEGER DEFAULT 0,
    tender_min_depth_m REAL DEFAULT 0.3,
    -- v2.10 echo-sounder calibration: vessel-level sounder geometry. These
    -- describe the boat, not the mooring; a per-observation override exists
    -- for trim. bed_type drives soft-mud sigma inflation in calibration.
    transducer_offset_m REAL DEFAULT 0.0,
    sounder_datum TEXT DEFAULT 'keel',
    bed_type TEXT DEFAULT 'unknown',
    -- v2.12.0 seasonal pause: local dates (YYYY-MM-DD, inclusive) between
    -- which the feed hides this mooring's windows. Both NULL means no pause.
    season_pause_start TEXT,
    season_pause_end TEXT,
    season_pause_note TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mooring_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    state TEXT NOT NULL,
    wind_direction TEXT DEFAULT '',
    direction_of_lay TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    -- v2.10 echo-sounder calibration. obs_type discriminates the row:
    --   'binary'   -> afloat/aground inequality (state holds afloat|aground)
    --   'sounding' -> depth point estimate (state holds the sentinel
    --                 'sounding'; the depth fields below are populated).
    -- Existing rows predate this column and default to 'binary'. Soundings
    -- store only the RAW reading; drying height is derived at query time.
    obs_type TEXT DEFAULT 'binary',
    measured_depth_m REAL,          -- raw sounder reading at observation time
    sounder_datum TEXT,             -- waterline | transducer | keel
    transducer_offset_m REAL,       -- per-obs trim override; null -> use boat config
    FOREIGN KEY (mooring_id) REFERENCES moorings(mooring_id)
);

CREATE TABLE IF NOT EXISTS calendar_events (
    event_uid TEXT PRIMARY KEY,
    mooring_id INTEGER NOT NULL,
    hw_timestamp TEXT NOT NULL,
    hw_height_m REAL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    wind_adjusted INTEGER DEFAULT 0,
    draught_m REAL,
    drying_height_m REAL,
    safety_margin_m REAL,
    obs_calibrated INTEGER DEFAULT 0,
    wind_direction TEXT,
    wind_speed_ms REAL,
    wind_offset_m REAL DEFAULT 0,
    always_accessible INTEGER DEFAULT 0,
    tender_start_time TEXT,
    tender_end_time TEXT,
    tender_always_accessible INTEGER DEFAULT 0,
    tender_min_depth_m REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (mooring_id) REFERENCES moorings(mooring_id)
);

CREATE TABLE IF NOT EXISTS wind_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    direction_deg REAL,
    direction_compass TEXT,
    speed_ms REAL,
    source TEXT NOT NULL DEFAULT 'owm',
    fetched_at TEXT NOT NULL,
    UNIQUE(timestamp, source)
);

-- v2.11.1: the outcome of each per-mooring wind grounding check, keyed by
-- the tide's cycle UID. Kept apart from calendar_events so it survives that
-- tide's window being removed (e.g. a recompute finds the tide below the
-- threshold, then a later one finds it clearing again): the wind reading is
-- then re-applied rather than lost. Pruned with old calendar events.
CREATE TABLE IF NOT EXISTS wind_checks (
    mooring_id INTEGER NOT NULL,
    event_uid TEXT NOT NULL,
    hw_timestamp TEXT NOT NULL,
    wind_direction TEXT NOT NULL,
    wind_speed_ms REAL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (mooring_id, event_uid)
);
CREATE INDEX IF NOT EXISTS idx_wind_checks_hw ON wind_checks(hw_timestamp);

CREATE INDEX IF NOT EXISTS idx_tide_timestamp ON tide_data(timestamp);
CREATE INDEX IF NOT EXISTS idx_tide_source ON tide_data(source);
CREATE INDEX IF NOT EXISTS idx_obs_mooring ON observations(mooring_id);
CREATE INDEX IF NOT EXISTS idx_cal_mooring ON calendar_events(mooring_id);
CREATE INDEX IF NOT EXISTS idx_cal_hw ON calendar_events(hw_timestamp);
CREATE INDEX IF NOT EXISTS idx_wind_ts ON wind_observations(timestamp);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    scope TEXT NOT NULL,
    mooring_id INTEGER,
    severity TEXT NOT NULL DEFAULT 'info',
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity_log(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_activity_scope ON activity_log(scope, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_activity_mooring ON activity_log(mooring_id, timestamp DESC);

CREATE TABLE IF NOT EXISTS pin_failed_attempts (
    mooring_id INTEGER PRIMARY KEY,
    failed_count INTEGER NOT NULL DEFAULT 0,
    first_failed_at TEXT NOT NULL,
    locked_until TEXT,
    FOREIGN KEY (mooring_id) REFERENCES moorings(mooring_id)
);

CREATE TABLE IF NOT EXISTS harmonic_predictions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,           -- target tide event time, ISO UTC, Langstone-corrected
    cycle_number INTEGER,              -- tide cycle since 2026-01-01 epoch; primary dedup key (nullable for legacy rows pre-migration)
    height_m REAL NOT NULL,            -- predicted height in metres above CD
    event_type TEXT NOT NULL,          -- 'HighWater' or 'LowWater'
    generated_at TEXT NOT NULL,        -- ISO UTC time when this row was created
    UNIQUE (timestamp, event_type, generated_at)
);
CREATE INDEX IF NOT EXISTS idx_harm_timestamp ON harmonic_predictions(timestamp);
CREATE INDEX IF NOT EXISTS idx_harm_generated ON harmonic_predictions(generated_at);

CREATE TABLE IF NOT EXISTS pressure_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,           -- ISO UTC time of the reading
    pressure_hpa REAL NOT NULL,        -- atmospheric pressure at sea level, hPa
    UNIQUE(timestamp)
);
CREATE INDEX IF NOT EXISTS idx_pressure_ts ON pressure_history(timestamp);

CREATE TABLE IF NOT EXISTS pressure_forecast (
    target_time TEXT PRIMARY KEY,      -- ISO UTC time the forecast step is FOR
    pressure_hpa REAL NOT NULL,        -- forecast sea-level pressure, hPa
    fetched_at TEXT NOT NULL           -- ISO UTC time the forecast was retrieved
);
CREATE INDEX IF NOT EXISTS idx_pforecast_target ON pressure_forecast(target_time);
"""


def get_db() -> sqlite3.Connection:
    """Get a database connection."""
    ensure_dirs()
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    """Initialise the database schema."""
    conn = get_db()
    conn.executescript(SCHEMA)

    # Migrate existing databases: add new metadata columns if missing
    cursor = conn.execute("PRAGMA table_info(calendar_events)")
    existing_cols = {row[1] for row in cursor.fetchall()}
    migrations = {
        "draught_m": "ALTER TABLE calendar_events ADD COLUMN draught_m REAL",
        "drying_height_m": "ALTER TABLE calendar_events ADD COLUMN drying_height_m REAL",
        "safety_margin_m": "ALTER TABLE calendar_events ADD COLUMN safety_margin_m REAL",
        "obs_calibrated": "ALTER TABLE calendar_events ADD COLUMN obs_calibrated INTEGER DEFAULT 0",
        "wind_direction": "ALTER TABLE calendar_events ADD COLUMN wind_direction TEXT",
        "wind_speed_ms": "ALTER TABLE calendar_events ADD COLUMN wind_speed_ms REAL",
        "wind_offset_m": "ALTER TABLE calendar_events ADD COLUMN wind_offset_m REAL DEFAULT 0",
        "always_accessible": "ALTER TABLE calendar_events ADD COLUMN always_accessible INTEGER DEFAULT 0",
        "tender_start_time": "ALTER TABLE calendar_events ADD COLUMN tender_start_time TEXT",
        "tender_end_time": "ALTER TABLE calendar_events ADD COLUMN tender_end_time TEXT",
        "tender_always_accessible": "ALTER TABLE calendar_events ADD COLUMN tender_always_accessible INTEGER DEFAULT 0",
        "tender_min_depth_m": "ALTER TABLE calendar_events ADD COLUMN tender_min_depth_m REAL",
    }
    for col, sql in migrations.items():
        if col not in existing_cols:
            conn.execute(sql)

    # Migrate moorings table
    cursor2 = conn.execute("PRAGMA table_info(moorings)")
    mooring_cols = {row[1] for row in cursor2.fetchall()}
    if "use_observations" not in mooring_cols:
        conn.execute("ALTER TABLE moorings ADD COLUMN use_observations INTEGER DEFAULT 0")
    if "pin_hash" not in mooring_cols:
        conn.execute("ALTER TABLE moorings ADD COLUMN pin_hash TEXT DEFAULT ''")
    if "tender_access_enabled" not in mooring_cols:
        conn.execute(
            "ALTER TABLE moorings ADD COLUMN tender_access_enabled INTEGER DEFAULT 0"
        )
    if "tender_min_depth_m" not in mooring_cols:
        conn.execute(
            "ALTER TABLE moorings ADD COLUMN tender_min_depth_m REAL DEFAULT 0.3"
        )
    if "barometric_enabled" not in mooring_cols:
        conn.execute(
            "ALTER TABLE moorings ADD COLUMN barometric_enabled INTEGER DEFAULT 0"
        )
    # v2.10 echo-sounder calibration: vessel sounder geometry.
    if "transducer_offset_m" not in mooring_cols:
        conn.execute(
            "ALTER TABLE moorings ADD COLUMN transducer_offset_m REAL DEFAULT 0.0"
        )
    if "sounder_datum" not in mooring_cols:
        conn.execute(
            "ALTER TABLE moorings ADD COLUMN sounder_datum TEXT DEFAULT 'keel'"
        )
    if "bed_type" not in mooring_cols:
        conn.execute(
            "ALTER TABLE moorings ADD COLUMN bed_type TEXT DEFAULT 'unknown'"
        )
    # v2.12.0 seasonal pause.
    if "season_pause_start" not in mooring_cols:
        conn.execute("ALTER TABLE moorings ADD COLUMN season_pause_start TEXT")
    if "season_pause_end" not in mooring_cols:
        conn.execute("ALTER TABLE moorings ADD COLUMN season_pause_end TEXT")
    if "season_pause_note" not in mooring_cols:
        conn.execute(
            "ALTER TABLE moorings ADD COLUMN season_pause_note TEXT DEFAULT ''"
        )

    # Migrate observations table: add v2.10 echo-sounder columns. New columns
    # are nullable and obs_type defaults to 'binary', so existing afloat/
    # aground rows are untouched and continue through the bound-only path.
    cursor_obs = conn.execute("PRAGMA table_info(observations)")
    obs_cols = {row[1] for row in cursor_obs.fetchall()}
    obs_migrations = {
        "obs_type": "ALTER TABLE observations ADD COLUMN obs_type TEXT DEFAULT 'binary'",
        "measured_depth_m": "ALTER TABLE observations ADD COLUMN measured_depth_m REAL",
        "sounder_datum": "ALTER TABLE observations ADD COLUMN sounder_datum TEXT",
        "transducer_offset_m": "ALTER TABLE observations ADD COLUMN transducer_offset_m REAL",
        # v2.11: measured sea-level pressure (hPa) frozen at entry from the
        # pressure_history archive. NULL when no archive reading was within
        # tolerance of the observation time; calibration then leaves that
        # observation's height uncorrected (pressure-blind), so legacy rows and
        # retrospective imports without a nearby reading behave exactly as before.
        "pressure_hpa": "ALTER TABLE observations ADD COLUMN pressure_hpa REAL",
    }
    for col, sql in obs_migrations.items():
        if col not in obs_cols:
            conn.execute(sql)

    # Migrate harmonic_predictions: add cycle_number column for cycle-based
    # deduplication of latest_only queries. Existing rows are backfilled in
    # the same pass; the unique index is then created (idempotent via
    # IF NOT EXISTS) and lives outside the column-presence check so an
    # interrupted prior migration self-heals on next startup.
    cursor3 = conn.execute("PRAGMA table_info(harmonic_predictions)")
    harm_cols = {row[1] for row in cursor3.fetchall()}
    if "cycle_number" not in harm_cols:
        conn.execute(
            "ALTER TABLE harmonic_predictions ADD COLUMN cycle_number INTEGER"
        )
        # Backfill: compute cycle_number from each row's stored timestamp
        # using the shared helper. As of v2.5.6 the cycle constants live
        # in model_config.json (with .py defaults as fallback); routing
        # the migration through the same helper ensures backfilled values
        # match those produced by store_harmonic_predictions on subsequent
        # writes. The previous self-contained copy of the constants was
        # replaced because app.config is already imported at the top of
        # this module, so there is no circular-import risk to defend
        # against.
        rows = conn.execute(
            "SELECT id, timestamp FROM harmonic_predictions"
        ).fetchall()
        for r in rows:
            cyc = compute_cycle_number(r["timestamp"])
            conn.execute(
                "UPDATE harmonic_predictions SET cycle_number = ? WHERE id = ?",
                (cyc, r["id"])
            )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_harm_cycle_dedup "
        "ON harmonic_predictions(cycle_number, event_type, generated_at)"
    )

    conn.commit()
    conn.close()


@contextmanager
def db_connection():
    """Context manager for database connections."""
    conn = get_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# --- Tide Data ---

def store_tide_events(events: list[dict], source: str, station: str):
    """Store tide events.

    The station parameter must accurately reflect which station provided the
    data. Pass "langstone" for native Langstone UKHO data, "portsmouth" for
    Portsmouth fallback data. Do NOT pre-apply the secondary port offset
    before storing Portsmouth data — get_ukho_tide_events() applies it at
    query time so that provenance is preserved in the database.
    """
    now = to_utc_str(datetime.now(timezone.utc))
    with db_connection() as conn:
        for ev in events:
            ts = ev["timestamp"]
            height = ev["height_m"]
            event_type = ev["event_type"]
            approx_time = ev.get("is_approximate_time", False)
            approx_height = ev.get("is_approximate_height", False)

            conn.execute("""
                INSERT INTO tide_data (timestamp, height_m, event_type, source, station,
                                       is_approximate_time, is_approximate_height, fetched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(timestamp, station, source) DO UPDATE SET
                    height_m = excluded.height_m,
                    event_type = excluded.event_type,
                    fetched_at = excluded.fetched_at
            """, (ts, height, event_type, source, station, approx_time, approx_height, now))


def get_tide_events(start: str, end: str, station: Optional[str] = None,
                    source: Optional[str] = None) -> list[dict]:
    """Get tide events between start and end ISO timestamps, optionally filtered by source."""
    with db_connection() as conn:
        query = "SELECT * FROM tide_data WHERE timestamp >= ? AND timestamp <= ?"
        params = [start, end]
        if station:
            query += " AND station = ?"
            params.append(station)
        if source:
            query += " AND source = ?"
            params.append(source)
        query += " ORDER BY timestamp"
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def get_ukho_tide_events(start: str, end: str) -> list[dict]:
    """
    Get UKHO tide events for the requested time range, applying the
    Portsmouth→Langstone secondary port offset if only fallback data exists.

    Priority:
      1. Native Langstone UKHO data (station="langstone") — returned as-is.
      2. Portsmouth fallback data (station="portsmouth") — secondary port
         offset applied before returning, so callers always receive
         Langstone-equivalent values regardless of which station provided them.

    This is the correct function to use for all access window calculations.
    Use get_tide_events() directly only when you need raw stored values or
    need to filter by a specific station for provenance purposes.
    """
    from app.secondary_port import apply_offset

    # Prefer native Langstone data
    events = get_tide_events(start, end, source="ukho", station="langstone")
    if events:
        return events

    # Fall back to Portsmouth data and apply Langstone correction
    portsmouth_events = get_tide_events(start, end, source="ukho", station="portsmouth")
    if portsmouth_events:
        logger.debug(
            f"get_ukho_tide_events: applying Portsmouth->Langstone offset to "
            f"{len(portsmouth_events)} fallback events"
        )
        return apply_offset(portsmouth_events)

    return []


# --- Moorings ---

def _pause_values(data: dict, existing) -> tuple:
    """
    Seasonal pause columns to store (v2.12.0). The three request keys are a
    group: if none is present (an older browser tab, or a caller that does
    not know about the pause) the stored values are kept; if any is present,
    all three are taken from the request. Validation happens in the API
    layer; here a pause without both dates is stored as no pause, and no
    pause never keeps a reason.
    """
    keys = ("season_pause_start", "season_pause_end", "season_pause_note")
    if any(k in data for k in keys):
        start = data.get("season_pause_start") or None
        end = data.get("season_pause_end") or None
        note = data.get("season_pause_note") or ""
    elif existing is not None:
        start = existing["season_pause_start"]
        end = existing["season_pause_end"]
        note = existing["season_pause_note"] or ""
    else:
        start, end, note = None, None, ""
    if not (start and end):
        return None, None, ""
    return start, end, note


def save_mooring(data: dict) -> dict:
    """Create or update a mooring configuration."""
    now = to_utc_str(datetime.now(timezone.utc))
    with db_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM moorings WHERE mooring_id = ?", (data["mooring_id"],)
        ).fetchone()
        pause_start, pause_end, pause_note = _pause_values(data, existing)

        if existing:
            conn.execute("""
                UPDATE moorings SET boat_name=?, draught_m=?, drying_height_m=?,
                    safety_margin_m=?, timezone=?, wind_offset_enabled=?,
                    barometric_enabled=?,
                    shallow_direction=?, shallow_extra_depth_m=?, calendar_enabled=?,
                    use_observations=?, tender_access_enabled=?, tender_min_depth_m=?,
                    transducer_offset_m=?, sounder_datum=?, bed_type=?,
                    season_pause_start=?, season_pause_end=?, season_pause_note=?,
                    updated_at=?
                WHERE mooring_id=?
            """, (
                data.get("boat_name", ""),
                data["draught_m"],
                data["drying_height_m"],
                data["safety_margin_m"],
                data.get("timezone", "Europe/London"),
                data.get("wind_offset_enabled", 0),
                1 if data.get("barometric_enabled") else 0,
                data.get("shallow_direction", ""),
                data.get("shallow_extra_depth_m", 0.0),
                data.get("calendar_enabled", 0),
                data.get("use_observations", 0),
                1 if data.get("tender_access_enabled") else 0,
                float(data.get("tender_min_depth_m", 0.3)),
                float(data.get("transducer_offset_m", 0.0) or 0.0),
                data.get("sounder_datum") or "keel",
                data.get("bed_type") or "unknown",
                pause_start, pause_end, pause_note,
                now,
                data["mooring_id"]
            ))
        else:
            conn.execute("""
                INSERT INTO moorings (mooring_id, boat_name, draught_m, drying_height_m,
                    safety_margin_m, timezone, wind_offset_enabled, barometric_enabled,
                    shallow_direction,
                    shallow_extra_depth_m, calendar_enabled, use_observations,
                    tender_access_enabled, tender_min_depth_m,
                    transducer_offset_m, sounder_datum, bed_type,
                    season_pause_start, season_pause_end, season_pause_note,
                    created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                data["mooring_id"],
                data.get("boat_name", ""),
                data["draught_m"],
                data["drying_height_m"],
                data["safety_margin_m"],
                data.get("timezone", "Europe/London"),
                data.get("wind_offset_enabled", 0),
                1 if data.get("barometric_enabled") else 0,
                data.get("shallow_direction", ""),
                data.get("shallow_extra_depth_m", 0.0),
                data.get("calendar_enabled", 0),
                data.get("use_observations", 0),
                1 if data.get("tender_access_enabled") else 0,
                float(data.get("tender_min_depth_m", 0.3)),
                float(data.get("transducer_offset_m", 0.0) or 0.0),
                data.get("sounder_datum") or "keel",
                data.get("bed_type") or "unknown",
                pause_start, pause_end, pause_note,
                now, now
            ))
    return get_mooring(data["mooring_id"])


def get_mooring(mooring_id: int) -> Optional[dict]:
    """Get mooring by ID."""
    with db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM moorings WHERE mooring_id = ?", (mooring_id,)
        ).fetchone()
    return dict(row) if row else None


def get_all_moorings() -> list[dict]:
    """Get all configured moorings."""
    with db_connection() as conn:
        rows = conn.execute("SELECT * FROM moorings ORDER BY mooring_id").fetchall()
    return [dict(r) for r in rows]


def get_calendar_enabled_moorings() -> list[dict]:
    """Get moorings with calendar subscription enabled."""
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM moorings WHERE calendar_enabled = 1 ORDER BY mooring_id"
        ).fetchall()
    return [dict(r) for r in rows]


def clear_season_pause(mooring_id: int, expected_start: str = None,
                       expected_end: str = None) -> bool:
    """
    Clear a mooring's seasonal pause dates and reason (v2.12.0). With
    expected dates given, clears only if those are still the stored dates,
    so an automatic clear cannot remove a pause the user has just replaced.
    Returns True when a row changed.
    """
    now = to_utc_str(datetime.now(timezone.utc))
    sql = ("UPDATE moorings SET season_pause_start = NULL, season_pause_end = NULL, "
           "season_pause_note = '', updated_at = ? WHERE mooring_id = ?")
    params = [now, mooring_id]
    if expected_start is not None or expected_end is not None:
        sql += " AND season_pause_start IS ? AND season_pause_end IS ?"
        params += [expected_start, expected_end]
    with db_connection() as conn:
        cur = conn.execute(sql, params)
    return cur.rowcount > 0


# --- Observations ---

def add_observation(data: dict) -> dict:
    """
    Add an observation record.

    The supplied timestamp is normalised to a UTC ISO-Z second-precision
    string before insert so that all stored observations share one format,
    regardless of which caller (XLSX upload, JSON API) wrote them. Without
    this, timestamps from the JSON `POST /observations` path could carry
    "+00:00" suffixes, fractional seconds, or naive local times, breaking
    string-based ORDER BY and equality comparisons elsewhere.

    Naive timestamps are interpreted as DEFAULT_TIMEZONE (matching the
    XLSX upload flow's documented "Times are local time" convention).
    """
    now = to_utc_str(datetime.now(timezone.utc))
    raw_ts = data["timestamp"]
    try:
        if isinstance(raw_ts, datetime):
            dt = raw_ts
        else:
            from dateutil import parser as _dtparse
            dt = _dtparse.parse(str(raw_ts))
        if dt.tzinfo is None:
            import pytz
            from app.config import DEFAULT_TIMEZONE
            dt = pytz.timezone(DEFAULT_TIMEZONE).localize(dt)
        normalized_ts = to_utc_str(dt)
    except (ValueError, TypeError) as e:
        # Surface unparseable input rather than silently corrupting the row.
        raise ValueError(f"Could not parse observation timestamp {raw_ts!r}: {e}")

    # v2.10: a sounding stores the RAW measured depth and a sentinel state
    # so the bound-only path (state in afloat|aground) skips it untouched.
    # Binary rows are unchanged: obs_type defaults to 'binary' and state
    # carries afloat|aground exactly as before.
    obs_type = (data.get("obs_type") or "binary").strip().lower()
    if obs_type == "sounding":
        state = "sounding"
        measured_depth_m = data.get("measured_depth_m")
        sounder_datum = data.get("sounder_datum")
        transducer_offset_m = data.get("transducer_offset_m")
    else:
        obs_type = "binary"
        state = data["state"]
        measured_depth_m = None
        sounder_datum = None
        transducer_offset_m = None

    # v2.11: freeze the measured pressure at the observation time so calibration
    # can correct the tide height to the ACTUAL barometric conditions when
    # backing out the mooring's static drying height. An explicit pressure_hpa
    # in `data` (a backfill or an importer that carries pressure) wins; otherwise
    # it is looked up from the durable pressure_history archive at the
    # observation time, and stays NULL when no reading is within tolerance — in
    # which case calibration leaves that row's height uncorrected (pressure-blind).
    pressure_hpa = data.get("pressure_hpa")
    if pressure_hpa is None:
        pressure_hpa = get_pressure_at(normalized_ts)
    else:
        try:
            pressure_hpa = float(pressure_hpa)
        except (TypeError, ValueError):
            pressure_hpa = None

    with db_connection() as conn:
        cursor = conn.execute("""
            INSERT INTO observations (mooring_id, timestamp, state, wind_direction,
                                      direction_of_lay, notes, created_at,
                                      obs_type, measured_depth_m, sounder_datum,
                                      transducer_offset_m, pressure_hpa)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            data["mooring_id"],
            normalized_ts,
            state,
            data.get("wind_direction", ""),
            data.get("direction_of_lay", ""),
            data.get("notes", ""),
            now,
            obs_type,
            measured_depth_m,
            sounder_datum,
            transducer_offset_m,
            pressure_hpa,
        ))
        # Return the stored (normalised) timestamp and resolved pressure so
        # callers see what the DB actually holds, not what they sent.
        return {"id": cursor.lastrowid, **data, "timestamp": normalized_ts,
                "state": state, "obs_type": obs_type, "pressure_hpa": pressure_hpa}


def get_observations(mooring_id: int) -> list[dict]:
    """Get all observations for a mooring."""
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM observations WHERE mooring_id = ? ORDER BY timestamp",
            (mooring_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def delete_observation(observation_id: int, mooring_id: int) -> bool:
    """Delete a single observation. Enforces mooring ownership."""
    with db_connection() as conn:
        result = conn.execute(
            "DELETE FROM observations WHERE id = ? AND mooring_id = ?",
            (observation_id, mooring_id)
        )
        return result.rowcount > 0


def clear_observations(mooring_id: int) -> int:
    """Delete all observations for a mooring. Returns count deleted."""
    with db_connection() as conn:
        result = conn.execute(
            "DELETE FROM observations WHERE mooring_id = ?",
            (mooring_id,)
        )
        return result.rowcount


def delete_mooring(mooring_id: int) -> dict:
    """
    Permanently remove a mooring and its associated per-mooring data.

    Cascades into:
      - observations (per-mooring)
      - calendar_events (per-mooring)
      - pin_failed_attempts (per-mooring)
      - wind_checks (per-mooring, v2.11.1; not counted in the result)

    Intentionally NOT touched:
      - activity_log: kept as audit trail per design decision. Old entries
        age out via prune_activity_log within 7 days for mooring scope.
      - wind_observations: not per-mooring, shared across all moorings.
      - tide_data: not per-mooring.

    The on-disk feed file (.ics under FEEDS_DIR) is the responsibility of
    the caller (see app.main.delete_mooring_config) - this function only
    handles database state.

    Returns a dict of deletion counts:
        {"mooring": 0|1, "observations": int, "calendar_events": int,
         "pin_failed_attempts": 0|1}
    """
    counts = {
        "mooring": 0,
        "observations": 0,
        "calendar_events": 0,
        "pin_failed_attempts": 0,
    }
    with db_connection() as conn:
        r = conn.execute(
            "DELETE FROM observations WHERE mooring_id = ?", (mooring_id,)
        )
        counts["observations"] = r.rowcount

        r = conn.execute(
            "DELETE FROM calendar_events WHERE mooring_id = ?", (mooring_id,)
        )
        counts["calendar_events"] = r.rowcount

        r = conn.execute(
            "DELETE FROM pin_failed_attempts WHERE mooring_id = ?", (mooring_id,)
        )
        counts["pin_failed_attempts"] = r.rowcount

        conn.execute("DELETE FROM wind_checks WHERE mooring_id = ?", (mooring_id,))

        # Delete the mooring row last so that if any of the above fails,
        # the orphan rows can still be cleaned up by re-running.
        r = conn.execute(
            "DELETE FROM moorings WHERE mooring_id = ?", (mooring_id,)
        )
        counts["mooring"] = r.rowcount

    return counts


# --- PIN Protection (v2) ---
#
# PIN hashes are stored on the moorings table in column pin_hash. An
# empty string means "unclaimed" - the next write to a PIN-gated endpoint
# triggers the claim flow (user sets a new PIN).
#
# Rate limiting is tracked in pin_failed_attempts, keyed by mooring_id.
# Policy: up to MAX_PIN_ATTEMPTS failures within PIN_ATTEMPT_WINDOW_MINUTES
# before the mooring is locked for PIN_LOCKOUT_MINUTES. These constants
# live in app.pin so they can be imported by other modules without
# creating a database dependency.

def get_mooring_pin_hash(mooring_id: int) -> Optional[str]:
    """
    Return the stored PIN hash for a mooring, or None if the mooring
    does not exist, or an empty string if the mooring exists but is
    unclaimed. Callers must distinguish those two cases.
    """
    with db_connection() as conn:
        row = conn.execute(
            "SELECT pin_hash FROM moorings WHERE mooring_id = ?",
            (mooring_id,)
        ).fetchone()
    if row is None:
        return None
    return row["pin_hash"] or ""


def set_mooring_pin_hash(mooring_id: int, pin_hash: str) -> bool:
    """
    Store a PIN hash on an existing mooring row. Returns True on success,
    False if no such mooring exists. Does NOT create a mooring row;
    callers should ensure the row exists first (save_mooring).
    """
    now = to_utc_str(datetime.now(timezone.utc))
    with db_connection() as conn:
        result = conn.execute(
            "UPDATE moorings SET pin_hash = ?, updated_at = ? WHERE mooring_id = ?",
            (pin_hash, now, mooring_id)
        )
        return result.rowcount > 0


def clear_mooring_pin_hash(mooring_id: int) -> bool:
    """
    Remove the stored PIN hash from a mooring (returning it to the
    unclaimed state). Used by the admin-reset procedure if invoked
    through Python; the documented reset flow is to overwrite with a
    known hash via direct SQL.
    """
    return set_mooring_pin_hash(mooring_id, "")


def check_pin_lockout(mooring_id: int) -> Optional[dict]:
    """
    Return None if the mooring is not currently locked. If locked,
    returns {"locked_until": iso_str, "seconds_remaining": int}. The
    caller is responsible for returning a 429 with this information.

    A lockout expires naturally once locked_until is in the past; this
    function does not delete the row (cleared on next successful PIN
    verify or next failed attempt that starts a new window).
    """
    with db_connection() as conn:
        row = conn.execute(
            "SELECT locked_until FROM pin_failed_attempts WHERE mooring_id = ?",
            (mooring_id,)
        ).fetchone()
    if row is None or not row["locked_until"]:
        return None
    locked_until = dtparse_iso(row["locked_until"])
    now = datetime.now(timezone.utc)
    if locked_until <= now:
        return None
    return {
        "locked_until": row["locked_until"],
        "seconds_remaining": int((locked_until - now).total_seconds()),
    }


def record_failed_pin_attempt(mooring_id: int,
                              max_attempts: int,
                              window_minutes: int,
                              lockout_minutes: int) -> dict:
    """
    Record a failed PIN attempt and return the post-attempt state.

    Policy:
      - First failure (no row, or first_failed_at older than
        window_minutes ago): failed_count := 1, first_failed_at := now.
      - Subsequent failure within the window: failed_count increments.
      - When failed_count reaches max_attempts: locked_until := now +
        lockout_minutes. Any further attempts in the lockout window
        continue to be rejected by check_pin_lockout before reaching
        this function.

    The increment is performed by a single UPSERT statement with CASE
    expressions, so two concurrent failed attempts cannot interleave a
    SELECT/UPDATE pair and lose an increment. The previous read-then-write
    implementation had a small race window under WAL: both connections
    could observe failed_count=N before either committed, then each
    write N+1.

    Returns: {
        "failed_count":        current count,
        "attempts_remaining": max(0, max_attempts - failed_count),
        "locked_until":       iso_str or None,
    }
    """
    now = datetime.now(timezone.utc)
    now_str = to_utc_str(now)
    window_cutoff = to_utc_str(now - timedelta(minutes=window_minutes))
    lockout_until = to_utc_str(now + timedelta(minutes=lockout_minutes))

    with db_connection() as conn:
        # Single atomic UPSERT. Branches inside the CASE expressions
        # implement: "if the existing first_failed_at is older than the
        # window cutoff, start a fresh window with count=1; otherwise
        # increment the existing count". locked_until is set iff the
        # resulting count reaches max_attempts.
        #
        # All SET expressions in SQLite UPSERT reference the *old*
        # column values, so the inner CASE that derives the new
        # failed_count has to be repeated inside the locked_until SET
        # rather than referencing a freshly-set sibling column.
        conn.execute(
            "INSERT INTO pin_failed_attempts "
            "(mooring_id, failed_count, first_failed_at, locked_until) "
            "VALUES (?, 1, ?, CASE WHEN 1 >= ? THEN ? ELSE NULL END) "
            "ON CONFLICT(mooring_id) DO UPDATE SET "
            "  failed_count = CASE "
            "    WHEN first_failed_at < ? THEN 1 "
            "    ELSE failed_count + 1 "
            "  END, "
            "  first_failed_at = CASE "
            "    WHEN first_failed_at < ? THEN ? "
            "    ELSE first_failed_at "
            "  END, "
            "  locked_until = CASE "
            "    WHEN (CASE WHEN first_failed_at < ? THEN 1 "
            "                ELSE failed_count + 1 END) >= ? "
            "    THEN ? "
            "    ELSE NULL "
            "  END",
            (
                mooring_id, now_str, max_attempts, lockout_until,
                window_cutoff,
                window_cutoff, now_str,
                window_cutoff, max_attempts, lockout_until,
            ),
        )
        row = conn.execute(
            "SELECT failed_count, locked_until "
            "FROM pin_failed_attempts WHERE mooring_id = ?",
            (mooring_id,),
        ).fetchone()

    failed_count = row["failed_count"]
    locked_until_str = row["locked_until"]
    return {
        "failed_count": failed_count,
        "attempts_remaining": max(0, max_attempts - failed_count),
        "locked_until": locked_until_str,
    }


def clear_failed_pin_attempts(mooring_id: int) -> None:
    """
    Delete the failed-attempts row for a mooring. Called after a
    successful PIN verification.
    """
    with db_connection() as conn:
        conn.execute(
            "DELETE FROM pin_failed_attempts WHERE mooring_id = ?",
            (mooring_id,)
        )


def dtparse_iso(ts: str) -> datetime:
    """
    Parse an ISO timestamp stored by to_utc_str (format
    'YYYY-MM-DDTHH:MM:SSZ') back to a timezone-aware UTC datetime.
    Local helper to avoid a top-of-file dateutil import when the rest of
    the module uses raw datetime.
    """
    # The 'Z' suffix is equivalent to +00:00 in ISO 8601; fromisoformat
    # before Python 3.11 does not accept 'Z', so normalise first.
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_classification_inputs(mooring_id: int):
    """
    Load all data needed for calibration in a single pass. Returns a tuple:
      (mooring, observations, tide_events, wind_observations, classifications)
    where classifications is a list of dicts from
    observation_classifier.classify_observations, one per observation,
    in the same order as observations.

    Returns (None, [], [], [], []) if the mooring does not exist.
    Returns (mooring, [], [], [], []) if the mooring exists but has no
    observations - the supporting-data queries are skipped entirely in
    that case.

    Tide events and wind observations are fetched bounded to a one-day
    buffer around the observation timestamps. The classifier needs each
    observation's preceding HW (≤12h earlier) and a wind sample within
    ±60 min of HW+4h, so one day is comfortably wider than required and
    keeps the queries from scanning the whole table. With years of
    retention this matters: the previous "2000-01-01" → "2099-12-31"
    bounds returned every row in the table on every call.

    Callers that need both calibrate_drying_height and calibrate_wind_offset
    should call this once and pass the result to both via the _preloaded
    parameter, avoiding redundant DB queries and classifier passes.
    """
    from app.observation_classifier import classify_observations

    mooring = get_mooring(mooring_id)
    if not mooring:
        return None, [], [], [], []

    observations = get_observations(mooring_id)
    if not observations:
        return mooring, [], [], [], []

    # Compute a bounded query window around the observation timestamps.
    # Observations stored via add_observation are normalised to ISO-Z, so
    # dtparse_iso handles them; older rows with "+00:00" suffixes are also
    # parsed correctly by dtparse_iso.
    obs_min = min(o["timestamp"] for o in observations)
    obs_max = max(o["timestamp"] for o in observations)
    try:
        window_start_dt = dtparse_iso(obs_min) - timedelta(days=1)
        window_end_dt = dtparse_iso(obs_max) + timedelta(days=1)
        window_start = to_utc_str(window_start_dt)
        window_end = to_utc_str(window_end_dt)
    except (ValueError, TypeError):
        # Defensive: if a malformed observation timestamp slipped past
        # add_observation's validation, fall back to the unbounded query
        # rather than skipping calibration entirely.
        window_start = "2000-01-01"
        window_end = "2099-12-31"

    tide_events = get_tide_events(window_start, window_end)
    wind_observations = get_wind_observations_in_range(window_start, window_end)
    classifications = classify_observations(
        observations, mooring, tide_events, wind_observations
    )
    return mooring, observations, tide_events, wind_observations, classifications


def _pressure_corrected_height(height, obs, baro_enabled: bool):
    """
    Adjust an interpolated tide height for the measured barometric pressure
    frozen on an observation (v2.11), returning ``(corrected_height, applied_m)``.

    The mooring's drying height is a STATIC seabed level; the water level at the
    moment of an observation was moved by that day's actual barometric pressure.
    Correcting the interpolated (average-pressure) height to the pressure that
    actually applied removes that anomaly from the inferred seabed. Low pressure
    at the observation raised the real water above the prediction, so the
    correction is positive -> a higher corrected height -> a higher inferred bed;
    high pressure is the reverse. This is the historic-actual analogue of the
    forecast-time feed correction and composes on the same axis
    (correction_for_pressure, which self-clamps to +/-max).

    ``applied_m`` is 0.0 (height returned unchanged) whenever the height is None,
    the system master (barometric.enabled) is off, or the observation has no
    frozen pressure — preserving the pre-v2.11 pressure-blind behaviour for
    those rows. interpolate_height_at_time itself is never modified, so the
    harmonic-residual monitor and sweep scripts stay pressure-blind.
    """
    if height is None or not baro_enabled:
        return height, 0.0
    pressure = obs.get("pressure_hpa")
    if pressure is None:
        return height, 0.0
    from app.barometric import correction_for_pressure
    corr = correction_for_pressure(pressure)["correction_m"]
    return height + corr, corr


def _summarize_corrections(result: dict, corrections: list) -> None:
    """Record the barometric-correction telemetry on a calibration result dict."""
    if corrections:
        result["pressure_corrected_count"] = len(corrections)
        result["pressure_correction_min_m"] = round(min(corrections), 3)
        result["pressure_correction_max_m"] = round(max(corrections), 3)


def calibrate_drying_height(mooring_id: int, _preloaded=None) -> dict:
    """
    Estimate base drying height from observations tied to this mooring.

    Pass _preloaded=(mooring, observations, tide_events, wind_obs, classifications)
    from load_classification_inputs() to avoid redundant DB queries when both
    calibrate_drying_height and calibrate_wind_offset are needed in the same
    request.

    Afloat observations always contribute an upper bound. Aground
    observations classified "wind_offset" by app.observation_classifier
    are excluded here *only when their implied offset is strictly
    positive* - in that case they go to calibrate_wind_offset. Aground
    observations whose implied offset is non-positive fall through and
    contribute a lower bound to base drying, since they still record a
    grounding height even if the shallow-side offset is not constrained.

    Returns a dict with:
        best_estimate: float or None
        lower_bound: float or None (from aground observations)
        upper_bound: float or None (from afloat observations)
        confidence: str ('high', 'medium', 'low', 'partial-low',
                         'partial-high', 'inconsistent', 'none',
                         'sounding-bound-conflict')
        matched: int (observations matched to tidal data)
        unmatched: int (observations outside tidal data range)
        afloat_count: int (base-classified afloat observations used)
        aground_count: int (aground observations feeding base-drying's
            lower bound; includes wind-offset-classified observations
            whose implied offset was non-positive and therefore fell
            through to base drying)
        excluded_wind_offset_count: int (wind-offset-classified aground
            observations or soundings whose implied offset was strictly
            positive and therefore went to calibrate_wind_offset instead
            of feeding the base-drying estimate)
    """
    result = {
        "best_estimate": None, "lower_bound": None, "upper_bound": None,
        "confidence": "none", "matched": 0, "unmatched": 0,
        "afloat_count": 0, "aground_count": 0,
        "excluded_wind_offset_count": 0,
        # v2.10 echo-sounder calibration. Always present so callers and the
        # UI can rely on the keys; zero/empty when no soundings exist, in
        # which case the bound-only result below is bit-for-bit unchanged.
        "sounding_count": 0,
        "sounding_estimate": None,   # weighted mean of derived drying heights
        "sounding_sd": None,         # standard error of that mean
        "sounding_dryings": [],      # per-sounding derived drying_CD (for logging)
        "floor_applied": False,      # aground floor clamped the estimate up
        "sounding_conflict": False,  # soundings disagreed with a hard bound
        # v2.11 barometric correction of the calibration input. Zero/None when
        # the master is off or no observation carried a frozen pressure, in
        # which case every height below is bit-for-bit the pressure-blind value.
        "pressure_corrected_count": 0,
        "pressure_correction_min_m": None,
        "pressure_correction_max_m": None,
    }

    if _preloaded is not None:
        mooring, observations, tide_events, _wind, classifications = _preloaded
    else:
        mooring, observations, tide_events, _wind, classifications = (
            load_classification_inputs(mooring_id)
        )
    if not mooring or not observations or not tide_events:
        return result

    from app.access_calc import (
        interpolate_height_at_time, sounder_water_depth, sounding_sigma,
    )
    from app.config import get_barometric_enabled
    baro_enabled = get_barometric_enabled(False)
    corrections = []  # metres applied per observation (base + sounding loops)
    draught = mooring["draught_m"]
    try:
        current_drying = float(mooring.get("drying_height_m") or 0.0)
    except (TypeError, ValueError):
        current_drying = 0.0

    upper_bounds = []
    lower_bounds = []

    for cls in classifications:
        obs = cls["observation"]
        if obs.get("state") not in ("afloat", "aground"):
            continue

        height = interpolate_height_at_time(obs["timestamp"], tide_events)
        if height is None:
            result["unmatched"] += 1
            continue

        height, corr = _pressure_corrected_height(height, obs, baro_enabled)
        if corr != 0.0:
            corrections.append(corr)

        result["matched"] += 1
        implied_drying = height - draught

        if obs["state"] == "afloat":
            upper_bounds.append(implied_drying)
            result["afloat_count"] += 1
            continue

        # Aground observation from here on.
        if cls["classification"] == "wind_offset":
            # Does this observation actually constrain the wind offset?
            # An aground obs implies offset >= h - draught - current_drying.
            # If that is non-positive, the current base drying alone
            # explains the grounding height and the obs provides no new
            # information about the offset - but it is still a valid
            # aground observation for base drying. Fall it through to the
            # base-drying lower-bound pool below.
            #
            # This gate must stay in sync with calibrate_wind_offset,
            # which uses the same `implied > 0` test to decide which
            # observations contribute to the offset calibration.
            implied_offset = implied_drying - current_drying
            if implied_offset > 0:
                result["excluded_wind_offset_count"] += 1
                continue
            # else: fall through

        lower_bounds.append(implied_drying)
        result["aground_count"] += 1

    # --- v2.10 soundings: two-sided point estimates of drying height. ---
    # Each stores only a raw reading; drying_CD is derived here through the
    # same height model the bounds use, against the boat's configured sounder
    # datum. v2.11: the interpolated surface height is corrected to the measured
    # pressure at the sounding time (like the bounds); the sounder's water-depth
    # reading is a direct measurement and is NOT pressure-dependent, so only the
    # surface term moves — drying_CD = corrected_surface - measured_water_depth.
    # A sounding classified "wind_offset" (taken while the boat lay to the
    # shallow side) routes to calibrate_wind_offset exactly like an aground
    # observation, so it constrains the shallow-side offset rather than
    # contaminating the baseline drying estimate.
    sounder_datum = mooring.get("sounder_datum") or "keel"
    sounding_dryings = []  # list of (drying_CD, sigma)
    for cls in classifications:
        obs = cls["observation"]
        if (obs.get("obs_type") or "binary") != "sounding":
            continue
        height = interpolate_height_at_time(obs["timestamp"], tide_events)
        if height is None:
            result["unmatched"] += 1
            continue
        height, corr = _pressure_corrected_height(height, obs, baro_enabled)
        if corr != 0.0:
            corrections.append(corr)
        t_off = obs.get("transducer_offset_m")
        if t_off is None:
            t_off = mooring.get("transducer_offset_m") or 0.0
        water_depth = sounder_water_depth(
            obs.get("measured_depth_m"), sounder_datum, t_off, draught
        )
        if water_depth is None:
            result["unmatched"] += 1
            continue
        drying_cd = height - water_depth

        # Mirror the aground gate: a shallow-side sounding only constrains the
        # offset when its implied offset above the current base drying is
        # strictly positive. Otherwise it is consistent with base drying alone
        # and falls through to the baseline pool. Kept in sync with
        # calibrate_wind_offset, which applies the same test.
        if cls["classification"] == "wind_offset":
            if (drying_cd - current_drying) > 0:
                result["excluded_wind_offset_count"] += 1
                continue
            # else: fall through to the baseline pool

        sigma = sounding_sigma(mooring.get("bed_type"))
        sounding_dryings.append((drying_cd, sigma))

    result["sounding_count"] = len(sounding_dryings)
    result["sounding_dryings"] = [round(d, 3) for (d, _s) in sounding_dryings]

    # Barometric-correction telemetry: both loops are done, so this covers
    # every return path below (all heights are already correction-adjusted).
    _summarize_corrections(result, corrections)

    if not upper_bounds and not lower_bounds and not sounding_dryings:
        return result

    upper = min(upper_bounds) if upper_bounds else None
    lower = max(lower_bounds) if lower_bounds else None

    result["upper_bound"] = round(upper, 2) if upper is not None else None
    result["lower_bound"] = round(lower, 2) if lower is not None else None

    # --- Sounding-driven estimate, reconciled against the hard bounds. ---
    # When soundings exist they provide the central estimate (inverse-variance
    # weighted mean). The aground lower bound is a hard physical floor: a keel
    # touched, so the bed is at least that high. The estimate is never allowed
    # below it, and a sounding cluster that sits meaningfully below it is
    # flagged (sounding-bound-conflict) rather than silently averaged in --
    # this is the guard against the soft-mud over-read, which biases derived
    # drying LOW (the unsafe direction). When no soundings exist, control
    # falls through to the original bound-only logic, unchanged.
    if sounding_dryings:
        weights = [1.0 / (s * s) for (_d, s) in sounding_dryings]
        wsum = sum(weights)
        estimate = sum(d * w for (d, _s), w in zip(sounding_dryings, weights)) / wsum
        sd = wsum ** -0.5  # standard error of the weighted mean
        result["sounding_estimate"] = round(estimate, 2)
        result["sounding_sd"] = round(sd, 2)

        # Tolerance for declaring a bound conflict: a couple of standard
        # errors, with a 0.10 m floor so a tight cluster cannot trip the
        # flag on rounding noise alone.
        tol = max(0.10, 2.0 * sd)

        conflict = False
        # Aground floor (hard, non-negotiable). Below it by more than tol is
        # a conflict; any amount below it is still clamped up to the floor.
        if lower is not None and estimate < lower:
            if estimate < lower - tol:
                conflict = True
            estimate = lower
            result["floor_applied"] = True
        # Afloat ceiling: a float proved drying <= upper. Soundings claiming
        # materially more drying conflict; the conservative (higher-drying)
        # value is already the estimate, so flag but do not lower it.
        if upper is not None and estimate > upper + tol:
            conflict = True

        result["sounding_conflict"] = conflict
        result["best_estimate"] = round(estimate, 2)
        if conflict:
            result["confidence"] = "sounding-bound-conflict"
        elif sd < 0.08:
            result["confidence"] = "high"
        elif sd < 0.15:
            result["confidence"] = "medium"
        else:
            result["confidence"] = "low"
        return result

    if lower is not None and upper is not None:
        if lower < upper:
            result["best_estimate"] = round((lower + upper) / 2.0, 2)
            bound_range = upper - lower
            if bound_range < 0.2:
                result["confidence"] = "high"
            elif bound_range < 0.5:
                result["confidence"] = "medium"
            else:
                result["confidence"] = "low"
        else:
            # Bounds are inconsistent
            result["best_estimate"] = round((lower + upper) / 2.0, 2)
            result["confidence"] = "inconsistent"
    elif lower is not None:
        # Aground-only observations give a lower bound but no upper bound:
        # the drying height could be anywhere from `lower` upwards. There is
        # no principled point estimate from a one-sided constraint, so we
        # do NOT suggest a value. The UI shows the lower bound as a fact
        # and presents no Apply button. Adding a fudge factor (e.g.
        # `lower + 0.15`) was wrong here: it made the system suggest
        # reductions in the stored drying height that the data did not
        # actually support, sometimes lowering it below known-grounded
        # observations.
        result["best_estimate"] = None
        result["confidence"] = "partial-low"
    elif upper is not None:
        # Symmetric reasoning to the partial-low branch: afloat-only
        # observations give an upper bound but no lower bound. No point
        # estimate is offered.
        result["best_estimate"] = None
        result["confidence"] = "partial-high"

    return result


def calibrate_wind_offset(mooring_id: int, _preloaded=None) -> dict:
    """
    Estimate the required shallow-side wind offset from aground
    observations classified as "wind_offset" by
    app.observation_classifier.

    Pass _preloaded=(mooring, observations, tide_events, wind_obs, classifications)
    from load_classification_inputs() to avoid redundant DB queries when both
    calibrate_drying_height and calibrate_wind_offset are needed in the same
    request.

    Aground observations and v2.10 depth soundings are used. Each implies a
    shallow-side drying height (aground: h - draught; sounding: h -
    water_depth) and hence wind_offset >= implied_drying - base_drying. The
    returned suggestion is the tightest (largest) of these lower bounds.

    The mooring's currently-stored drying_height_m is used as the
    baseline. If the base drying height is updated, this calibration
    should be re-run.

    Returns a dict with:
        suggested_offset_m: float or None
        lower_bound: float or None (same value; kept for symmetry with
                     calibrate_drying_height)
        confidence: str ('partial-low' if any data, else 'none')
        observation_count: int (qualifying aground obs used)
        current_drying_height_m: float
        current_shallow_extra_depth_m: float
    """
    result = {
        "suggested_offset_m": None,
        "lower_bound": None,
        "confidence": "none",
        "observation_count": 0,
        "current_drying_height_m": None,
        "current_shallow_extra_depth_m": None,
        # v2.11 barometric correction of the calibration input (see
        # calibrate_drying_height). Uses the identical corrected height so base
        # drying and the offset stay consistent for a given observation.
        "pressure_corrected_count": 0,
        "pressure_correction_min_m": None,
        "pressure_correction_max_m": None,
    }

    if _preloaded is not None:
        mooring, observations, tide_events, _wind, classifications = _preloaded
    else:
        mooring, observations, tide_events, _wind, classifications = (
            load_classification_inputs(mooring_id)
        )
    if not mooring:
        return result

    try:
        current_drying = float(mooring.get("drying_height_m") or 0.0)
    except (TypeError, ValueError):
        current_drying = 0.0
    try:
        current_offset = float(mooring.get("shallow_extra_depth_m") or 0.0)
    except (TypeError, ValueError):
        current_offset = 0.0
    draught = mooring["draught_m"]

    result["current_drying_height_m"] = round(current_drying, 2)
    result["current_shallow_extra_depth_m"] = round(current_offset, 2)

    if not observations or not tide_events:
        return result

    from app.access_calc import interpolate_height_at_time, sounder_water_depth
    from app.config import get_barometric_enabled
    baro_enabled = get_barometric_enabled(False)
    corrections = []

    sounder_datum = mooring.get("sounder_datum") or "keel"

    implied_lower_bounds = []
    for cls in classifications:
        if cls["classification"] != "wind_offset":
            continue
        obs = cls["observation"]
        height = interpolate_height_at_time(obs["timestamp"], tide_events)
        if height is None:
            continue
        height, corr = _pressure_corrected_height(height, obs, baro_enabled)
        if corr != 0.0:
            corrections.append(corr)
        # Implied shallow-side drying at this observation, then the offset it
        # requires above the current base drying:
        #   aground  -> implied_drying = height - draught (the keel touched)
        #   sounding -> implied_drying = height - water_depth (bed measured)
        # offset >= implied_drying - base_drying. Non-positive implied offsets
        # are consistent with base drying alone and do not constrain it.
        if (obs.get("obs_type") or "binary") == "sounding":
            t_off = obs.get("transducer_offset_m")
            if t_off is None:
                t_off = mooring.get("transducer_offset_m") or 0.0
            water_depth = sounder_water_depth(
                obs.get("measured_depth_m"), sounder_datum, t_off, draught
            )
            if water_depth is None:
                continue
            implied = (height - water_depth) - current_drying
        else:
            implied = height - draught - current_drying
        if implied > 0:
            implied_lower_bounds.append(implied)

    result["observation_count"] = len(implied_lower_bounds)
    _summarize_corrections(result, corrections)

    if not implied_lower_bounds:
        return result

    suggested = max(implied_lower_bounds)  # tightest lower bound
    result["suggested_offset_m"] = round(suggested, 2)
    result["lower_bound"] = round(suggested, 2)
    # v1 uses aground-only data, which can only ever produce a lower bound.
    # Confidence stays at partial-low regardless of count.
    result["confidence"] = "partial-low"
    return result


# --- Calendar Events ---

def upsert_calendar_event(event: dict):
    """Insert or update a calendar event, respecting data source priority."""
    # Microsecond precision for updated_at to ensure ordering in rapid sequences.
    # Note: this intentionally uses .isoformat() (microseconds, +00:00 suffix)
    # rather than to_utc_str() (Z suffix, no microseconds) so that two events
    # written in the same second can still be ordered correctly. All updated_at
    # comparisons in cleanup_superseded_events use string comparison, which
    # works correctly provided the format is consistent (which it is, since all
    # updated_at values come through this single function).
    now = datetime.now(timezone.utc).isoformat()
    SOURCE_PRIORITY = {"ukho": 2, "harmonic": 1}

    with db_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM calendar_events WHERE event_uid = ?", (event["event_uid"],)
        ).fetchone()

        if existing:
            existing_priority = SOURCE_PRIORITY.get(existing["source"], 0)
            new_priority = SOURCE_PRIORITY.get(event["source"], 0)
            if new_priority < existing_priority:
                return  # Don't downgrade
            conn.execute("""
                UPDATE calendar_events SET hw_timestamp=?, hw_height_m=?, start_time=?,
                    end_time=?, source=?, title=?, wind_adjusted=?,
                    draught_m=?, drying_height_m=?, safety_margin_m=?, obs_calibrated=?,
                    wind_direction=?, wind_speed_ms=?, wind_offset_m=?,
                    always_accessible=?,
                    tender_start_time=?, tender_end_time=?,
                    tender_always_accessible=?, tender_min_depth_m=?,
                    updated_at=?
                WHERE event_uid=?
            """, (
                event["hw_timestamp"], event.get("hw_height_m"),
                event["start_time"], event["end_time"],
                event["source"], event["title"],
                event.get("wind_adjusted", 0),
                event.get("draught_m"), event.get("drying_height_m"),
                event.get("safety_margin_m"), event.get("obs_calibrated", 0),
                event.get("wind_direction"), event.get("wind_speed_ms"),
                event.get("wind_offset_m", 0),
                event.get("always_accessible", 0),
                event.get("tender_start_time"), event.get("tender_end_time"),
                event.get("tender_always_accessible", 0),
                event.get("tender_min_depth_m"),
                now, event["event_uid"]
            ))
        else:
            conn.execute("""
                INSERT INTO calendar_events (event_uid, mooring_id, hw_timestamp,
                    hw_height_m, start_time, end_time, source, title, wind_adjusted,
                    draught_m, drying_height_m, safety_margin_m, obs_calibrated,
                    wind_direction, wind_speed_ms, wind_offset_m, always_accessible,
                    tender_start_time, tender_end_time, tender_always_accessible,
                    tender_min_depth_m,
                    created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                event["event_uid"], event["mooring_id"],
                event["hw_timestamp"], event.get("hw_height_m"),
                event["start_time"], event["end_time"],
                event["source"], event["title"],
                event.get("wind_adjusted", 0),
                event.get("draught_m"), event.get("drying_height_m"),
                event.get("safety_margin_m"), event.get("obs_calibrated", 0),
                event.get("wind_direction"), event.get("wind_speed_ms"),
                event.get("wind_offset_m", 0),
                event.get("always_accessible", 0),
                event.get("tender_start_time"), event.get("tender_end_time"),
                event.get("tender_always_accessible", 0),
                event.get("tender_min_depth_m"),
                now, now
            ))


def get_calendar_events(mooring_id: int, start: str = None, end: str = None) -> list[dict]:
    """Get calendar events for a mooring, optionally filtered by date range."""
    with db_connection() as conn:
        query = "SELECT * FROM calendar_events WHERE mooring_id = ?"
        params = [mooring_id]
        if start:
            query += " AND hw_timestamp >= ?"
            params.append(start)
        if end:
            query += " AND hw_timestamp <= ?"
            params.append(end)
        query += " ORDER BY hw_timestamp"
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def delete_future_events(mooring_id: int, after: str):
    """Delete future events for recalculation after observation update."""
    with db_connection() as conn:
        conn.execute(
            "DELETE FROM calendar_events WHERE mooring_id = ? AND hw_timestamp > ?",
            (mooring_id, after)
        )


def delete_calendar_event(event_uid: str, mooring_id: int) -> int:
    """
    Delete one stored calendar event by cycle UID, scoped to its mooring.

    Used when a recompute finds that a stored window no longer exists, for
    example a high water that has dropped below the access threshold after a
    draught increase or a barometric shift (v2.11.1). Returns the number of
    rows deleted (0 or 1).
    """
    with db_connection() as conn:
        result = conn.execute(
            "DELETE FROM calendar_events WHERE event_uid = ? AND mooring_id = ?",
            (event_uid, mooring_id),
        )
        return result.rowcount


def delete_past_events_in_range(mooring_id: int, start_utc: str, end_utc: str,
                                before_utc: str) -> int:
    """
    Delete a mooring's stored windows whose high water is in [start_utc,
    end_utc) and which ended before before_utc (v2.12.0 seasonal pause).
    Used when a pause is cleared or its dates change, so past windows hidden
    by the pause do not reappear in the feed once the filter lifts. A window
    still open at before_utc is kept, so lifting a pause during a window
    shows it. Rows without an end time fall back to the high water. Bounds
    are to_utc_str strings, compared as strings like the other
    calendar_events queries. Returns the number of rows deleted.
    """
    with db_connection() as conn:
        cur = conn.execute(
            "DELETE FROM calendar_events WHERE mooring_id = ? AND hw_timestamp >= ? "
            "AND hw_timestamp < ? AND COALESCE(end_time, hw_timestamp) < ?",
            (mooring_id, start_utc, end_utc, before_utc),
        )
    return cur.rowcount


def cleanup_old_events(days: int = 14):
    """Remove calendar events with HW times older than the given number of days.
    Only cleans calendar_events (computed windows) and, since v2.11.1, the
    wind_checks recorded for those tides; tide_data is preserved for
    observation calibration and the historical Tides tab view."""
    cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(days=days))
    with db_connection() as conn:
        result = conn.execute(
            "DELETE FROM calendar_events WHERE hw_timestamp < ?", (cutoff,)
        )
        if result.rowcount:
            logger.info(f"Cleaned up {result.rowcount} calendar events older than {days} days")
        conn.execute("DELETE FROM wind_checks WHERE hw_timestamp < ?", (cutoff,))


def record_wind_check(mooring_id: int, event_uid: str, hw_timestamp: str,
                      wind_direction: str, wind_speed_ms: Optional[float]):
    """
    Record (or replace) the wind reading a grounding check took for one tide
    of one mooring (v2.11.1). Written by the wind job before it computes the
    window, so the outcome is kept even if that window is later removed.
    """
    with db_connection() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO wind_checks
               (mooring_id, event_uid, hw_timestamp, wind_direction,
                wind_speed_ms, checked_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (mooring_id, event_uid, hw_timestamp, wind_direction, wind_speed_ms,
             to_utc_str(datetime.now(timezone.utc))),
        )


def get_wind_checks(mooring_id: int) -> list[dict]:
    """All recorded wind checks for a mooring (v2.11.1), oldest tide first."""
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM wind_checks WHERE mooring_id = ? ORDER BY hw_timestamp",
            (mooring_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def cleanup_old_tide_data(days: int = 365):
    """
    Remove tide_data rows older than the given number of days.

    Default 365 days matches the rolling 12-month retention policy for the
    historical Tides tab view. tide_data is otherwise written-once-and-kept,
    so without this cleanup the table would grow unbounded.

    Note: observation calibration relies on having tide events that bracket
    each observation. If observations older than `days` exist, they will
    become un-matchable to tide data and will count as `unmatched` in
    calibration responses. With the default 12-month window this is a
    non-issue in practice - the calibrate functions only consider
    observations the user has recorded, and observations more than a year
    old are unlikely to be representative of current mooring conditions.
    """
    cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(days=days))
    with db_connection() as conn:
        result = conn.execute(
            "DELETE FROM tide_data WHERE timestamp < ?", (cutoff,)
        )
        if result.rowcount:
            logger.info(
                f"Cleaned up {result.rowcount} tide_data rows older than {days} days"
            )


# --- Harmonic Predictions ---
#
# Stores the harmonic model's predicted tide events for the next N days,
# regenerated daily by the scheduler. Two purposes:
#   1. Powers the 180-day Forecast view and the Langstone_Harmonic_180d.ics
#      feed without recomputing the harmonic model on every page load.
#   2. Preserves a record of past predictions so that, periodically, the
#      delta between predicted-on-day-X and actual-UKHO-on-day-X can be
#      analysed to refine the harmonic constants. Hence the per-row
#      generated_at column rather than overwriting on each daily run.
#
# Deduplication: the same physical tide computed by predict_events on
# different days produces timestamps that drift by seconds (the sampling
# grid is anchored at "now", which advances 24h+drift between daily
# runs). To collapse those drifting timestamps to one row per tide cycle
# in latest_only queries, each row is tagged with a cycle_number
# (= round(hours_since_2026-01-01 / 12.4167)). cycle_number is stable
# under drift of much less than half a cycle (several hours), so seconds
# of drift always map to the same cycle. The matching UNIQUE INDEX on
# (cycle_number, event_type, generated_at) enforces 'one row per
# (cycle, type) per write batch' at storage time as well as query time.
#
# This table is intentionally separate from tide_data:
#   - tide_data holds authoritative UKHO observations used by
#     observation calibration; harmonic predictions must NOT contaminate
#     the calibration inputs.
#   - get_ukho_tide_events / get_tide_events / load_classification_inputs
#     all query tide_data only and never see harmonic_predictions.

# Cycle-based deduplication for harmonic_predictions uses the shared helper
# app.config.compute_cycle_number, which reads the epoch and average cycle
# length from model_config.json (falling back to app.config.DEFAULT_CYCLE_EPOCH
# / DEFAULT_AVG_CYCLE_HOURS if the JSON is missing or malformed). The same
# constants back access_calc.generate_event_uid and ical_manager._tide_event_uid.
# Critically, these values ARE the dedup key for stored rows in
# harmonic_predictions.cycle_number; changing them invalidates every existing
# row's cycle assignment and must not be done without a database migration.


def _compute_cycle_number(timestamp_iso: str) -> int:
    """
    Compute the tide-cycle number for an ISO UTC timestamp, used as the
    deduplication key in harmonic_predictions. The same physical tide
    re-computed from a slightly different sample grid produces timestamps
    differing by seconds; the rounded cycle number is stable under such
    drift, making it a robust dedup key.

    Thin wrapper around app.config.compute_cycle_number so the dedup
    key matches what access_calc.generate_event_uid and
    ical_manager._tide_event_uid produce. Local function kept rather
    than calling the helper directly at every call site to preserve
    the documented module-level API.
    """
    return compute_cycle_number(timestamp_iso)


def store_harmonic_predictions(events: list[dict]) -> int:
    """
    Insert a batch of harmonic predictions, all tagged with the current
    UTC time as generated_at and with a derived cycle_number. Each input
    event is a dict with at least timestamp (ISO UTC string), height_m
    (float), event_type (string).

    Returns the count of rows the call attempted to insert. Conflicts on
    either UNIQUE constraint - the original (timestamp, event_type,
    generated_at) or the cycle-based (cycle_number, event_type,
    generated_at) index - are silently ignored. Under normal once-per-day
    operation no conflicts occur because each batch has a fresh generated_at.
    """
    if not events:
        return 0
    now = to_utc_str(datetime.now(timezone.utc))
    inserted = 0
    with db_connection() as conn:
        for ev in events:
            try:
                cycle = _compute_cycle_number(ev["timestamp"])
                conn.execute(
                    "INSERT OR IGNORE INTO harmonic_predictions "
                    "(timestamp, height_m, event_type, generated_at, cycle_number) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (ev["timestamp"], ev["height_m"], ev["event_type"], now, cycle),
                )
                inserted += 1
            except (sqlite3.IntegrityError, KeyError, ValueError) as e:
                logger.warning(f"Skipped malformed harmonic event: {e}")
    return inserted


def get_harmonic_predictions(start: str, end: str,
                              latest_only: bool = True) -> list[dict]:
    """
    Return harmonic predictions whose target timestamp falls in [start, end].

    With latest_only=True (default), returns only the most recently generated
    row for each (timestamp, event_type) pair. This is what the Forecast view
    and the 180d feed need - the freshest prediction available.

    With latest_only=False, returns every stored prediction including older
    versions for the same target time. Used for historical delta analysis
    (compare predictions made at various lead times against actual UKHO).
    """
    with db_connection() as conn:
        if latest_only:
            # Group by (cycle_number, event_type) so that the same physical
            # tide cycle, whose timestamps drift seconds-to-tens-of-seconds
            # between daily runs, collapses to a single row per group with
            # the freshest generated_at winning. SQLite's IS operator is
            # used in place of = so any legacy NULL cycle_number rows
            # (should not occur post-migration) self-group correctly.
            rows = conn.execute(
                "SELECT * FROM harmonic_predictions h1 "
                "WHERE timestamp >= ? AND timestamp <= ? "
                "AND generated_at = ("
                "  SELECT MAX(generated_at) FROM harmonic_predictions h2 "
                "  WHERE h2.cycle_number IS h1.cycle_number "
                "    AND h2.event_type = h1.event_type"
                ") "
                "ORDER BY timestamp",
                (start, end),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM harmonic_predictions "
                "WHERE timestamp >= ? AND timestamp <= ? "
                "ORDER BY timestamp, generated_at",
                (start, end),
            ).fetchall()
    return [dict(r) for r in rows]


def cleanup_old_harmonic_predictions(days: int = 365):
    """
    Remove harmonic_predictions rows whose target timestamp is older than
    the given number of days. Matches the tide_data retention policy.

    A prediction made today for a tide 200 days in the future will not be
    pruned until that target tide is itself >365 days in the past. This is
    intentional: while the prediction sits in the future, it remains useful
    as a forecast; once the tide has happened and a year has passed, the
    delta-vs-actual analysis is no longer relevant.
    """
    cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(days=days))
    with db_connection() as conn:
        result = conn.execute(
            "DELETE FROM harmonic_predictions WHERE timestamp < ?", (cutoff,)
        )
        if result.rowcount:
            logger.info(
                f"Cleaned up {result.rowcount} harmonic prediction rows "
                f"older than {days} days"
            )


def get_harmonic_residual_pairs(
    start: str, end: str
) -> list[dict]:
    """
    Return per-event paired residuals between harmonic predictions and
    UKHO actuals for the specified time range.

    Each returned dict represents one matched physical tide:

        {
            "cycle_number": int,
            "event_type": "HighWater" | "LowWater",
            "ukho_timestamp": ISO UTC string,
            "ukho_height_m": float,
            "harmonic_timestamp": ISO UTC string,
            "harmonic_height_m": float,
            "height_residual_m": float,   # predicted - actual
            "timing_residual_min": float,  # predicted - actual, minutes
        }

    Matching logic is identical to compute_harmonic_residuals: join on
    (cycle_number, event_type), freshest harmonic prediction per cycle,
    both sides Langstone-corrected. Sign convention matches
    scripts/calibrate_from_ukho_week.py (positive = over-predicts).

    Returns an empty list if no pairs match. Unmatched UKHO events are
    silently skipped (use compute_harmonic_residuals for match/unmatch
    counts).
    """
    ukho_events = get_ukho_tide_events(start, end)

    harm_query_start = to_utc_str(
        datetime.fromisoformat(start.replace("Z", "+00:00"))
        - timedelta(hours=7)
    )
    harm_query_end = to_utc_str(
        datetime.fromisoformat(end.replace("Z", "+00:00"))
        + timedelta(hours=7)
    )
    harm_events = get_harmonic_predictions(
        harm_query_start, harm_query_end, latest_only=True
    )

    harm_index: dict[tuple[int, str], dict] = {}
    for h in harm_events:
        cyc = h.get("cycle_number")
        if cyc is None:
            continue
        harm_index[(cyc, h["event_type"])] = h

    pairs: list[dict] = []
    for u in ukho_events:
        et = u["event_type"]
        if et not in ("HighWater", "LowWater"):
            continue
        u_cyc = _compute_cycle_number(u["timestamp"])
        h = harm_index.get((u_cyc, et))
        if h is None:
            continue
        try:
            u_dt = datetime.fromisoformat(
                u["timestamp"].replace("Z", "+00:00")
            )
            h_dt = datetime.fromisoformat(
                h["timestamp"].replace("Z", "+00:00")
            )
        except (ValueError, KeyError):
            continue
        pairs.append({
            "cycle_number": u_cyc,
            "event_type": et,
            "ukho_timestamp": u["timestamp"],
            "ukho_height_m": u["height_m"],
            "harmonic_timestamp": h["timestamp"],
            "harmonic_height_m": h["height_m"],
            "height_residual_m": round(h["height_m"] - u["height_m"], 3),
            "timing_residual_min": round(
                (h_dt - u_dt).total_seconds() / 60.0, 1
            ),
        })
    return pairs


def compute_harmonic_residuals(days: int = 30) -> dict:
    """
    Compare stored harmonic predictions against actual UKHO HW/LW events for
    the trailing `days` days, ending at "now". Returns aggregated residual
    statistics suitable for activity-log monitoring.

    Matching:
      - For each UKHO HW/LW event with timestamp in [now - days, now], find
        the freshest harmonic prediction sharing the same (cycle_number,
        event_type). cycle_number is the same epoch-anchored quantity used
        elsewhere in this module (round((hours_since_2026_01_01) / 12.4167)),
        so harmonic timestamps drifting by minutes from UKHO still match
        the same physical tide.
      - Both sides are Langstone-corrected at storage time:
          * harmonic_predictions stores rows already passed through
            secondary_port.apply_offset() in scheduler.daily_ukho_fetch.
          * tide_data stations are "langstone" (native, returned as-is by
            get_ukho_tide_events) or "portsmouth" (fallback, returned
            after offset). This function uses get_ukho_tide_events() so
            the Portsmouth fallback offset is applied transparently.
        Direct predicted-minus-actual differencing is therefore valid for
        both height and timing; no further correction is applied here.

    Sign convention:
      residual = predicted - actual
      Positive = harmonic over-predicts; negative = harmonic under-predicts.
      Matches the convention used by scripts/calibrate_from_ukho_week.py
      so that numbers reported here are directly comparable.

    Returns a dict shaped for the activity-log details JSON:
        {
            "window_days": int,
            "window_start": ISO UTC string,
            "window_end":   ISO UTC string,
            "matched":      total UKHO events with a harmonic match,
            "unmatched":    total UKHO events without a match,
            "hw": {"count": int, "height_mean": float, "height_rms": float,
                    "height_max_abs": float, "timing_mean_min": float,
                    "timing_rms_min": float, "timing_max_abs_min": float},
            "lw": { ... same shape ... },
        }

    Returns the dict with all-None numeric fields and zero counts if the
    window contains no matched pairs (e.g. first run, fresh database).
    Callers must handle the empty-window case rather than this function
    raising.
    """
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(days=days)
    start_str = to_utc_str(window_start)
    end_str = to_utc_str(now)

    # UKHO events in the window. get_ukho_tide_events() applies the
    # Portsmouth->Langstone offset for fallback rows, so the events are
    # always Langstone-equivalent regardless of which station provided them.
    ukho_events = get_ukho_tide_events(start_str, end_str)

    # Harmonic predictions covering the same window. Slightly widen the
    # query at both ends so a UKHO event near the edge whose harmonic
    # twin lies just outside [start, end] still matches. Half a tidal
    # cycle (~6.2h) on either side is generous and cheap.
    harm_query_start = to_utc_str(window_start - timedelta(hours=7))
    harm_query_end = to_utc_str(now + timedelta(hours=7))
    harm_events = get_harmonic_predictions(
        harm_query_start, harm_query_end, latest_only=True
    )

    # Index harmonic events by (cycle_number, event_type) for O(1) lookup.
    # cycle_number is populated for all post-migration rows; legacy NULL
    # rows are excluded (they cannot be matched and would skew counts).
    harm_index: dict[tuple[int, str], dict] = {}
    for h in harm_events:
        cyc = h.get("cycle_number")
        if cyc is None:
            continue
        harm_index[(cyc, h["event_type"])] = h

    hw_height_resid: list[float] = []
    lw_height_resid: list[float] = []
    hw_timing_resid_min: list[float] = []
    lw_timing_resid_min: list[float] = []
    matched = 0
    unmatched = 0

    for u in ukho_events:
        et = u["event_type"]
        if et not in ("HighWater", "LowWater"):
            continue
        u_cyc = _compute_cycle_number(u["timestamp"])
        h = harm_index.get((u_cyc, et))
        if h is None:
            unmatched += 1
            continue

        height_resid = h["height_m"] - u["height_m"]
        try:
            u_dt = datetime.fromisoformat(
                u["timestamp"].replace("Z", "+00:00")
            )
            h_dt = datetime.fromisoformat(
                h["timestamp"].replace("Z", "+00:00")
            )
            timing_resid_min = (h_dt - u_dt).total_seconds() / 60.0
        except (ValueError, KeyError):
            # Defensive: a malformed timestamp on either side should not
            # poison the whole window. Skip this pair, log nothing here
            # (caller logs aggregate stats), continue.
            unmatched += 1
            continue

        if et == "HighWater":
            hw_height_resid.append(height_resid)
            hw_timing_resid_min.append(timing_resid_min)
        else:
            lw_height_resid.append(height_resid)
            lw_timing_resid_min.append(timing_resid_min)
        matched += 1

    def _stats(height_vals: list[float], timing_vals: list[float]) -> dict:
        n = len(height_vals)
        if n == 0:
            return {
                "count": 0,
                "height_mean": None, "height_rms": None,
                "height_max_abs": None,
                "timing_mean_min": None, "timing_rms_min": None,
                "timing_max_abs_min": None,
            }
        h_mean = sum(height_vals) / n
        h_rms = (sum(x * x for x in height_vals) / n) ** 0.5
        h_max = max(abs(x) for x in height_vals)
        t_mean = sum(timing_vals) / n
        t_rms = (sum(x * x for x in timing_vals) / n) ** 0.5
        t_max = max(abs(x) for x in timing_vals)
        return {
            "count": n,
            "height_mean": round(h_mean, 3),
            "height_rms": round(h_rms, 3),
            "height_max_abs": round(h_max, 2),
            "timing_mean_min": round(t_mean, 1),
            "timing_rms_min": round(t_rms, 1),
            "timing_max_abs_min": round(t_max, 1),
        }

    return {
        "window_days": days,
        "window_start": start_str,
        "window_end": end_str,
        "matched": matched,
        "unmatched": unmatched,
        "hw": _stats(hw_height_resid, hw_timing_resid_min),
        "lw": _stats(lw_height_resid, lw_timing_resid_min),
    }


def cleanup_superseded_events(mooring_id: int):
    """
    Remove events that have been superseded by other events for the same
    tidal cycle. Handles both cross-source upgrades (harmonic to UKHO) and
    same-source duplicates from successive calculations.

    For events with HW times within 90 minutes of each other:
      - Different priority: lower-priority event is removed
      - Same priority: older event is removed (newer is preferred)
    """
    SOURCE_PRIORITY = {"ukho": 2, "harmonic": 1}

    events = get_calendar_events(mooring_id)
    if len(events) < 2:
        return

    from dateutil import parser as dtparse

    to_delete = set()
    for i, e1 in enumerate(events):
        if e1["event_uid"] in to_delete:
            continue
        for e2 in events[i + 1:]:
            if e2["event_uid"] in to_delete:
                continue
            if e1["event_uid"] == e2["event_uid"]:
                continue

            # Check if HW times are within 90 minutes (same tidal cycle)
            hw1 = dtparse.parse(e1["hw_timestamp"])
            hw2 = dtparse.parse(e2["hw_timestamp"])
            gap_minutes = abs((hw1 - hw2).total_seconds()) / 60

            if gap_minutes < 90:
                p1 = SOURCE_PRIORITY.get(e1["source"], 0)
                p2 = SOURCE_PRIORITY.get(e2["source"], 0)
                if p1 < p2:
                    to_delete.add(e1["event_uid"])
                elif p2 < p1:
                    to_delete.add(e2["event_uid"])
                else:
                    # Same priority: keep the most recently updated.
                    # If updated_at is identical (sub-second execution),
                    # keep the event with the later HW time (from newer data).
                    if e1["updated_at"] > e2["updated_at"]:
                        to_delete.add(e2["event_uid"])
                    elif e2["updated_at"] > e1["updated_at"]:
                        to_delete.add(e1["event_uid"])
                    else:
                        # Tiebreaker: later HW timestamp is from newer data
                        if e1["hw_timestamp"] >= e2["hw_timestamp"]:
                            to_delete.add(e2["event_uid"])
                        else:
                            to_delete.add(e1["event_uid"])

    if to_delete:
        with db_connection() as conn:
            for uid in to_delete:
                conn.execute(
                    "DELETE FROM calendar_events WHERE event_uid = ? AND mooring_id = ?",
                    (uid, mooring_id)
                )


# --- Wind Observations ---

def store_wind_observation(timestamp: str, direction_deg: float,
                           direction_compass: str, speed_ms: float, source: str = "owm"):
    """Store an observed wind reading."""
    now = to_utc_str(datetime.now(timezone.utc))
    with db_connection() as conn:
        conn.execute("""
            INSERT INTO wind_observations (timestamp, direction_deg, direction_compass,
                                           speed_ms, source, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(timestamp, source) DO UPDATE SET
                direction_deg = excluded.direction_deg,
                direction_compass = excluded.direction_compass,
                speed_ms = excluded.speed_ms,
                fetched_at = excluded.fetched_at
        """, (timestamp, direction_deg, direction_compass, speed_ms, source, now))


def get_latest_wind(before: str = None) -> Optional[dict]:
    """Get the most recent wind observation, optionally before a given time."""
    with db_connection() as conn:
        if before:
            row = conn.execute(
                "SELECT * FROM wind_observations WHERE timestamp <= ? ORDER BY timestamp DESC LIMIT 1",
                (before,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM wind_observations ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
    return dict(row) if row else None


def get_wind_observations_in_range(start: str, end: str) -> list[dict]:
    """
    Return all wind observations with timestamps between start and end
    (inclusive, ISO strings). Used by the observation classifier to match
    aground observations against historical HW+4h wind samples.
    """
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM wind_observations "
            "WHERE timestamp >= ? AND timestamp <= ? "
            "ORDER BY timestamp",
            (start, end)
        ).fetchall()
    return [dict(r) for r in rows]


# --- Pressure History (durable measured-pressure archive) ---
#
# Stores measured atmospheric (sea-level) pressure readings at ~15-min
# intervals. Each row is one OWM observation written by the conditions
# refresh job. Two consumers with different retention needs share it:
#
#   1. The Current Conditions pressure-trend panel, which only ever queries
#      the last few hours (get_pressure_history).
#   2. Observation calibration (v2.11), which reads the measured pressure at
#      an arbitrary past observation time (get_pressure_at) so the tide height
#      used to back out the mooring's static drying height can be corrected to
#      the ACTUAL barometric conditions at that moment, not average pressure.
#
# Consumer (2) makes this a durable archive rather than a rolling 24-h buffer:
# an observation logged (or backfilled) days after the fact must still find the
# pressure that applied when it was made. Rows are tiny (~35k/year) so the
# retention horizon is generous (PRESSURE_ARCHIVE_RETENTION_DAYS in
# app/conditions.py); pruning exists only to bound unbounded growth. The
# instantaneous forecast-based correction used by the feeds lives elsewhere
# (pressure_forecast); this table is measured history, used for calibration.

def store_pressure_reading(timestamp: str, pressure_hpa: float) -> None:
    """Store a single pressure reading. Duplicate timestamps are ignored."""
    with db_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO pressure_history (timestamp, pressure_hpa) "
            "VALUES (?, ?)",
            (timestamp, pressure_hpa),
        )


def get_pressure_history(hours: int = 4) -> list[dict]:
    """
    Return pressure readings from the last N hours, oldest first.
    Default 4 hours gives comfortable margin for the 3-hour trend window.
    """
    cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(hours=hours))
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT timestamp, pressure_hpa FROM pressure_history "
            "WHERE timestamp >= ? ORDER BY timestamp",
            (cutoff,)
        ).fetchall()
    return [dict(r) for r in rows]


def cleanup_old_pressure_history(hours: int = 24) -> None:
    """
    Remove pressure readings older than the given number of hours.

    Since v2.11 the caller (the conditions refresh) passes a multi-year horizon
    so this table serves as the durable measured-pressure archive read by
    observation calibration; the default here stays small only for callers that
    explicitly want a short prune. See the module comment above and
    PRESSURE_ARCHIVE_RETENTION_DAYS in app/conditions.py.
    """
    cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(hours=hours))
    with db_connection() as conn:
        conn.execute(
            "DELETE FROM pressure_history WHERE timestamp < ?", (cutoff,)
        )


def get_pressure_at(timestamp, max_gap_minutes: float = 90.0) -> Optional[float]:
    """
    Return the measured sea-level pressure (hPa) at an arbitrary past time,
    read from the pressure_history archive.

    The value is linearly interpolated between the two bracketing readings when
    both lie within ``max_gap_minutes`` of the target; when only one side is
    within tolerance (target at the edge of coverage, or a one-sided gap) that
    nearest reading is used; when neither side has a reading within tolerance
    (target outside coverage, or inside a gap wider than the tolerance) None is
    returned. Callers treat None as "pressure unknown" and fall back to the
    uncorrected (pressure-blind) height, never extrapolating.

    ``timestamp`` may be an ISO-Z string or a datetime; it is normalised to the
    stored 'YYYY-MM-DDTHH:MM:SSZ' form so string comparison against the stored
    column orders chronologically.
    """
    try:
        target_dt = timestamp if isinstance(timestamp, datetime) else dtparse_iso(timestamp)
    except (ValueError, TypeError):
        return None
    if target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=timezone.utc)
    target_str = to_utc_str(target_dt)
    max_gap_s = max_gap_minutes * 60.0

    with db_connection() as conn:
        lo = conn.execute(
            "SELECT timestamp, pressure_hpa FROM pressure_history "
            "WHERE timestamp <= ? ORDER BY timestamp DESC LIMIT 1",
            (target_str,),
        ).fetchone()
        hi = conn.execute(
            "SELECT timestamp, pressure_hpa FROM pressure_history "
            "WHERE timestamp >= ? ORDER BY timestamp ASC LIMIT 1",
            (target_str,),
        ).fetchone()

    def _within(row):
        """(row, gap_seconds) if the row is within tolerance, else None."""
        if row is None:
            return None
        try:
            row_dt = dtparse_iso(row["timestamp"])
        except (ValueError, TypeError):
            return None
        gap = abs((row_dt - target_dt).total_seconds())
        return (row, gap) if gap <= max_gap_s else None

    lo_ok = _within(lo)
    hi_ok = _within(hi)

    # Exact hit or both endpoints coincide -> that reading.
    if lo is not None and hi is not None and lo["timestamp"] == hi["timestamp"]:
        return float(lo["pressure_hpa"])

    if lo_ok and hi_ok:
        lo_dt = dtparse_iso(lo["timestamp"])
        hi_dt = dtparse_iso(hi["timestamp"])
        span = (hi_dt - lo_dt).total_seconds()
        if span <= 0:
            return float(lo["pressure_hpa"])
        frac = (target_dt - lo_dt).total_seconds() / span
        return float(lo["pressure_hpa"]) + (
            float(hi["pressure_hpa"]) - float(lo["pressure_hpa"])
        ) * frac

    # Only one side within tolerance -> nearest-neighbour.
    if lo_ok:
        return float(lo["pressure_hpa"])
    if hi_ok:
        return float(hi["pressure_hpa"])
    return None


def backfill_observation_pressure(max_gap_minutes: float = 90.0) -> dict:
    """
    Populate observations.pressure_hpa for rows that lack it, reading each
    observation's measured pressure from the durable pressure_history archive
    (get_pressure_at). Only NULL rows are touched, so this is idempotent and
    never overwrites a value frozen at entry time.

    An observation only gets a pressure if the archive covered its time; rows
    whose time predates the archive (or falls in a gap wider than the tolerance)
    stay NULL and remain pressure-blind in calibration. Returns a summary:
    {"scanned", "updated", "still_missing"}.

    The archive reads happen outside any write transaction (targets are
    collected first) so no connection is nested inside another.
    """
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT id, timestamp FROM observations WHERE pressure_hpa IS NULL"
        ).fetchall()
        targets = [(r["id"], r["timestamp"]) for r in rows]

    updates = []
    for obs_id, ts in targets:
        p = get_pressure_at(ts, max_gap_minutes=max_gap_minutes)
        if p is not None:
            updates.append((p, obs_id))

    if updates:
        with db_connection() as conn:
            conn.executemany(
                "UPDATE observations SET pressure_hpa = ? WHERE id = ?", updates
            )

    return {
        "scanned": len(targets),
        "updated": len(updates),
        "still_missing": len(targets) - len(updates),
    }


# --- Pressure Forecast (v2.9) ---
#
# Stores the OWM 5-day/3-hourly forecast steps used by the barometric
# correction. Unlike pressure_history (past observations for the trend
# panel), each row here is a FUTURE target time with the forecast pressure
# for it, plus the fetch time so the provider can apply a staleness gate.
#
# Refreshed once per day by daily_ukho_fetch. Latest-fetch-wins per target
# time: OWM returns steps on a fixed 3-hour UTC grid, so each daily fetch
# overwrites the overlapping targets with the fresher forecast and extends
# the horizon. Past target times are pruned. This table is store-only until
# the barometric read/feed paths consume it; nothing here feeds the tide
# tables or the calibration corpus.

def store_pressure_forecast(steps: list[dict], fetched_at: str) -> int:
    """
    Store forecast pressure steps, latest-fetch-wins per target time.

    Each step is ``{"timestamp": ISO-Z, "pressure_hpa": float}``. A newer
    fetch for the same target time overwrites the older row, so the freshest
    forecast for a given future time is always the one retained. Returns the
    number of steps written.
    """
    if not steps:
        return 0
    rows = [(s["timestamp"], float(s["pressure_hpa"]), fetched_at) for s in steps]
    with db_connection() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO pressure_forecast "
            "(target_time, pressure_hpa, fetched_at) VALUES (?, ?, ?)",
            rows,
        )
    return len(rows)


def get_pressure_forecast() -> list[dict]:
    """
    Return all stored forecast steps, earliest target first. Each dict has
    target_time, pressure_hpa, and fetched_at. Consumed by the barometric
    pressure provider (app.barometric.make_pressure_provider).
    """
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT target_time, pressure_hpa, fetched_at FROM pressure_forecast "
            "ORDER BY target_time"
        ).fetchall()
    return [dict(r) for r in rows]


def cleanup_old_pressure_forecast(hours: int = 6) -> None:
    """
    Remove forecast steps whose target time is more than N hours in the past.

    A small past margin (default 6 h) is kept so an interpolation for an event
    near 'now' still has a bracketing step on the trailing side.
    """
    cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(hours=hours))
    with db_connection() as conn:
        conn.execute(
            "DELETE FROM pressure_forecast WHERE target_time < ?", (cutoff,)
        )


# --- Activity Log ---

def log_activity(event_type: str, message: str, severity: str = "info",
                 scope: str = "system", mooring_id: Optional[int] = None,
                 details: Optional[dict] = None):
    """
    Record an activity log entry.

    Args:
        event_type: Machine-readable event identifier (e.g., 'ukho_fetch')
        message: Human-readable summary
        severity: 'info' | 'success' | 'warning' | 'error'
        scope: 'system' or 'mooring'
        mooring_id: Required if scope='mooring'
        details: Optional dict of structured metadata (stored as JSON)
    """
    now = to_utc_str(datetime.now(timezone.utc))
    details_json = json.dumps(details) if details else None
    try:
        with db_connection() as conn:
            conn.execute("""
                INSERT INTO activity_log (timestamp, scope, mooring_id, severity,
                                           event_type, message, details)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (now, scope, mooring_id, severity, event_type, message, details_json))
    except Exception as e:
        # Never let logging failures break the caller
        logger.warning(f"Failed to write activity log: {e}")


def get_activity_log(scope: Optional[str] = None, mooring_id: Optional[int] = None,
                     event_type: Optional[str] = None, severity: Optional[str] = None,
                     limit: int = 500) -> list[dict]:
    """Query the activity log with optional filters, newest first."""
    query = "SELECT * FROM activity_log WHERE 1=1"
    params = []
    if scope:
        query += " AND scope = ?"
        params.append(scope)
    if mooring_id is not None:
        query += " AND mooring_id = ?"
        params.append(mooring_id)
    if event_type:
        query += " AND event_type = ?"
        params.append(event_type)
    if severity:
        query += " AND severity = ?"
        params.append(severity)
    query += " ORDER BY timestamp DESC LIMIT ?"
    params.append(limit)

    with db_connection() as conn:
        rows = conn.execute(query, params).fetchall()

    result = []
    for row in rows:
        d = dict(row)
        if d.get("details"):
            try:
                d["details"] = json.loads(d["details"])
            except (json.JSONDecodeError, TypeError):
                pass
        result.append(d)
    return result


def prune_activity_log(system_days: int = 30, mooring_days: int = 7):
    """
    Remove activity log entries older than retention policies.
    System-scope entries kept for 30 days by default; mooring-scope for 7.
    """
    system_cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(days=system_days))
    mooring_cutoff = to_utc_str(datetime.now(timezone.utc) - timedelta(days=mooring_days))
    with db_connection() as conn:
        result_sys = conn.execute(
            "DELETE FROM activity_log WHERE scope = 'system' AND timestamp < ?",
            (system_cutoff,)
        )
        result_moor = conn.execute(
            "DELETE FROM activity_log WHERE scope = 'mooring' AND timestamp < ?",
            (mooring_cutoff,)
        )
        total = result_sys.rowcount + result_moor.rowcount
        if total:
            logger.info(
                f"Pruned activity log: {result_sys.rowcount} system, "
                f"{result_moor.rowcount} mooring entries"
            )
