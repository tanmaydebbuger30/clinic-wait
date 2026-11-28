"""Business rules: closed days, slots, holds, bookings, queue and wait estimate.

Every function takes the DB connection and the current time explicitly,
so tests can control the clock.
"""
import secrets
from datetime import datetime, timedelta

try:
    import holidays as _holidays
except ImportError:  # app still works, just without automatic holidays
    _holidays = None

# --- Settings (change here) -------------------------------------------------
SHIFTS = {
    "morning": ["09:00", "09:30", "10:00", "10:30", "11:00"],
    "afternoon": ["14:00", "14:30", "15:00", "15:30", "16:00"],
}
MORNING_ENDS = "13:00"
OPENS_AT = "09:00"      # first slot
CLOSES_AT = "16:30"     # end of the last slot (16:00 + 30 min)
HOLD_MINUTES = 10
AVG_LOW, AVG_HIGH = 20, 40      # minutes per patient
STALE_MINUTES = 30              # no update for this long -> "still busy"
STALE_EXTRA = 10                # minutes assumed left for the current patient when stale
BOOK_DAYS_AHEAD = 14

FMT = "%Y-%m-%dT%H:%M:%S"


def iso(dt):
    return dt.strftime(FMT)


def parse(s):
    return datetime.strptime(s, FMT)


# --- Closed days -------------------------------------------------------------
_holiday_cache = {}


def is_holiday(d):
    if _holidays is None:
        return False
    if d.year not in _holiday_cache:
        _holiday_cache[d.year] = _holidays.US(years=d.year)
    return d in _holiday_cache[d.year]


def next_open_day(conn, after):
    """Next date after `after` that isn't a Sunday, holiday or closure."""
    d = after + timedelta(days=1)
    while closed_reason(conn, d):
        d += timedelta(days=1)
    return d


def closed_reason(conn, d):
    """Return why the clinic is closed on date d, or None if open."""
    if d.weekday() == 6:
        return "sunday"
    if is_holiday(d):
        return "holiday"
    row = conn.execute("SELECT reason FROM closures WHERE date = ?", (d.isoformat(),)).fetchone()
    return row["reason"] if row else None


# --- Slots and holds -------------------------------------------------------------
def ensure_slots(conn, d):
    """Create the day's 10 slots (5 per shift) the first time the day is viewed."""
    for period, times in SHIFTS.items():
        for t in times:
            conn.execute(
                "INSERT OR IGNORE INTO slots(date, period, start_time) VALUES (?, ?, ?)",
                (d.isoformat(), period, t),
            )
    conn.commit()


def release_expired_holds(conn, now):
    """Lazy expiration: any hold past its expiry time becomes open again."""
    conn.execute(
        "UPDATE slots SET status = 'open', hold_token = NULL, hold_expires_at = NULL "
        "WHERE status = 'held' AND hold_expires_at < ?",
        (iso(now),),
    )
    conn.commit()


def open_slots(conn, d, now, _fresh=False):
    """Open slots on date d. _fresh=True skips housekeeping already done by the caller."""
    if closed_reason(conn, d):
        return []
    if not _fresh:
        ensure_slots(conn, d)
        release_expired_holds(conn, now)
    rows = conn.execute(
        "SELECT * FROM slots WHERE date = ? AND status = 'open' ORDER BY start_time",
        (d.isoformat(),),
    ).fetchall()
    if d == now.date():
        rows = [r for r in rows if r["start_time"] > now.strftime("%H:%M")]
    return rows


