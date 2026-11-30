"""
Seasonal calendar pause tests (v2.12.0).

Covers the pause rules (inclusive local dates, DST, the UK date), storage
and migration, Save validation and group semantics, the feed filter and
reason event, wind sampling, automatic clearing and the purge of past
windows.

Network calls are stubbed as in test_feed_integrity: UKHO
(app.ukho.fetch_tidal_events), OWM wind (app.wind.fetch_current_wind), the
OWM pressure forecast and harmonic synthesis. The barometric master is off.
"""

import asyncio
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest
from icalendar import Calendar

from app.config import to_utc_str


PIN = "123456"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _tides(start_hours_ago: float = 40, count: int = 40) -> list[dict]:
    """Alternating LW 0.5 m / HW 4.5 m events 6h13m apart."""
    out = []
    t = NOW - timedelta(hours=start_hours_ago)
    for i in range(count):
        out.append({
            "timestamp": to_utc_str(t),
            "height_m": [0.5, 4.5][i % 2],
            "event_type": ["LowWater", "HighWater"][i % 2],
        })
        t += timedelta(hours=6, minutes=13)
    return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temp DB and feed dir, stubbed network, barometric master off."""
    import app.config as config
    import app.database as database
    import app.harmonic as harmonic
    import app.ical_manager as ical
    import app.pin as pin
    import app.scheduler as sched
    import app.ukho as ukho
    import app.wind as wind

    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FEEDS_DIR", tmp_path / "feeds")
    monkeypatch.setattr(ical, "FEEDS_DIR", tmp_path / "feeds")
    monkeypatch.setattr(pin, "PIN_HASH_SALT", "test-salt")
    monkeypatch.setattr(config, "get_barometric_enabled", lambda default=False: False)
    monkeypatch.setattr(harmonic, "predict_events", lambda *a, **k: [])

    async def no_pressure():
        return []

    monkeypatch.setattr(wind, "fetch_pressure_forecast", no_pressure)
    database.init_db()

    state = {"events": _tides(), "wind_calls": 0}

    async def fake_ukho(*a, **k):
        return state["events"], "0066"

    async def fake_wind():
        state["wind_calls"] += 1
        return {
            "timestamp": to_utc_str(datetime.now(timezone.utc)),
            "direction_deg": 90.0, "direction_compass": "E", "speed_ms": 10.0,
        }

    monkeypatch.setattr(ukho, "fetch_tidal_events", fake_ukho)
    monkeypatch.setattr(wind, "fetch_current_wind", fake_wind)
    database.store_tide_events(state["events"], source="ukho", station="langstone")
    state["db"] = database
    yield state
    sched._purge_wind_jobs()


def _save(env, mooring_id=1, **overrides):
    cfg = {
        "mooring_id": mooring_id, "boat_name": "", "draught_m": 1.0,
        "drying_height_m": 2.0, "safety_margin_m": 0.3,
        "wind_offset_enabled": 1, "shallow_direction": "W",
        "shallow_extra_depth_m": 0.5, "calendar_enabled": 1,
    }
    cfg.update(overrides)
    env["db"].save_mooring(cfg)
    return cfg


def _set_pause(env, start: date, end: date, note: str = "", mooring_id=1):
    """Store a pause directly, bypassing Save validation (e.g. an expired one)."""
    m = env["db"].get_mooring(mooring_id)
    env["db"].save_mooring(dict(
        m, season_pause_start=start.isoformat(), season_pause_end=end.isoformat(),
        season_pause_note=note,
    ))


def _daily():
    import app.scheduler as sched
    asyncio.run(sched.daily_ukho_fetch())


def _today():
    from app.season_pause import today_local
    return today_local()


def _local(ts: str) -> date:
    from app.season_pause import hw_local_date
    return hw_local_date(ts)


def _feed(mooring_id=1) -> Calendar:
    from app.ical_manager import generate_feed_for_mooring
    return Calendar.from_ical(generate_feed_for_mooring(mooring_id).read_bytes())


def _feed_uids(mooring_id=1) -> set:
    return {str(e.get("uid")) for e in _feed(mooring_id).walk("VEVENT")}


def _client(env, mooring_id=1):
    from fastapi.testclient import TestClient
    import app.main as main
    from app.pin import hash_pin

    env["db"].set_mooring_pin_hash(mooring_id, hash_pin(PIN))
    return TestClient(main.app), {"X-Mooring-PIN": PIN}


def _post(env, client, headers, **fields):
    body = dict(env["db"].get_mooring(1))
    body.pop("pin_hash", None)
    body.update(fields)
    return client.post("/api/moorings", headers=headers, json=body)


def _post_without_pause_keys(env, client, headers, **fields):
    body = {k: v for k, v in env["db"].get_mooring(1).items()
            if k != "pin_hash" and not k.startswith("season_pause_")}
    body.update(fields)
    return client.post("/api/moorings", headers=headers, json=body)


def _latest_log(env, event_type):
    rows = [r for r in env["db"].get_activity_log(event_type=event_type)]
    return max(rows, key=lambda r: r["id"]) if rows else None


def _rows(env, mooring_id=1):
    return env["db"].get_calendar_events(mooring_id)


def _ended(r, now_str) -> bool:
    """The purge rule: a window counts as past once it has ended."""
    return (r["end_time"] or r["hw_timestamp"]) < now_str


# --- 1 to 3: pause rules ------------------------------------------------------

def test_bounds_are_inclusive_local_dates():
    from app.season_pause import hw_in_pause

    m = {"mooring_id": 1, "season_pause_start": "2026-12-01",
         "season_pause_end": "2026-12-10"}
    assert not hw_in_pause(m, "2026-11-30T23:59:00Z")
    assert hw_in_pause(m, "2026-12-01T00:00:00Z")
    assert hw_in_pause(m, "2026-12-10T23:30:00Z")  # late on the end date
    assert not hw_in_pause(m, "2026-12-11T00:10:00Z")  # first HW after it


def test_bounds_follow_the_clock_changes():
    from app.season_pause import hw_in_pause, utc_bounds

    # Clocks go back at 02:00 BST on 25 Oct 2026, forward at 01:00 GMT on
    # 28 Mar 2027.
    assert utc_bounds(date(2026, 10, 25), date(2026, 10, 25)) == (
        "2026-10-24T23:00:00Z", "2026-10-26T00:00:00Z")
    assert utc_bounds(date(2027, 3, 28), date(2027, 3, 28)) == (
        "2027-03-28T00:00:00Z", "2027-03-28T23:00:00Z")
    for start, end in ((date(2026, 10, 25), date(2026, 10, 25)),
                       (date(2027, 3, 28), date(2027, 3, 28))):
        m = {"mooring_id": 1, "season_pause_start": start.isoformat(),
             "season_pause_end": end.isoformat()}
        lo, hi = utc_bounds(start, end)
        t = datetime.combine(start - timedelta(days=1), datetime.min.time(),
                             tzinfo=timezone.utc)
        for _ in range(3 * 24 * 6):  # every 10 minutes over three days
            ts = to_utc_str(t)
            # The feed filter (local date) and the purge (UTC string range)
            # must agree on every timestamp.
            assert hw_in_pause(m, ts) == (lo <= ts < hi), ts
            t += timedelta(minutes=10)


def test_today_is_the_uk_date_not_the_utc_date():
    from app.season_pause import today_local

    # 00:30 BST on 1 July is still 30 June in UTC.
    instant = datetime(2026, 6, 30, 23, 30, tzinfo=timezone.utc)
    assert instant.date() == date(2026, 6, 30)
    assert today_local(instant) == date(2026, 7, 1)


# --- 4 to 6: storage, Save semantics, validation -------------------------------

def test_migration_adds_the_columns(tmp_path, monkeypatch):
    import app.config as config
    import app.database as database

    db_path = tmp_path / "old.db"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    conn = sqlite3.connect(db_path)
    conn.execute("""CREATE TABLE moorings (
        mooring_id INTEGER PRIMARY KEY, boat_name TEXT DEFAULT '',
        draught_m REAL NOT NULL DEFAULT 1.0, drying_height_m REAL NOT NULL DEFAULT 2.0,
        safety_margin_m REAL NOT NULL DEFAULT 0.3,
        timezone TEXT NOT NULL DEFAULT 'Europe/London',
        wind_offset_enabled INTEGER DEFAULT 0, shallow_direction TEXT DEFAULT '',
        shallow_extra_depth_m REAL DEFAULT 0.0, calendar_enabled INTEGER DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("INSERT INTO moorings (mooring_id, created_at, updated_at) "
                 "VALUES (7, 'x', 'x')")
    conn.commit()
    conn.close()

    database.init_db()
    m = database.get_mooring(7)
    assert m["season_pause_start"] is None
    assert m["season_pause_end"] is None
    assert m["season_pause_note"] == ""


def test_save_group_semantics(env):
    _save(env)
    client, headers = _client(env)
    start, end = _today() + timedelta(days=2), _today() + timedelta(days=9)

    resp = _post(env, client, headers, season_pause_start=start.isoformat(),
                 season_pause_end=end.isoformat(), season_pause_note="  Lifted\n out ")
    assert resp.status_code == 200
    assert resp.json()["season_pause_note"] == "Lifted out"

    # No pause keys (an older browser tab): the stored pause is kept.
    resp = _post_without_pause_keys(env, client, headers, draught_m=1.1)
    assert resp.status_code == 200
    m = env["db"].get_mooring(1)
    assert (m["season_pause_start"], m["season_pause_end"], m["season_pause_note"]) == (
        start.isoformat(), end.isoformat(), "Lifted out")
    assert m["draught_m"] == 1.1

    # Empty dates clear the pause and its reason.
    resp = _post(env, client, headers, season_pause_start="", season_pause_end="",
                 season_pause_note="still here")
    assert resp.status_code == 200
    m = env["db"].get_mooring(1)
    assert (m["season_pause_start"], m["season_pause_end"], m["season_pause_note"]) == (
        None, None, "")


@pytest.mark.parametrize("fields", [
    {"season_pause_start": "2099-01-01", "season_pause_end": ""},
    {"season_pause_start": "", "season_pause_end": "2099-01-01"},
    {"season_pause_start": "01/12/2099", "season_pause_end": "2099-12-31"},
    {"season_pause_start": "2099-02-30", "season_pause_end": "2099-03-01"},
    {"season_pause_start": "2099-03-01", "season_pause_end": "2099-02-01"},
    {"season_pause_start": "2020-01-01", "season_pause_end": "2020-01-02"},
    {"season_pause_start": "2099-01-01", "season_pause_end": "2100-01-02"},
    {"season_pause_start": "2099-01-01", "season_pause_end": "2099-01-02",
     "season_pause_note": "MARKER" + "x" * 60},
])
def test_each_validation_rule_rejects_without_echoing(env, fields):
    _save(env)
    client, headers = _client(env)
    fields.setdefault("season_pause_note", "")
    resp = _post(env, client, headers, **fields)
    assert resp.status_code == 400
    detail = str(resp.json()["detail"])
    for v in fields.values():
        if v:
            assert v not in detail
    assert env["db"].get_mooring(1)["season_pause_start"] is None


def test_span_of_366_days_is_accepted(env):
    _save(env)
    client, headers = _client(env)
    start = _today() + timedelta(days=1)
    resp = _post(env, client, headers, season_pause_start=start.isoformat(),
                 season_pause_end=(start + timedelta(days=365)).isoformat(),
                 season_pause_note="x" * 60)
    assert resp.status_code == 200


def test_unchanged_expired_pause_is_treated_as_a_clear(env):
    _save(env)
    start, end = _today() - timedelta(days=5), _today() - timedelta(days=1)
    _set_pause(env, start, end, "Lifted out")
    client, headers = _client(env)
    resp = _post(env, client, headers)  # sends the stored (expired) dates back
    assert resp.status_code == 200
    m = env["db"].get_mooring(1)
    assert (m["season_pause_start"], m["season_pause_end"], m["season_pause_note"]) == (
        None, None, "")
    assert _latest_log(env, "season_pause")["details"]["action"] == "cleared_by_user"


# --- 7 and 8: feed ------------------------------------------------------------

def test_feed_hides_in_range_rows_and_keeps_the_others(env):
    _save(env)
    _daily()
    rows = [r for r in _rows(env) if r["start_time"] and r["end_time"]]
    dates = sorted({_local(r["hw_timestamp"]) for r in rows})
    assert len(dates) >= 4
    start, end = dates[1], dates[2]
    _set_pause(env, start, end)
    uids = _feed_uids()
    for r in rows:
        in_range = start <= _local(r["hw_timestamp"]) <= end
        assert (r["event_uid"] in uids) != in_range, r["hw_timestamp"]


def test_reason_event_only_from_the_start_date(env):
    _save(env, boat_name="Kerry")
    tomorrow = _today() + timedelta(days=1)
    _set_pause(env, tomorrow, tomorrow + timedelta(days=10), "Lifted out")
    assert not any(u.startswith("season-pause-") for u in _feed_uids())

    today = _today()
    _set_pause(env, today, today + timedelta(days=10), "Lifted out")
    events = {str(e.get("uid")): e for e in _feed().walk("VEVENT")}
    uid = f"season-pause-m001-{today.strftime('%Y%m%d')}@langstone"
    ev = events[uid]
    assert str(ev.get("summary")) == "⚓ Kerry - Lifted out"
    assert ev.decoded("dtstart") == today
    assert ev.decoded("dtend") == today + timedelta(days=11)
    assert str(ev.get("transp")) == "TRANSPARENT"
    assert "Access windows resume from" in str(ev.get("description"))

    # Reason and end date edits keep the UID; a start-date edit replaces it.
    _set_pause(env, today, today + timedelta(days=20), "Ashore for winter")
    assert uid in _feed_uids()
    _set_pause(env, today - timedelta(days=1), today + timedelta(days=20), "Ashore")
    uids = _feed_uids()
    assert uid not in uids
    assert f"season-pause-m001-{(today - timedelta(days=1)).strftime('%Y%m%d')}@langstone" in uids


def test_no_reason_means_no_reason_event_and_empty_feed_stays_valid(env):
    _save(env)
    _daily()
    today = _today()
    _set_pause(env, today - timedelta(days=3), today + timedelta(days=30))
    cal = _feed()
    assert list(cal.walk("VEVENT")) == []
    assert [c.name for c in cal.subcomponents] == ["VTIMEZONE"]
    vtz = cal.subcomponents[0]
    assert str(vtz.get("tzid")) == "Europe/London"
    blocks = [(c.name, c.decoded("tzoffsetfrom"), c.decoded("tzoffsetto"), c.decoded("dtstart"))
              for c in vtz.subcomponents]
    assert {b[0] for b in blocks} == {"STANDARD", "DAYLIGHT"}
    for name, off_from, off_to, start in blocks:
        bst, gmt = timedelta(hours=1), timedelta(0)
        assert (off_from, off_to) == ((gmt, bst) if name == "DAYLIGHT" else (bst, gmt))
        assert start.tzinfo is None  # local time, as RFC 5545 requires
        assert start.weekday() == 6 and start.month in (3, 10)
    years = {b[3].year for b in blocks}
    assert _today().year in years


def test_past_rows_stay_hidden_after_the_end_date_until_cleared(env):
    _save(env)
    _daily()
    yesterday = _today() - timedelta(days=1)
    past = [r for r in _rows(env) if _local(r["hw_timestamp"]) == yesterday
            and r["start_time"] and r["end_time"]]
    assert past, "fixture should store windows for yesterday"
    _set_pause(env, yesterday - timedelta(days=1), yesterday)
    uids = _feed_uids()
    assert not any(r["event_uid"] in uids for r in past)


# --- 9 and 10: wind sampling ---------------------------------------------------

def test_no_wind_job_for_a_paused_high_water(env):
    from app.scheduler import ensure_wind_jobs_scheduled

    _save(env)
    all_jobs = ensure_wind_jobs_scheduled()
    targets = sorted({j["next_hw"] for j in all_jobs})
    dates = sorted({_local(t) for t in targets})
    assert len(dates) >= 3
    start, end = dates[0], dates[1]
    _set_pause(env, start, end)

    jobs = ensure_wind_jobs_scheduled()
    assert jobs and all(not (start <= _local(j["next_hw"]) <= end) for j in jobs)
    # The first high water after the pause is still sampled, although its
    # grounding (the ebb before it) falls inside the pause.
    first_after = min(t for t in targets if _local(t) > end)
    job = next(j for j in jobs if j["next_hw"] == first_after)
    assert _local(job["grounding"]) <= end


def test_wind_job_for_a_paused_target_makes_no_owm_call(env):
    import app.scheduler as sched

    _save(env)
    hw = min(e["timestamp"] for e in env["events"]
             if e["event_type"] == "HighWater" and e["timestamp"] > to_utc_str(NOW))
    _set_pause(env, _local(hw), _local(hw))
    asyncio.run(sched.wind_observation_job(1, hw))
    assert env["wind_calls"] == 0
    assert env["db"].get_wind_checks(1) == []


def test_manual_wind_check_returns_409_when_the_next_hw_is_paused(env):
    _save(env)
    client, headers = _client(env)
    today = _today()
    _set_pause(env, today, today + timedelta(days=10))
    resp = client.post("/api/moorings/1/wind-check/run", headers=headers)
    assert resp.status_code == 409
    assert env["wind_calls"] == 0


# --- 11 to 16: clearing, purge, background refresh -----------------------------

def test_expiry_clears_purges_and_resumes_the_feed(env):
    from app.scheduler import expire_season_pauses

    _save(env)
    _daily()
    yesterday = _today() - timedelta(days=1)
    start = yesterday - timedelta(days=1)
    _set_pause(env, start, yesterday, "Lifted out")
    now_str = to_utc_str(datetime.now(timezone.utc))
    in_range = [r for r in _rows(env) if start <= _local(r["hw_timestamp"]) <= yesterday
                and _ended(r, now_str)]
    assert in_range

    cleared = expire_season_pauses()
    assert [c["mooring_id"] for c in cleared] == [1]
    m = env["db"].get_mooring(1)
    assert (m["season_pause_start"], m["season_pause_end"], m["season_pause_note"]) == (
        None, None, "")
    remaining = {r["event_uid"] for r in _rows(env)}
    assert not any(r["event_uid"] in remaining for r in in_range)
    uids = _feed_uids()
    assert not any(u.startswith("season-pause-") for u in uids)
    future = [r for r in _rows(env) if r["start_time"] and r["end_time"]
              and r["hw_timestamp"] > to_utc_str(NOW)]
    assert future and all(r["event_uid"] in uids for r in future)
    entry = _latest_log(env, "season_pause")
    assert entry["details"]["action"] == "cleared_automatically"
    assert entry["details"]["purged_rows"] == len(in_range)


def test_expiry_runs_when_the_ukho_fetch_returns_nothing(env):
    _save(env)
    _set_pause(env, _today() - timedelta(days=4), _today() - timedelta(days=1))
    env["events"].clear()  # the stub now returns no events
    _daily()
    assert env["db"].get_mooring(1)["season_pause_start"] is None


def test_expiry_does_not_clear_a_pause_replaced_meanwhile(env):
    from app.database import clear_season_pause

    _save(env)
    _set_pause(env, _today() + timedelta(days=1), _today() + timedelta(days=2))
    old = (_today() - timedelta(days=3)).isoformat()
    assert not clear_season_pause(1, old, old)
    assert env["db"].get_mooring(1)["season_pause_start"] is not None


def test_early_lift_purges_past_rows_and_shows_future_ones(env):
    _save(env)
    _daily()
    start, end = _today() - timedelta(days=1), _today() + timedelta(days=3)
    _set_pause(env, start, end, "Lifted out")
    now_str = to_utc_str(datetime.now(timezone.utc))
    rows = [r for r in _rows(env) if start <= _local(r["hw_timestamp"]) <= end]
    past = [r for r in rows if _ended(r, now_str)]
    future = [r for r in rows if not _ended(r, now_str) and r["start_time"] and r["end_time"]]
    assert past and future

    client, headers = _client(env)
    resp = _post(env, client, headers, season_pause_start="", season_pause_end="",
                 season_pause_note="")
    assert resp.status_code == 200
    remaining = {r["event_uid"] for r in _rows(env)}
    assert not any(r["event_uid"] in remaining for r in past)
    uids = _feed_uids()
    assert all(r["event_uid"] in uids for r in future)
    entry = _latest_log(env, "season_pause")
    assert entry["details"]["action"] == "cleared_by_user"
    assert entry["details"]["purged_rows"] == len(past)


def test_date_change_purges_past_rows_in_the_old_range(env):
    _save(env)
    _daily()
    old_start, old_end = _today() - timedelta(days=1), _today() + timedelta(days=3)
    _set_pause(env, old_start, old_end)
    now_str = to_utc_str(datetime.now(timezone.utc))
    past = [r for r in _rows(env) if old_start <= _local(r["hw_timestamp"]) <= old_end
            and _ended(r, now_str)]
    assert past

    client, headers = _client(env)
    new_start = _today() + timedelta(days=1)
    resp = _post(env, client, headers, season_pause_start=new_start.isoformat(),
                 season_pause_end=(new_start + timedelta(days=5)).isoformat(),
                 season_pause_note="")
    assert resp.status_code == 200
    remaining = {r["event_uid"] for r in _rows(env)}
    assert not any(r["event_uid"] in remaining for r in past)
    assert _latest_log(env, "season_pause")["details"]["action"] == "changed"


def test_reason_only_change_purges_nothing(env):
    _save(env)
    _daily()
    start, end = _today() - timedelta(days=1), _today() + timedelta(days=3)
    _set_pause(env, start, end, "Lifted out")
    before = len(_rows(env))
    client, headers = _client(env)
    resp = _post(env, client, headers, season_pause_note="Ashore")
    assert resp.status_code == 200
    assert len(_rows(env)) == before
    details = _latest_log(env, "season_pause")["details"]
    assert details["action"] == "changed" and details["purged_rows"] == 0


def test_daily_job_keeps_writing_rows_during_a_pause(env):
    _save(env)
    _set_pause(env, _today() - timedelta(days=2), _today() + timedelta(days=30))
    _daily()
    assert [r for r in _rows(env) if r["start_time"] and r["end_time"]]
    assert list(_feed().walk("VEVENT")) == []
    details = _latest_log(env, "feed_generation")["details"]
    assert details["season_pause_active"] is True


def test_pause_only_save_does_not_recompute(env, monkeypatch):
    import app.main as main

    _save(env)
    calls = []
    real = main._recompute_future_windows
    monkeypatch.setattr(main, "_recompute_future_windows",
                        lambda mid: calls.append(mid) or real(mid))
    client, headers = _client(env)
    start = _today() + timedelta(days=1)
    resp = _post(env, client, headers, season_pause_start=start.isoformat(),
                 season_pause_end=(start + timedelta(days=5)).isoformat(),
                 season_pause_note="Lifted out")
    assert resp.status_code == 200
    assert calls == []
    assert _latest_log(env, "season_pause")["details"]["action"] == "set"


def test_update_feed_reports_windows_hidden_by_the_pause(env):
    _save(env)
    today = _today()
    _set_pause(env, today, today + timedelta(days=1))
    from app.access_calc import compute_access_windows
    windows = [w for w in compute_access_windows(env["events"], 1.0, 2.0, 0.3)
               if w.get("start_time") and w.get("end_time")]
    expected = sum(1 for w in windows if today <= _local(w["hw_timestamp"]) <= today + timedelta(days=1))
    assert expected
    client, headers = _client(env)
    resp = client.post("/api/moorings/1/feed/update", headers=headers, json={
        "source": "ukho", "windows": windows,
        "parameters": {"draught_m": 1.0, "drying_height_m": 2.0, "safety_margin_m": 0.3},
    })
    assert resp.status_code == 200
    assert resp.json()["windows_hidden_by_pause"] == expected


# --- Added after review ---------------------------------------------------------

def test_purge_keeps_a_window_that_is_still_open(env):
    """Lifting a pause during a window keeps that window: rows are purged only
    once they have ended, not once their high water has passed."""
    from app.database import delete_past_events_in_range
    from app.season_pause import utc_bounds

    _save(env)
    _daily()
    r = next(r for r in _rows(env) if r["start_time"] and r["end_time"]
             and r["hw_timestamp"] < r["end_time"])
    lo, hi = utc_bounds(_local(r["hw_timestamp"]), _local(r["hw_timestamp"]))
    hw = datetime.fromisoformat(r["hw_timestamp"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(r["end_time"].replace("Z", "+00:00"))
    during = to_utc_str(hw + (end - hw) / 2)
    assert delete_past_events_in_range(1, lo, hi, during) == 0
    assert r["event_uid"] in {x["event_uid"] for x in _rows(env)}
    after = to_utc_str(end + timedelta(seconds=1))
    assert delete_past_events_in_range(1, lo, hi, after) >= 1
    assert r["event_uid"] not in {x["event_uid"] for x in _rows(env)}


def test_startup_clears_an_expired_pause(env, monkeypatch):
    import app.main as main

    _save(env)
    _set_pause(env, _today() - timedelta(days=5), _today() - timedelta(days=1))
    for name in ("start_scheduler", "shutdown_scheduler", "ensure_wind_jobs_scheduled",
                 "_warm_up_harmonic_predictions"):
        monkeypatch.setattr(main, name, lambda *a, **k: None)

    async def run():
        async with main.lifespan(main.app):
            pass

    asyncio.run(run())
    assert env["db"].get_mooring(1)["season_pause_start"] is None


def test_pause_saved_during_the_owm_await_stops_the_wind_job(env, monkeypatch):
    import app.scheduler as sched
    import app.wind as wind

    _save(env)
    _daily()
    hw = min(e["timestamp"] for e in env["events"]
             if e["event_type"] == "HighWater" and e["timestamp"] > to_utc_str(NOW))
    before = {r["event_uid"]: dict(r) for r in _rows(env)}

    async def wind_then_pause():
        _set_pause(env, _local(hw), _local(hw))
        return {"timestamp": to_utc_str(datetime.now(timezone.utc)),
                "direction_deg": 90.0, "direction_compass": "E", "speed_ms": 10.0}

    monkeypatch.setattr(wind, "fetch_current_wind", wind_then_pause)
    asyncio.run(sched.wind_observation_job(1, hw))
    assert env["db"].get_wind_checks(1) == []
    assert {r["event_uid"]: dict(r) for r in _rows(env)} == before


def test_full_row_save_keeps_the_pause(env):
    """Calibration Apply saves the full mooring row; the pause must survive."""
    _save(env)
    start, end = _today() + timedelta(days=1), _today() + timedelta(days=8)
    _set_pause(env, start, end, "Lifted out")
    env["db"].save_mooring(dict(env["db"].get_mooring(1), drying_height_m=2.2))
    m = env["db"].get_mooring(1)
    assert (m["season_pause_start"], m["season_pause_end"], m["season_pause_note"]) == (
        start.isoformat(), end.isoformat(), "Lifted out")
    assert m["drying_height_m"] == 2.2


def test_one_pause_key_alone_validates_all_three(env):
    _save(env)
    client, headers = _client(env)
    resp = _post_without_pause_keys(env, client, headers,
                                    season_pause_start=(_today() + timedelta(days=1)).isoformat())
    assert resp.status_code == 400
    assert env["db"].get_mooring(1)["season_pause_start"] is None


def test_callers_use_the_uk_date(env, monkeypatch):
    """At 00:30 BST the UTC date is still yesterday. With today_local one day
    ahead of the UTC date, validation, expiry and the reason event must all
    follow today_local, not date.today()."""
    import app.ical_manager as ical
    import app.main as main
    import app.season_pause as sp
    from app.scheduler import expire_season_pauses

    utc_today = datetime.now(timezone.utc).date()
    uk_today = utc_today + timedelta(days=1)
    for mod in (sp, main, ical):
        monkeypatch.setattr(mod, "today_local", lambda now=None: uk_today)

    _save(env)
    client, headers = _client(env)
    # Ending on the UTC date: already passed by the UK date.
    resp = _post(env, client, headers, season_pause_start=utc_today.isoformat(),
                 season_pause_end=utc_today.isoformat(), season_pause_note="")
    assert resp.status_code == 400

    _set_pause(env, utc_today - timedelta(days=2), utc_today)
    assert [c["mooring_id"] for c in expire_season_pauses()] == [1]

    _set_pause(env, uk_today, uk_today + timedelta(days=5), "Lifted out")
    assert any(u.startswith("season-pause-") for u in _feed_uids())


def test_reason_with_nothing_visible_counts_as_no_reason():
    from app.season_pause import normalise_reason

    assert normalise_reason("\u200b \u200b") == ""
    assert normalise_reason(" Lifted\tout\x07 ") == "Lifted out"


def test_save_succeeds_when_the_pause_follow_up_fails(env, monkeypatch):
    import app.main as main

    _save(env)

    def boom(*a, **k):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(main, "_season_pause_saved", boom)
    client, headers = _client(env)
    start = _today() + timedelta(days=1)
    resp = _post(env, client, headers, season_pause_start=start.isoformat(),
                 season_pause_end=(start + timedelta(days=3)).isoformat(),
                 season_pause_note="")
    assert resp.status_code == 200
    assert env["db"].get_mooring(1)["season_pause_start"] == start.isoformat()
