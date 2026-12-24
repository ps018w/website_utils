#!/usr/bin/env python3
"""Quick email test - run with: python test_email.py"""
import os, smtplib, ssl
from email.message import EmailMessage
from datetime import datetime

user = os.environ.get("EMAIL_USER", "").strip()
pwd  = os.environ.get("EMAIL_APP_PASSWORD", "").replace(" ", "").strip().strip("\"'")

print(f"EMAIL_USER          : '{user}'")
print(f"EMAIL_APP_PASSWORD  : '{pwd[:4]}{'*' * (len(pwd)-4)}' ({len(pwd)} chars)")

if not user or not pwd:
    raise SystemExit("ERROR: EMAIL_USER or EMAIL_APP_PASSWORD is not set.")
if len(pwd) != 16:
    print(f"WARNING: App password should be 16 chars, got {len(pwd)}.")

msg = EmailMessage()
msg["From"]    = user
msg["To"]      = user
msg["Subject"] = f"Page Lister - email test {datetime.now():%Y-%m-%d %H:%M}"
msg.set_content(f"Test email sent at {datetime.now():%Y-%m-%d %H:%M:%S}.\nIf you can read this, Gmail credentials are working.")

ctx = ssl.create_default_context()
try:
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as srv:
        srv.ehlo()
        srv.starttls(context=ctx)
        srv.ehlo()
        srv.login(user, pwd)
        srv.send_message(msg)
    print("SUCCESS: test email sent to", user)
except smtplib.SMTPAuthenticationError as e:
    raise SystemExit(f"AUTH FAILED: {e}\n-> Make sure you used an App Password, not your Gmail password.\n   Create one at: https://myaccount.google.com/apppasswords")
except Exception as e:
    raise SystemExit(f"FAILED: {e}")
