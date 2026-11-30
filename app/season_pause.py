"""
Seasonal calendar pause (v2.12.0).

A mooring's subscribed calendar can be paused between two dates while the
boat is out of the water. Pure helpers only: no database access.

Rules (see the README "Seasonal pause" section):

- A pause exists when both dates are stored; there is no separate on/off
  flag. Dates are local calendar dates in DEFAULT_TIMEZONE, inclusive at
  both ends.
- An entry is in the pause when its high water's local date falls in the
  stored range. A window crossing midnight follows its high water.
- The range keeps applying after the end date until the pause is cleared
  (automatically at the next 02:00 run, or by the user), so past pause
  windows cannot reappear in the gap.
- Dates and the optional reason are entered each season and clear
  automatically once the end date has passed.
"""

import logging
import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

import pytz
from dateutil import parser as dtparse

from app.config import DEFAULT_TIMEZONE, to_utc_str

logger = logging.getLogger(__name__)

REASON_MAX_CHARS = 60
MAX_SPAN_DAYS = 366  # inclusive day count, so a full leap year fits

PAUSE_KEYS = ("season_pause_start", "season_pause_end", "season_pause_note")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_warned = set()


def _tz():
    return pytz.timezone(DEFAULT_TIMEZONE)


def today_local(now: Optional[datetime] = None) -> date:
    """
    Today's date in DEFAULT_TIMEZONE. The container sets no TZ, so
    date.today() would give the UTC date, which is a day behind between
    00:00 and 01:00 BST.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(_tz()).date()


def _parse_date(value) -> Optional[date]:
    """Strict YYYY-MM-DD parse; None for anything else."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_pause(m: Optional[dict]) -> Optional[tuple[date, date]]:
    """
    The stored pause as (start, end) dates, or None when there is no pause.
    Malformed stored values (only possible by editing the database directly)
    are treated as no pause, with one warning per distinct value.
    """
    if not m:
        return None
    raw_start = m.get("season_pause_start")
    raw_end = m.get("season_pause_end")
    if not raw_start and not raw_end:
        return None
    start, end = _parse_date(raw_start), _parse_date(raw_end)
    if start is None or end is None or start > end:
        key = (m.get("mooring_id"), raw_start, raw_end)
        if key not in _warned:
            _warned.add(key)
            logger.warning(
                f"Mooring {m.get('mooring_id')}: stored season pause dates are "
                f"not a valid range; treating as no pause"
            )
        return None
    return start, end


def hw_local_date(hw_timestamp: str) -> date:
    """Local calendar date of a high-water timestamp."""
    dt = dtparse.parse(hw_timestamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_tz()).date()


def date_in_pause(pause: Optional[tuple[date, date]], hw_timestamp: str) -> bool:
    """True when the high water's local date is in an already-parsed range."""
    if pause is None or not hw_timestamp:
        return False
    return pause[0] <= hw_local_date(hw_timestamp) <= pause[1]


def hw_in_pause(m: Optional[dict], hw_timestamp: str) -> bool:
    """
    True when the high water falls in the mooring's stored pause range,
    whether or not the end date has passed (the range applies until the
    pause is cleared).
    """
    return date_in_pause(parse_pause(m), hw_timestamp)


def is_expired(m: Optional[dict], today: Optional[date] = None) -> bool:
    """True when a stored pause ended before today (local)."""
    pause = parse_pause(m)
    return pause is not None and pause[1] < (today or today_local())


def is_active(m: Optional[dict], today: Optional[date] = None) -> bool:
    """True when today (local) is inside the stored pause."""
    pause = parse_pause(m)
    if pause is None:
        return False
    today = today or today_local()
    return pause[0] <= today <= pause[1]


def utc_bounds(start: date, end: date) -> tuple[str, str]:
    """
    UTC bounds of an inclusive local date range: the start of the first day
    and the start of the day after the last (exclusive), in to_utc_str form
    so they compare correctly as strings against stored hw_timestamp values.
    Local midnight is localised per date, so the bounds follow the clock
    changes.
    """
    tz = _tz()
    lo = tz.localize(datetime.combine(start, time.min), is_dst=False)
    hi = tz.localize(datetime.combine(end + timedelta(days=1), time.min), is_dst=False)
    return to_utc_str(lo), to_utc_str(hi)


def format_date(d: date) -> str:
    """'1 Nov 2026' style, without a leading zero."""
    return f"{d.day} {d.strftime('%b %Y')}"


def normalise_reason(text) -> str:
    """
    Trim, collapse whitespace and newlines to single spaces, and drop control
    characters (not valid in an iCalendar text value).
    """
    if text is None:
        return ""
    cleaned = "".join(
        ch for ch in str(text)
        if ch.isspace() or unicodedata.category(ch) != "Cc"
    )
    cleaned = " ".join(cleaned.split())
    # Nothing visible (only format characters such as zero-width spaces):
    # treat as no reason rather than an entry with a blank title.
    if all(unicodedata.category(ch) in ("Cf", "Zs", "Zl", "Zp") for ch in cleaned):
        return ""
    return cleaned


def validate(start, end, reason, today: date,
             stored: Optional[tuple[date, date]] = None) -> tuple:
    """
    Validate a submitted pause. Returns (start, end, reason) to store, with
    (None, None, "") meaning no pause. Raises ValueError with a message that
    does not echo the input.

    ``stored`` is the currently stored range. An expired pause submitted
    unchanged (possible between midnight and the 02:00 clear, or after
    downtime) is treated as a clear rather than rejected, or every Save in
    that gap would fail.
    """
    has_start = start not in (None, "")
    has_end = end not in (None, "")
    if not has_start and not has_end:
        return None, None, ""
    if has_start != has_end:
        raise ValueError("Enter both pause dates, or neither.")

    start_d, end_d = _parse_date(start), _parse_date(end)
    if start_d is None or end_d is None:
        raise ValueError("Pause dates must be valid dates in YYYY-MM-DD format.")
    if start_d > end_d:
        raise ValueError("The pause start date must not be after the end date.")
    if end_d < today:
        if stored is not None and stored == (start_d, end_d):
            return None, None, ""
        raise ValueError("The pause end date has already passed.")
    if (end_d - start_d).days + 1 > MAX_SPAN_DAYS:
        raise ValueError(f"A pause can cover at most {MAX_SPAN_DAYS} days.")

    note = normalise_reason(reason)
    if len(note) > REASON_MAX_CHARS:
        raise ValueError(
            f"The pause reason must be {REASON_MAX_CHARS} characters or fewer."
        )
    return start_d.isoformat(), end_d.isoformat(), note
