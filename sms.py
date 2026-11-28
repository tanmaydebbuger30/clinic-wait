"""Text messages.

Every message is written to the sms_outbox table. If Twilio credentials are set
(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM), it is also sent for real.
With no credentials (the $0 setup), messages are only logged.

Twilio trial accounts only accept predefined template names as the message body.
Set TWILIO_TRIAL=1 in .env while on the trial; remove it after upgrading.
"""
import os


def send(conn, phone, body, now_iso):
    sent = 0
    sid = os.environ.get("TWILIO_ACCOUNT_SID")
    token = os.environ.get("TWILIO_AUTH_TOKEN")
    sender = os.environ.get("TWILIO_FROM")
    if sid and token and sender:
        try:
            from twilio.rest import Client  # only needed when actually sending

            to = phone if phone.startswith("+") else "+1" + phone[-10:]
            # On a trial account, send Twilio's predefined template instead of our text
            twilio_body = "sms_appointment_reminders" if os.environ.get("TWILIO_TRIAL") else body
            Client(sid, token).messages.create(to=to, from_=sender, body=twilio_body)
            sent = 1
        except Exception as exc:  # never let a text failure break a booking
            print(f"SMS failed for {phone[-4:]}: {exc}")
    # Always log the full message we intended to send, even in trial mode
    conn.execute(
        "INSERT INTO sms_outbox(phone, body, created_at, sent) VALUES (?, ?, ?, ?)",
        (phone, body, now_iso, sent),
    )
    conn.commit()