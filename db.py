"""SQLite connection and schema."""
import sqlite3
from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS reps (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT,
    password_hash TEXT NOT NULL
);
-- Rep schedule: which rep leads which shift on which date.
CREATE TABLE IF NOT EXISTS shifts (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    period TEXT NOT NULL,              -- 'morning' | 'afternoon'
    rep_id TEXT REFERENCES reps(id),
    UNIQUE(date, period)
);
CREATE TABLE IF NOT EXISTS slots (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,
    period TEXT NOT NULL,
    start_time TEXT NOT NULL,          -- 'HH:MM'
    status TEXT NOT NULL DEFAULT 'open',  -- open | held | booked
    hold_token TEXT,
    hold_expires_at TEXT,
    UNIQUE(date, start_time)
);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    slot_id INTEGER REFERENCES slots(id),   -- NULL for emergencies
    date TEXT NOT NULL,
    type TEXT NOT NULL,                -- regular | emergency
    status TEXT NOT NULL,              -- booked | in_progress | done | cancelled | closed
    fee_collected INTEGER NOT NULL DEFAULT 0,
    token TEXT UNIQUE NOT NULL,        -- private link for the patient
    lang TEXT NOT NULL DEFAULT 'en',
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
-- Safety net: a slot can never have two active bookings.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_booking_per_slot
    ON bookings(slot_id)
    WHERE slot_id IS NOT NULL AND status IN ('booked', 'in_progress', 'done');
-- Single row holding the live queue state, so it survives restarts.
CREATE TABLE IF NOT EXISTS wait_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    date TEXT,
    current_booking_id INTEGER,
    updated_by TEXT,
    updated_at TEXT
);
INSERT OR IGNORE INTO wait_status(id) VALUES (1);
CREATE TABLE IF NOT EXISTS closures (
    date TEXT PRIMARY KEY,
    reason TEXT NOT NULL               -- holiday | unplanned
);
-- Every text message is logged here, whether or not Twilio is configured.
CREATE TABLE IF NOT EXISTS sms_outbox (
    id INTEGER PRIMARY KEY,
    phone TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DATABASE"], timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(_=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    get_db().executescript(SCHEMA)


def init_app(app):
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db()
