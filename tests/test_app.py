"""Acceptance tests for the Clinic Wait Time Tracker.

Run: python -m pytest -q
The clock is fixed so tests are repeatable. Monday 2026-11-30 is a normal open day.
"""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402
import logic  # noqa: E402
from app import create_app  # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

@pytest.fixture(autouse=True)
def no_real_sms(monkeypatch):
    """Tests must never send real texts: remove Twilio settings for every test."""
    for var in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM", "TWILIO_TRIAL"):
        monkeypatch.delenv(var, raising=False)

MONDAY = datetime(2026, 11, 30, 8, 0)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


@pytest.fixture
def clock():
    return Clock(MONDAY)


@pytest.fixture
def app(tmp_path, clock):
    a = create_app({"DATABASE": str(tmp_path / "test.db"), "CLOCK": clock, "TESTING": True,
                    "SECRET_KEY": "test"})
    with a.app_context():
        conn = db.get_db()
        conn.execute("INSERT INTO reps(id, name, password_hash) VALUES ('r1', 'Ana', ?)",
                     (generate_password_hash("pw"),))
        conn.commit()
    return a


@pytest.fixture
def client(app):
    return app.test_client()


def conn_of(app):
    return db.get_db()


def slot_id(app, d, time):
    with app.app_context():
        conn = db.get_db()
        logic.ensure_slots(conn, d)
        return conn.execute("SELECT id FROM slots WHERE date = ? AND start_time = ?",
                            (d.isoformat(), time)).fetchone()["id"]


def book(client, sid, name="Maria Lopez", phone="410-555-1234"):
    r = client.post(f"/hold/{sid}")
    assert r.status_code == 302
    loc = r.headers["Location"]
    h = loc.split("h=")[1].split("&")[0]
    return client.post(f"/confirm/{sid}", data={"h": h, "name": name, "phone": phone})


def rep_login(client):
    client.post("/rep/login", data={"rep_id": "r1", "password": "pw"})


# 1. Works without JavaScript, no account
def test_pages_have_no_javascript_and_no_login(client):
    for path in ["/", "/book", "/emergency", "/track"]:
        r = client.get(path)
        assert r.status_code == 200
        assert b"<script" not in r.data.lower()
        assert b"password" not in r.data.lower()


# 2. Wait visible right away (0 clicks) + 16. zero wait
def test_home_shows_slot_open_when_no_patients(app, client):
    rep_login(client)
    client.post("/rep/done")  # rep starts the day, nobody waiting
    r = client.get("/")
    assert b"Slot open: walk-ins available" in r.data


# 5. Slot rules
def test_five_slots_per_shift(app, clock):
    with app.app_context():
        slots = logic.open_slots(db.get_db(), MONDAY.date(), clock())
    assert len(slots) == 10
    assert sum(1 for s in slots if s["period"] == "morning") == 5
    assert sum(1 for s in slots if s["period"] == "afternoon") == 5


# 13. Sunday / holiday
def test_sunday_closed_with_next_available(client):
    r = client.get("/book?date=2026-12-06")  # Sunday
    assert b"closed on that day" in r.data
    assert b"Next available: Mon 7 Dec at 09:00" in r.data


def test_holiday_closed(client):
    r = client.get("/book?date=2026-12-25")  # Christmas (Friday)
    assert b"closed on that day" in r.data
    assert b"Next available: Sat 26 Dec at 09:00" in r.data


# 6. 10-minute hold with lazy expiration
def test_hold_expires_after_10_minutes_not_before(app, clock):
    sid = slot_id(app, MONDAY.date(), "10:00")
    with app.app_context():
        conn = db.get_db()
        assert logic.hold_slot(conn, sid, clock())
        clock.advance(minutes=9, seconds=59)
        assert logic.hold_slot(conn, sid, clock()) is None  # still held
        clock.advance(seconds=2)
        assert logic.hold_slot(conn, sid, clock())  # expired -> free again


# 7. No double booking
def test_two_patients_same_slot_only_one_wins(app, client):
    sid = slot_id(app, MONDAY.date(), "10:00")
    first = client.post(f"/hold/{sid}")
    second = app.test_client().post(f"/hold/{sid}")
    assert first.status_code == 302
    assert second.status_code == 409
    assert b"Slot no longer available" in second.data
    assert b"10:30" in second.data  # shows the next open slots


