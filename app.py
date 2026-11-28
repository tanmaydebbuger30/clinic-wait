"""Clinic Wait Time Tracker: Flask app (server-rendered, no JavaScript)."""
import os
from datetime import datetime
from functools import wraps

import click
from flask import (Flask, abort, redirect, render_template, request, session,
                   url_for)
from werkzeug.security import check_password_hash, generate_password_hash
from dotenv import load_dotenv
load_dotenv()
import db
import i18n
import logic
import sms


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-change-me"),
        DATABASE=os.environ.get("DATABASE", os.path.join(app.instance_path, "clinic.db")),
        BASE_URL=os.environ.get("BASE_URL", "http://localhost:5000"),
        ER_NAME=os.environ.get("ER_NAME", "City General Hospital ER"),
        ER_PHONE=os.environ.get("ER_PHONE", "555-0100"),
        EMERGENCY_FEE=os.environ.get("EMERGENCY_FEE", "15–20"),
        CLOCK=None,  # tests replace this with a fixed clock
    )
    if test_config:
        app.config.update(test_config)
    os.makedirs(app.instance_path, exist_ok=True)
    db.init_app(app)

    def now():
        clock = app.config["CLOCK"]
        return clock() if clock else datetime.now().replace(microsecond=0)

    def lang():
        code = request.cookies.get("lang", "en")
        return code if code in i18n.LANGS else "en"

    def t(key, **kw):
        return i18n.t(lang(), key, **kw)

    def when(d_iso, start_time):
        d = datetime.strptime(d_iso, "%Y-%m-%d").date()
        if not start_time:
            return t("today_emergency", date=i18n.fmt_date(lang(), d))
        return t("when", date=i18n.fmt_date(lang(), d), time=start_time)

    def link(token):
        return f"{app.config['BASE_URL']}/a/{token}"

    def text(phone, body):
        sms.send(db.get_db(), phone, body, logic.iso(now()))

    @app.context_processor
    def inject():
        return {"t": t, "lang": lang(), "when": when, "fmt_date": lambda d: i18n.fmt_date(lang(), d),
                "er_name": app.config["ER_NAME"], "er_phone": app.config["ER_PHONE"],
                "fee": app.config["EMERGENCY_FEE"]}

    # ---------------- Patient pages ----------------
    @app.get("/")
    def home():
        conn = db.get_db()
        est = logic.estimate(conn, now())
        return render_template("home.html", est=est)

    @app.get("/lang/<code>")
    def set_lang(code):
        nxt = request.args.get("next", "/")
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        resp = redirect(nxt)
        if code in i18n.LANGS:
            resp.set_cookie("lang", code, max_age=60 * 60 * 24 * 365)
        return resp

    @app.get("/book")
    def book():
        conn = db.get_db()
        n = now()
        resched = request.args.get("resched")
        days = logic.open_days(conn, n)
        chosen = request.args.get("date")
        closed_msg = next_day = next_slot = None
        if chosen:
            try:
                d = datetime.strptime(chosen, "%Y-%m-%d").date()
            except ValueError:
                abort(400)
            if logic.closed_reason(conn, d):
                closed_msg = True
                next_day, next_slot = logic.next_available(conn, d, n)
        else:
            d = days[0] if days else n.date()
        slots = [] if closed_msg else logic.open_slots(conn, d, n)
        return render_template("book.html", days=days, day=d, slots=slots, resched=resched,
                               closed_msg=closed_msg, next_day=next_day, next_slot=next_slot)

    @app.post("/hold/<int:slot_id>")
    def hold(slot_id):
        conn = db.get_db()
        n = now()
        resched = request.form.get("resched") or None
        token = logic.hold_slot(conn, slot_id, n)
        if not token:
            slot = logic.get_slot(conn, slot_id)
            d = datetime.strptime(slot["date"], "%Y-%m-%d").date() if slot else n.date()
            others = logic.open_slots(conn, d, n)
            return render_template("taken.html", slots=others, day=d, resched=resched), 409
        return redirect(url_for("confirm", slot_id=slot_id, h=token, resched=resched))

    @app.route("/confirm/<int:slot_id>", methods=["GET", "POST"])
    def confirm(slot_id):
        conn = db.get_db()
        n = now()
        slot = logic.get_slot(conn, slot_id) or abort(404)
        hold_token = request.values.get("h", "")
        resched = request.values.get("resched") or None
        if request.method == "GET":
            return render_template("confirm.html", slot=slot, h=hold_token, resched=resched, error=None)

        name = logic.clean_name(request.form.get("name"))
        phone = logic.normalize_phone(request.form.get("phone"))
        if not resched and (not name or not phone):
            return render_template("confirm.html", slot=slot, h=hold_token, resched=resched,
                                   error=t("invalid")), 400
        booking, note = logic.confirm_booking(conn, slot_id, hold_token, name, phone, lang(), n,
                                              resched_token=resched)
        if booking is None:
            d = datetime.strptime(slot["date"], "%Y-%m-%d").date()
            return render_template("taken.html", slots=logic.open_slots(conn, d, n), day=d,
                                   resched=resched, expired=True), 409
        text(booking["phone"], i18n.t(booking["lang"], "sms_booked",
                                      when=when(booking["date"], booking["start_time"]),
                                      link=link(booking["token"])))
        msg = "rescheduled_ok" if resched else "booked_ok"
        return render_template("appointment.html", b=booking, msg=msg, note=note)

    @app.route("/emergency", methods=["GET", "POST"])
    def emergency():
        conn = db.get_db()
        n = now()
        closed = logic.closed_reason(conn, n.date())
        if not closed and n.strftime("%H:%M") >= logic.CLOSES_AT:
            closed = "after_hours"
        if request.method == "GET" or closed:
            return render_template("emergency.html", closed=closed, error=None)
        name = logic.clean_name(request.form.get("name"))
        phone = logic.normalize_phone(request.form.get("phone"))
        if not name or not phone:
            return render_template("emergency.html", closed=None, error=t("invalid")), 400
        booking = logic.create_emergency(conn, name, phone, lang(), n)
        return render_template("appointment.html", b=booking, msg="emergency_ok", note=None)

    @app.route("/track", methods=["GET", "POST"])
    def track():
        if request.method == "GET":
            return render_template("track.html", error=None)
        conn = db.get_db()
        name = logic.clean_name(request.form.get("name"))
        phone = logic.normalize_phone(request.form.get("phone"))
        if not name or not phone:
            return render_template("track.html", error=t("invalid")), 400
        found = logic.find_bookings(conn, name, phone, now())
        if not found:
            return render_template("track.html", error=t("not_found")), 404
        if len(found) == 1:
            return render_template("appointment.html", b=found[0], msg=None, note=None)
        return render_template("track_list.html", bookings=found)

    @app.get("/a/<token>")
    def appointment(token):
        b = logic.get_booking(db.get_db(), token) or abort(404)
        return render_template("appointment.html", b=b, msg=None, note=None)

    @app.post("/a/<token>/cancel")
    def cancel(token):
        conn = db.get_db()
        logic.get_booking(conn, token) or abort(404)
        logic.cancel_booking(conn, token)
        return render_template("message.html", msg=t("cancelled_ok"))

    # ---------------- Rep pages ----------------
    def rep_required(view):
        @wraps(view)
        def wrapped(*a, **kw):
            if not session.get("rep_id"):
                return redirect(url_for("rep_login"))
            return view(*a, **kw)
        return wrapped

    @app.route("/rep/login", methods=["GET", "POST"])
    def rep_login():
        error = None
        if request.method == "POST":
            row = db.get_db().execute("SELECT * FROM reps WHERE id = ?",
                                      (request.form.get("rep_id", ""),)).fetchone()
            if row and check_password_hash(row["password_hash"], request.form.get("password", "")):
                session.clear()
                session["rep_id"] = row["id"]
                return redirect(url_for("dashboard"))
            error = "Wrong rep ID or password."
        return render_template("rep_login.html", error=error)

    @app.post("/rep/logout")
    def rep_logout():
        session.clear()
        return redirect(url_for("rep_login"))

    @app.get("/rep")
    @rep_required
    def dashboard():
        conn = db.get_db()
        n = now()
        today = n.date().isoformat()
        q = logic.queue(conn, n.date())
        fees = conn.execute(
            "SELECT * FROM bookings WHERE date = ? AND type = 'emergency' "
            "AND status IN ('in_progress', 'done') AND fee_collected = 0", (today,)).fetchall()
        return render_template(
            "dashboard.html", est=logic.estimate(conn, n), current=logic.current_patient(conn, n),
            queue=q, emergencies=[b for b in q if b["type"] == "emergency"], fees=fees,
            lead=logic.next_shift_lead(conn, n), closed=logic.closed_reason(conn, n.date()),
            rep_id=session["rep_id"])

    @app.get("/rep/calendar")
    @rep_required
    def rep_calendar():
        """Bookings for any day, e.g. next Monday. Defaults to today."""
        from datetime import timedelta
        conn = db.get_db()
        n = now()
        raw = request.args.get("date")
        try:
            d = datetime.strptime(raw, "%Y-%m-%d").date() if raw else n.date()
        except ValueError:
            abort(400)
        closed = logic.closed_reason(conn, d)
        if closed not in ("sunday", "holiday"):
            logic.ensure_slots(conn, d)
        rows = conn.execute(
            "SELECT s.start_time, s.period, s.status AS slot_status, b.name, b.phone, b.type, b.status "
            "FROM slots s LEFT JOIN bookings b ON b.slot_id = s.id "
            "AND b.status IN ('booked', 'in_progress', 'done', 'closed') "
            "WHERE s.date = ? ORDER BY s.start_time", (d.isoformat(),)).fetchall()
        emergencies = conn.execute(
            "SELECT name, phone, status, created_at FROM bookings "
            "WHERE date = ? AND type = 'emergency' AND status != 'cancelled' ORDER BY created_at",
            (d.isoformat(),)).fetchall()
        week = [n.date() + timedelta(days=i) for i in range(16)]
        week = [x for x in week if x.weekday() != 6][:14]
        prev, nxt = d - timedelta(days=1), d + timedelta(days=1)
        if prev.weekday() == 6:
            prev -= timedelta(days=1)
        if nxt.weekday() == 6:
            nxt += timedelta(days=1)
        return render_template("rep_calendar.html", day=d, rows=rows, emergencies=emergencies,
                               closed=closed, week=week, prev=prev, next=nxt)
    @app.post("/rep/done")
    @rep_required
    def rep_done():
        logic.patient_done(db.get_db(), session["rep_id"], now())
        return redirect(url_for("dashboard"))

    @app.post("/rep/fee/<int:booking_id>")
    @rep_required
    def rep_fee(booking_id):
        conn = db.get_db()
        conn.execute("UPDATE bookings SET fee_collected = 1 WHERE id = ?", (booking_id,))
        conn.commit()
        return redirect(url_for("dashboard"))

    @app.route("/rep/close", methods=["GET", "POST"])
    @rep_required
    def rep_close():
        if request.method == "GET":
            return render_template("close_confirm.html")
        if request.form.get("confirm") != "yes":
            return redirect(url_for("dashboard"))
        conn = db.get_db()
        for b in logic.close_today(conn, now()):
            text(b["phone"], i18n.t(b["lang"], "sms_closed", link=link(b["token"])))
        return redirect(url_for("dashboard"))

    @app.post("/rep/reopen")
    @rep_required
    def rep_reopen():
        """Undo an unplanned closure for today. Holidays and Sundays can't be reopened."""
        conn = db.get_db()
        conn.execute("DELETE FROM closures WHERE date = ? AND reason = 'unplanned'",
                     (now().date().isoformat(),))
        conn.commit()
        return redirect(url_for("dashboard"))

    # ---------------- Admin commands ----------------
    @app.cli.command("create-rep")
    @click.argument("rep_id")
    @click.argument("name")
    @click.argument("password")
    def create_rep(rep_id, name, password):
        """flask create-rep REP_ID NAME PASSWORD"""
        conn = db.get_db()
        conn.execute("INSERT OR REPLACE INTO reps(id, name, password_hash) VALUES (?, ?, ?)",
                     (rep_id, name, generate_password_hash(password)))
        conn.commit()
        click.echo(f"Rep {rep_id} saved.")

    @app.cli.command("assign-shift")
    @click.argument("date")
    @click.argument("period", type=click.Choice(["morning", "afternoon"]))
    @click.argument("rep_id")
    def assign_shift(date, period, rep_id):
        """flask assign-shift YYYY-MM-DD morning|afternoon REP_ID"""
        conn = db.get_db()
        conn.execute("INSERT OR REPLACE INTO shifts(date, period, rep_id) VALUES (?, ?, ?)",
                     (date, period, rep_id))
        conn.commit()
        click.echo("Shift saved.")

    @app.cli.command("send-reminders")
    def send_reminders():
        """Send 24-hour reminders. Run hourly (cron / Render Cron Job / PythonAnywhere task)."""
        conn = db.get_db()
        n = now()
        count = 0
        for b in logic.due_reminders(conn, n):
            d = datetime.strptime(b["date"], "%Y-%m-%d").date()
            w = i18n.t(b["lang"], "when", date=i18n.fmt_date(b["lang"], d), time=b["start_time"])
            sms.send(conn, b["phone"], i18n.t(b["lang"], "sms_reminder", when=w, link=link(b["token"])),
                     logic.iso(n))
            logic.mark_reminded(conn, b["id"])
            count += 1
        click.echo(f"{count} reminder(s) sent.")

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)