def open_days(conn, now):
    """Dates in the booking window that are open and still have free slots.

    Housekeeping (create slots, release expired holds) runs once for the whole
    window in a single transaction instead of once per day.
    """
    dates = [now.date() + timedelta(days=i) for i in range(BOOK_DAYS_AHEAD)]
    for d in dates:
        for period, times in SHIFTS.items():
            for t in times:
                conn.execute(
                    "INSERT OR IGNORE INTO slots(date, period, start_time) VALUES (?, ?, ?)",
                    (d.isoformat(), period, t),
                )
    conn.execute(
        "UPDATE slots SET status = 'open', hold_token = NULL, hold_expires_at = NULL "
        "WHERE status = 'held' AND hold_expires_at < ?",
        (iso(now),),
    )
    conn.commit()
    return [d for d in dates if open_slots(conn, d, now, _fresh=True)]


def next_available(conn, after, now, search_days=30):
    """First open slot on the next open day after `after`."""
    for i in range(1, search_days + 1):
        d = after + timedelta(days=i)
        slots = open_slots(conn, d, now)
        if slots:
            return d, slots[0]
    return None, None


def hold_slot(conn, slot_id, now):
    """Atomically hold a slot for HOLD_MINUTES. Returns a hold token, or None.

    The single UPDATE ... WHERE status is 'open' is atomic in SQLite, so when two
    patients tap the same slot at once, exactly one update succeeds.
    """
    slot = conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
    if slot is None:
        return None
    d = datetime.strptime(slot["date"], "%Y-%m-%d").date()
    if closed_reason(conn, d):
        return None
    if d == now.date() and slot["start_time"] <= now.strftime("%H:%M"):
        return None
    token = secrets.token_urlsafe(8)
    cur = conn.execute(
        "UPDATE slots SET status = 'held', hold_token = ?, hold_expires_at = ? "
        "WHERE id = ? AND (status = 'open' OR (status = 'held' AND hold_expires_at < ?))",
        (token, iso(now + timedelta(minutes=HOLD_MINUTES)), slot_id, iso(now)),
    )
    conn.commit()
    return token if cur.rowcount == 1 else None


def get_slot(conn, slot_id):
    return conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()


# --- Bookings ------------------------------------------------------------------
def get_booking(conn, token):
    return conn.execute(
        "SELECT b.*, s.start_time FROM bookings b LEFT JOIN slots s ON s.id = b.slot_id "
        "WHERE b.token = ?",
        (token,),
    ).fetchone()


def confirm_booking(conn, slot_id, hold_token, name, phone, lang, now, resched_token=None):
    """Turn a hold into a booking.

    Returns (booking, note). note is None, 'retaken' (hold had expired but the
    slot was still free, so it was booked anyway) or 'gone' (someone else took it).
    """
    note = None
    cur = conn.execute(
        "UPDATE slots SET status = 'booked', hold_token = NULL, hold_expires_at = NULL "
        "WHERE id = ? AND status = 'held' AND hold_token = ? AND hold_expires_at >= ?",
        (slot_id, hold_token, iso(now)),
    )
    if cur.rowcount != 1:
        new_token = hold_slot(conn, slot_id, now)
        if not new_token:
            return None, "gone"
        conn.execute(
            "UPDATE slots SET status = 'booked', hold_token = NULL, hold_expires_at = NULL "
            "WHERE id = ? AND hold_token = ?",
            (slot_id, new_token),
        )
        note = "retaken"
    slot = get_slot(conn, slot_id)

    if resched_token:
        old = get_booking(conn, resched_token)
        if old is not None and old["status"] == "booked":
            if old["slot_id"]:
                conn.execute("UPDATE slots SET status = 'open' WHERE id = ?", (old["slot_id"],))
            conn.execute(
                "UPDATE bookings SET slot_id = ?, date = ?, reminder_sent = 0 WHERE id = ?",
                (slot_id, slot["date"], old["id"]),
            )
            conn.commit()
            return get_booking(conn, resched_token), note

    token = secrets.token_urlsafe(10)
    conn.execute(
        "INSERT INTO bookings(name, phone, slot_id, date, type, status, token, lang, created_at) "
        "VALUES (?, ?, ?, ?, 'regular', 'booked', ?, ?, ?)",
        (name, phone, slot_id, slot["date"], token, lang, iso(now)),
    )
    conn.commit()
    return get_booking(conn, token), note