# 18. Hold expired on the confirm screen
def test_confirm_after_expiry_still_books_if_free(app, client, clock):
    sid = slot_id(app, MONDAY.date(), "10:00")
    r = client.post(f"/hold/{sid}")
    h = r.headers["Location"].split("h=")[1].split("&")[0]
    clock.advance(minutes=11)
    r = client.post(f"/confirm/{sid}", data={"h": h, "name": "Ana", "phone": "4105551111"})
    assert r.status_code == 200
    assert b"still free, so we booked it" in r.data


def test_confirm_after_expiry_when_taken(app, client, clock):
    sid = slot_id(app, MONDAY.date(), "10:00")
    r = client.post(f"/hold/{sid}")
    h = r.headers["Location"].split("h=")[1].split("&")[0]
    clock.advance(minutes=11)
    other = app.test_client()
    assert book(other, sid, name="Other", phone="4105552222").status_code == 200
    r = client.post(f"/confirm/{sid}", data={"h": h, "name": "Ana", "phone": "4105551111"})
    assert r.status_code == 409
    assert b"someone else took this time" in r.data


# 3 + 4. Book, track, cancel, reschedule
def test_book_track_cancel_and_reschedule(app, client):
    sid = slot_id(app, MONDAY.date(), "10:00")
    r = book(client, sid)
    assert b"re booked!" in r.data
    r = client.post("/track", data={"name": "maria lopez", "phone": "(410) 555-1234"})
    assert b"Mon 30 Nov at 10:00" in r.data
    with app.app_context():
        token = db.get_db().execute("SELECT token FROM bookings").fetchone()["token"]
    # reschedule to 11:00 (no need to retype name/phone)
    new_sid = slot_id(app, MONDAY.date(), "11:00")
    r = client.post(f"/hold/{new_sid}", data={"resched": token})
    h = r.headers["Location"].split("h=")[1].split("&")[0]
    r = client.post(f"/confirm/{new_sid}", data={"h": h, "resched": token})
    assert b"Your appointment was moved." in r.data and b"11:00" in r.data
    with app.app_context():
        conn = db.get_db()
        assert conn.execute("SELECT status FROM slots WHERE id = ?", (sid,)).fetchone()[0] == "open"
    r = client.post(f"/a/{token}/cancel")
    assert b"cancelled" in r.data
    with app.app_context():
        conn = db.get_db()
        assert conn.execute("SELECT status FROM slots WHERE id = ?", (new_sid,)).fetchone()[0] == "open"


# 11. Emergency
def test_emergency_booking_shows_on_dashboard_with_fee(app, client):
    r = client.post("/emergency", data={"name": "Leo", "phone": "4105553333"})
    assert b"Emergency registered" in r.data
    rep = app.test_client()
    rep_login(rep)
    assert b"Incoming emergencies:</b> 1" in rep.get("/rep").data
    rep.post("/rep/done")  # emergency goes first
    rep.post("/rep/done")  # finished -> fee to collect
    page = rep.get("/rep").data
    assert b"Emergency fees to collect:</b>" in page and b"Leo" in page


# 8 + 9. Rep update in one click, wait calculation
def test_wait_calculation_after_patient_done(app, client, clock):
    book(client, slot_id(app, MONDAY.date(), "09:00"), name="A", phone="4105550001")
    book(app.test_client(), slot_id(app, MONDAY.date(), "09:30"), name="B", phone="4105550002")
    rep = app.test_client()
    rep_login(rep)
    clock.t = MONDAY.replace(hour=9, minute=5)
    rep.post("/rep/done")  # one click: A starts
    with app.app_context():
        est = logic.estimate(db.get_db(), clock())
    assert (est["state"], est["low"], est["high"]) == ("busy", 20, 40)
    r = client.get("/")
    assert "20–40 min".encode() in r.data


# 14. Stale data
def test_stale_after_30_minutes(app, client, clock):
    book(client, slot_id(app, MONDAY.date(), "09:00"), name="A", phone="4105550001")
    book(app.test_client(), slot_id(app, MONDAY.date(), "09:30"), name="B", phone="4105550002")
    rep = app.test_client()
    rep_login(rep)
    clock.t = MONDAY.replace(hour=9, minute=5)
    rep.post("/rep/done")
    clock.t = MONDAY.replace(hour=9, minute=40)  # 35 min, B is now due
    r = client.get("/")
    assert b"Still busy with a patient" in r.data
    assert "30–50 min".encode() in r.data
    assert b"Last updated 35 min ago" in r.data


# 17. No data yet today
def test_no_data_message_before_first_update(client):
    r = client.get("/")
    assert b"Not updated yet today" in r.data


