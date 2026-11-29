# Clinic Wait Time Tracker (v1)

Patients check the clinic's estimated wait from any phone browser (including flip phones,
no JavaScript) and can optionally book, cancel, or reschedule. Desk reps update the queue
with one click. English and Spanish.

## Run it
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
flask --app app create-rep r1 "Ana" changeme        # create a desk rep
flask --app app assign-shift 2026-12-01 morning r1  # optional: shift schedule
flask --app app run                                  # http://localhost:5000  (desk: /rep)
python -m pytest -q                                  # 19 acceptance tests
```
Hourly job for 24-hour reminders: `flask --app app send-reminders`

Settings (env vars): `SECRET_KEY`, `DATABASE`, `BASE_URL`, `ER_NAME`, `ER_PHONE`,
`EMERGENCY_FEE`, and optionally `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM`.
Clinic hours, slots and wait rules are at the top of `logic.py`.

## Files
- `app.py`: routes (patient pages, rep dashboard, admin commands)
- `logic.py`: rules: closed days, slots, 10-min holds, queue, wait estimate
- `db.py`: SQLite schema
- `i18n.py`: English/Spanish text
- `sms.py`: texts (logged to `sms_outbox`; sent only if Twilio is configured)
- `templates/`: server-rendered HTML, no JavaScript
- `tests/test_app.py`: acceptance tests

## Decisions taken for the open [to decide] items
| # | Decision |
|---|---|
| 9 | Wait = time left for current patient (20–40 min minus elapsed) + 20–40 min per patient due now. Shown on next page load. |
| 13 | "Next available" = first open slot on the next open day. |
| 14 | 30+ min without "Patient done": "Still busy", current patient counted as 10 more min; same rule after 40/50/60 min, plus "last updated X min ago". |
| 15 | Rep must confirm before closing; booked patients get a text; ER name/number set in settings. |
| 16 | "Slot open: walk-ins available". No automatic text to the next patient. |
| 17 | "Not updated yet today", with a queue-based estimate if anyone is due. |
| 18 | Hold expired but slot still free: booked anyway with a note. Taken: "someone else took this time" + open times. |

## Click counts
| Action | Clicks |
|---|---|
| Check wait | 0 (home page) |
| Emergency | 2 |
| Track | 2 |
| Book | 3 (default day) |
| Cancel | 3 from home, 1 from the text link |
| Reschedule | 3 from the text link, **5 from home** (fails test 4's "3 or fewer"; within the 5-click constraint) |
For testing Rep_id : r1 
Password : Dave.P@3030

## Known limits of v1 ($0 budget)
- **Texts are only logged** unless Twilio is configured, and Twilio costs money.
- **Hosting:** SQLite needs a persistent disk. Free tiers that wipe the disk on restart
  would lose all bookings. Check the provider's current free-tier terms before deploying.
- Wait updates appear when the patient reloads the page (no JavaScript by design).
- Rep dashboard is English only.
