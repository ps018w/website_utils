#!/usr/bin/env python3
"""Send the latest saved website-check email body - run with: python test_email.py"""
import os
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if key not in ("EMAIL_USER", "EMAIL_APP_PASSWORD") or key in os.environ:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip().strip("\"'")
        os.environ[key] = value


def load_saved_email_body() -> tuple[str, str, str]:
    reports = ROOT / "reports"
    candidates = (
        datetime.now().strftime("check_email_body_%Y-%m-%d"),
        "check_email_body_latest",
    )
    for stem in candidates:
        text_path = reports / f"{stem}.txt"
        html_path = reports / f"{stem}.html"
        if text_path.is_file() and html_path.is_file():
            text_body = text_path.read_text(encoding="utf-8")
            html_body = html_path.read_text(encoding="utf-8")
            if not text_body.strip() or not html_body.strip():
                raise ValueError(f"Saved email body is empty: {text_path} or {html_path}")
            return text_body, html_body, stem
    expected = " or ".join(
        f"{reports / (stem + '.txt')} and {reports / (stem + '.html')}"
        for stem in candidates
    )
    raise FileNotFoundError(f"Could not find a complete saved email body pair: {expected}")


def build_message(user: str, text_body: str, html_body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = user
    msg["To"] = user
    msg["Subject"] = (
        f"Website Checker - saved email body test "
        f"{datetime.now():%Y-%m-%d %H:%M}"
    )
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    return msg


def main() -> int:
    load_env_file(ROOT / "config.env")
    user = os.environ.get("EMAIL_USER", "").strip()
    pwd = os.environ.get("EMAIL_APP_PASSWORD", "").replace(" ", "").strip().strip("\"'")

    print(f"EMAIL_USER          : '{user}'")
    print(f"EMAIL_APP_PASSWORD  : {'set' if pwd else 'missing'} ({len(pwd)} chars)")

    if not user or not pwd:
        raise SystemExit("ERROR: EMAIL_USER or EMAIL_APP_PASSWORD is not set.")
    if len(pwd) != 16:
        print(f"WARNING: App password should be 16 chars, got {len(pwd)}.")

    text_body, html_body, body_source = load_saved_email_body()
    msg = build_message(user, text_body, html_body)

    ctx = ssl.create_default_context()
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as srv:
            srv.ehlo()
            srv.starttls(context=ctx)
            srv.ehlo()
            srv.login(user, pwd)
            srv.send_message(msg)
        print(f"SUCCESS: saved {body_source} email body sent to {user}")
    except smtplib.SMTPAuthenticationError as exc:
        raise SystemExit(
            f"AUTH FAILED: {exc}\n"
            "-> Make sure you used an App Password, not your Gmail password.\n"
            "   Create one at: https://myaccount.google.com/apppasswords"
        ) from exc
    except Exception as exc:
        raise SystemExit(f"FAILED: {exc}") from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