# 15. Unplanned closure
def test_unplanned_closure(app, client):
    book(client, slot_id(app, MONDAY.date(), "10:00"))
    rep = app.test_client()
    rep_login(rep)
    assert b"Close the clinic" in rep.get("/rep/close").data  # confirmation step
    rep.post("/rep/close", data={"confirm": "yes"})
    r = client.get("/")
    assert b"had to close today" in r.data
    assert b"Nearest ER" in r.data and b"tel:911" in r.data
    with app.app_context():
        msgs = db.get_db().execute("SELECT body FROM sms_outbox").fetchall()
    assert any("close today" in m["body"] for m in msgs)


# 10. Reminders
def test_reminder_sent_day_before(app, clock):
    client = app.test_client()
    book(client, slot_id(app, MONDAY.date() + timedelta(days=1), "09:00"))
    runner = app.test_cli_runner()
    result = runner.invoke(args=["send-reminders"])
    assert "1 reminder(s) sent." in result.output
    result = runner.invoke(args=["send-reminders"])
    assert "0 reminder(s) sent." in result.output  # never twice


# 12. Privacy
def test_patient_pages_never_show_other_patients(app, client):
    book(client, slot_id(app, MONDAY.date(), "10:00"), name="Secret Person", phone="4105559999")
    other = app.test_client()
    for path in ["/", "/book", "/emergency", "/track"]:
        r = other.get(path)
        assert b"Secret Person" not in r.data and b"4105559999" not in r.data
    r = other.post("/track", data={"name": "Someone Else", "phone": "4105559999"})
    assert b"Secret Person" not in r.data


# Language
def test_spanish(client):
    client.get("/lang/es?next=/")
    r = client.get("/")
    assert "Espera estimada actual".encode() in r.data
    assert "Llame al 911".encode() in r.data


# Rep pages need login
def test_dashboard_requires_login(client):
    assert client.get("/rep").status_code == 302


# Bug fixes: name spacing/case and phone format variations still find the booking
def test_track_ignores_case_spaces_and_country_code(app, client):
    book(client, slot_id(app, MONDAY.date(), "10:00"), name="Tanmay Pendharkar", phone="+1 (410) 555-1234")
    for name, phone in [("tanmay pendharkar", "4105551234"), ("TANMAY  PENDHARKAR ", "+14105551234"),
                        ("Tanmay Pendharkar", "410-555-1234")]:
        r = client.post("/track", data={"name": name, "phone": phone})
        assert r.status_code == 200, (name, phone)
        assert b"Mon 30 Nov at 10:00" in r.data


# Rep calendar: see bookings for any day
def test_rep_calendar_shows_bookings_for_a_day(app, client):
    book(client, slot_id(app, MONDAY.date() + timedelta(days=7), "10:00"), name="Next Monday Patient",
         phone="4105557777")
    rep = app.test_client()
    rep_login(rep)
    page = rep.get("/rep/calendar?date=2026-12-07").data
    assert b"Next Monday Patient" in page and b"4105557777" in page
    assert b"Booked:</b> 1 of 10 slots" in page
    assert b"Clinic closed (sunday)" in rep.get("/rep/calendar?date=2026-12-06").data
    assert client.get("/rep/calendar").status_code == 302  # patients can't see it


# After hours: no "walk-ins available" once the last slot has ended
def test_after_hours_shows_closed_and_next_opening(app, client, clock):
    clock.t = datetime(2026, 11, 28, 17, 46)  # Saturday evening
    r = client.get("/")
    assert b"closed for today" in r.data
    assert b"Opens Mon 30 Nov at 09:00" in r.data  # skips Sunday
    assert b"walk-ins available" not in r.data
    r = client.post("/emergency", data={"name": "Leo", "phone": "4105553333"})
    assert b"Emergency registered" not in r.data


# Rep calendar never lists Sundays (holidays are still listed)
def test_rep_calendar_hides_sundays(app, clock):
    rep = app.test_client()
    rep_login(rep)
    page = rep.get("/rep/calendar?date=2026-12-05").data  # Saturday
    assert b"Sun " not in page
    assert b"date=2026-12-06" not in page  # Next day skips Sunday 6 Dec
    assert b"date=2026-12-07" in page

# Reopen after an unplanned closure
def test_reopen_after_unplanned_closure(app, client):
    rep = app.test_client()
    rep_login(rep)
    rep.post("/rep/close", data={"confirm": "yes"})
    assert b"Reopen clinic" in rep.get("/rep").data
    assert b"had to close today" in client.get("/").data
    rep.post("/rep/reopen")
    assert b"had to close today" not in client.get("/").data
    assert b"Reopen clinic" not in rep.get("/rep").data