def create_emergency(conn, name, phone, lang, now):
    token = secrets.token_urlsafe(10)
    conn.execute(
        "INSERT INTO bookings(name, phone, slot_id, date, type, status, token, lang, created_at) "
        "VALUES (?, ?, NULL, ?, 'emergency', 'booked', ?, ?, ?)",
        (name, phone, now.date().isoformat(), token, lang, iso(now)),
    )
    conn.commit()
    return get_booking(conn, token)


def find_bookings(conn, name, phone, now):
    return conn.execute(
        "SELECT b.*, s.start_time FROM bookings b LEFT JOIN slots s ON s.id = b.slot_id "
        "WHERE substr(b.phone, -10) = substr(?, -10) AND lower(b.name) = lower(?) AND b.date >= ? "
        "AND b.status IN ('booked', 'in_progress') ORDER BY b.date, s.start_time",
        (phone, clean_name(name), now.date().isoformat()),
    ).fetchall()


def cancel_booking(conn, token):
    b = get_booking(conn, token)
    if b is None or b["status"] != "booked":
        return False
    conn.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (b["id"],))
    if b["slot_id"]:
        conn.execute("UPDATE slots SET status = 'open' WHERE id = ?", (b["slot_id"],))
    conn.commit()
    return True


# --- Queue and wait estimate ---------------------------------------------------
def queue(conn, d):
    """Today's waiting patients: emergencies first, then by slot time."""
    return conn.execute(
        "SELECT b.*, s.start_time FROM bookings b LEFT JOIN slots s ON s.id = b.slot_id "
        "WHERE b.date = ? AND b.status = 'booked' "
        "ORDER BY CASE b.type WHEN 'emergency' THEN 0 ELSE 1 END, "
        "COALESCE(s.start_time, '00:00'), b.created_at",
        (d.isoformat(),),
    ).fetchall()


def wait_row(conn):
    return conn.execute("SELECT * FROM wait_status WHERE id = 1").fetchone()


def current_patient(conn, now):
    ws = wait_row(conn)
    if ws["date"] != now.date().isoformat() or not ws["current_booking_id"]:
        return None
    return conn.execute(
        "SELECT b.*, s.start_time FROM bookings b LEFT JOIN slots s ON s.id = b.slot_id "
        "WHERE b.id = ? AND b.status = 'in_progress'",
        (ws["current_booking_id"],),
    ).fetchone()


def _round_down5(x):
    return 5 * (x // 5)


def _round_up5(x):
    return 5 * -(-x // 5)


def estimate(conn, now):
    """Estimated wait for someone arriving now.

    wait = time left for the current patient (20-40 min minus elapsed since the
    last 'Patient done'; 10 min if 30+ min have passed) + 20-40 min for each
    patient due now (emergencies, and bookings whose slot time has arrived).
    """
    today = now.date()
    reason = closed_reason(conn, today)
    if reason:
        return {"state": "closed", "reason": reason}

    if now.strftime("%H:%M") >= CLOSES_AT:
        return {"state": "closed", "reason": "after_hours",
                "next_day": next_open_day(conn, today), "next_time": OPENS_AT}

    ws = wait_row(conn)
    updated_today = ws["date"] == today.isoformat() and ws["updated_at"]
    hhmm = now.strftime("%H:%M")
    due = [b for b in queue(conn, today)
           if b["type"] == "emergency" or (b["start_time"] and b["start_time"] <= hhmm)]
    n = len(due)

    if not updated_today:
        return {"state": "no_data", "low": n * AVG_LOW, "high": n * AVG_HIGH, "waiting": n}

    elapsed = int((now - parse(ws["updated_at"])).total_seconds() // 60)
    cur = current_patient(conn, now)
    if cur is None and n == 0:
        return {"state": "open", "minutes_ago": elapsed}

    stale = False
    if cur is not None:
        if elapsed >= STALE_MINUTES:
            stale = True
            low_c = high_c = STALE_EXTRA
        else:
            low_c, high_c = max(0, AVG_LOW - elapsed), max(0, AVG_HIGH - elapsed)
    else:
        low_c = high_c = 0
    return {
        "state": "stale" if stale else "busy",
        "low": _round_down5(low_c + n * AVG_LOW),
        "high": _round_up5(high_c + n * AVG_HIGH),
        "minutes_ago": elapsed,
        "waiting": n,
    }


def patient_done(conn, rep_id, now):
    """One click: finish the current patient (if any) and start the next in line."""
    today = now.date().isoformat()
    ws = wait_row(conn)
    if ws["date"] == today and ws["current_booking_id"]:
        conn.execute(
            "UPDATE bookings SET status = 'done' WHERE id = ? AND status = 'in_progress'",
            (ws["current_booking_id"],),
        )
    q = queue(conn, now.date())
    next_id = q[0]["id"] if q else None
    if next_id:
        conn.execute("UPDATE bookings SET status = 'in_progress' WHERE id = ?", (next_id,))
    conn.execute(
        "UPDATE wait_status SET date = ?, current_booking_id = ?, updated_by = ?, updated_at = ? "
        "WHERE id = 1",
        (today, next_id, rep_id, iso(now)),
    )
    conn.commit()


def close_today(conn, now):
    """Unplanned closure. Returns the bookings that were affected (to text them)."""
    today = now.date().isoformat()
    conn.execute(
        "INSERT OR REPLACE INTO closures(date, reason) VALUES (?, 'unplanned')", (today,)
    )
    affected = conn.execute(
        "SELECT * FROM bookings WHERE date = ? AND status = 'booked'", (today,)
    ).fetchall()
    conn.execute("UPDATE bookings SET status = 'closed' WHERE date = ? AND status = 'booked'", (today,))
    conn.execute(
        "UPDATE slots SET status = 'open', hold_token = NULL, hold_expires_at = NULL WHERE date = ?",
        (today,),
    )
    conn.execute(
        "UPDATE wait_status SET date = ?, current_booking_id = NULL, updated_at = ? WHERE id = 1",
        (today, iso(now)),
    )
    conn.commit()
    return affected


def due_reminders(conn, now):
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    return conn.execute(
        "SELECT b.*, s.start_time FROM bookings b LEFT JOIN slots s ON s.id = b.slot_id "
        "WHERE b.date = ? AND b.status = 'booked' AND b.reminder_sent = 0 AND b.slot_id IS NOT NULL",
        (tomorrow,),
    ).fetchall()


def mark_reminded(conn, booking_id):
    conn.execute("UPDATE bookings SET reminder_sent = 1 WHERE id = ?", (booking_id,))
    conn.commit()


def next_shift_lead(conn, now):
    """Who leads the next shift (from the shifts table)."""
    if now.strftime("%H:%M") < MORNING_ENDS:
        d, period = now.date(), "afternoon"
    else:
        d, period = now.date() + timedelta(days=1), "morning"
        while closed_reason(conn, d):
            d += timedelta(days=1)
    row = conn.execute(
        "SELECT r.name FROM shifts sh JOIN reps r ON r.id = sh.rep_id WHERE sh.date = ? AND sh.period = ?",
        (d.isoformat(), period),
    ).fetchone()
    return {"date": d, "period": period, "name": row["name"] if row else None}


def normalize_phone(raw):
    """Keep digits only; drop a leading US country code so +1 410... and 410... match."""
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if 7 <= len(digits) <= 15 else None


def clean_name(raw):
    """Trim and collapse repeated spaces: '  Tanmay   Pendharkar ' -> 'Tanmay Pendharkar'."""
    return " ".join((raw or "").split())