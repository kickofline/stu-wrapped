"""Reads every student's account once a night, so the semester's last numbers are never more than
a day old when Atrium drops the meal plan after finals. One account at a time, spaced evenly over
the night, with no AI and nothing shown to anyone: it only replaces the student's kept statement.
"""
import os
import re
import time
import traceback
from contextlib import closing
from datetime import date, datetime, timedelta
from random import choice
from zoneinfo import ZoneInfo

import mailbox
import state
from scraper import LoginFailed, LoginLimited, NoAccounts, fetch_activity, statement_student_id

FIRST_HOUR, HOURS = 22, 8  # 10 PM to 6 AM on campus
NAP = 300                  # seconds between looks when there is nothing to do
MISSES = 3                 # nights in a row with nothing to read before going weekly
DAYS_AFTER = 7             # nights to keep trying once a semester is over
LATEST_DIR = os.path.join(state.DATA_DIR, "latest")  # one file per student and semester


def _now() -> datetime:
    return datetime.now(ZoneInfo("America/Chicago"))


def night_of(now: datetime) -> tuple[date, datetime] | None:
    """(the evening it began, when it ends) of the night `now` is in."""
    start = now.replace(hour=FIRST_HOUR, minute=0, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    end = start + timedelta(hours=HOURS)
    return (start.date(), end) if now < end else None


def _logins() -> dict[str, dict]:
    """tag -> login: each student's newest saved login, so nobody is read twice."""
    with closing(state.connect()) as con:
        phones = {r["tag"]: r["student"] for r in con.execute("SELECT tag, student FROM devices")}
    newest = {}
    for name in os.listdir(mailbox.CREDENTIALS_DIR) if os.path.isdir(mailbox.CREDENTIALS_DIR) else []:
        tag = name.removesuffix(".json")
        login = mailbox.load_credentials(tag) if name.endswith(".json") and mailbox.is_tag(tag) else None
        if not login:
            continue
        student = login.get("student_id") or phones.get(tag) or tag
        if student not in newest or (login.get("received_at") or "") > (newest[student][1].get("received_at") or ""):
            newest[student] = (tag, login)
    return dict(newest.values())


def due(night: date, end: str, ended: bool) -> dict[str, dict]:
    """The logins still to read tonight."""
    if ended and night > date.fromisoformat(end) + timedelta(days=DAYS_AFTER):
        return {}
    with closing(state.connect()) as con:
        rows = {r["tag"]: r for r in con.execute("SELECT * FROM nightly")}

    def is_due(tag, login):
        row = rows.get(tag)
        if row is None or row["received_at"] != (login.get("received_at") or ""):
            return True  # never tried, or a new invite since
        return (night - date.fromisoformat(row["night"])).days >= (7 if row["misses"] >= MISSES else 1)

    return {tag: login for tag, login in _logins().items() if is_due(tag, login)}


def _claim(tag: str, login: dict, night: date) -> bool:
    """Mark a login as tried before reading it, so a restart or a second process can't repeat it."""
    received = login.get("received_at") or ""
    with closing(state.connect()) as con:
        return con.execute(
            "INSERT INTO nightly (tag, night, received_at, misses) VALUES (?, ?, ?, 0) ON CONFLICT (tag) DO UPDATE SET "
            "night = excluded.night, received_at = excluded.received_at, "
            "misses = CASE WHEN nightly.received_at = excluded.received_at THEN nightly.misses ELSE 0 END "
            "WHERE nightly.night != excluded.night OR nightly.received_at != excluded.received_at",
            (tag, night.isoformat(), received)).rowcount == 1


def _read(tag: str, login: dict, start: str, end: str, keep, slots) -> None:
    try:
        with slots:
            purchases, swipes, balances, pages = fetch_activity(login["username"], login["password"], start, end)
        if mailbox.load_credentials(tag) is None:
            return  # disconnected meanwhile
        found = keep(statement_student_id(pages), purchases, swipes, balances, pages, start, end)
    except (LoginFailed, NoAccounts):
        found = False  # the login stays: only the student's own visit may remove it
    except LoginLimited:
        return
    except Exception:
        print(f"[nightly] read failed:\n{traceback.format_exc()}", flush=True)
        return
    with closing(state.connect()) as con:
        con.execute(f"UPDATE nightly SET misses = {'0' if found else 'misses + 1'} WHERE tag = ?", (tag,))


def step(dates, keep, slots) -> float:
    """Read one account if it's night and any are left. Returns the seconds to wait before the next."""
    now = _now()
    night = night_of(now)
    if night is None:
        return NAP
    start, end, _, ended = dates()
    left = due(night[0], end, ended)
    if not left:
        return NAP
    tag = choice(list(left))
    if _claim(tag, left[tag], night[0]):
        _read(tag, left[tag], start, end, keep, slots)
    return max(1.0, (night[1] - _now()).total_seconds() / len(left))


def run(dates, keep, slots) -> None:
    while True:
        try:
            wait = step(dates, keep, slots)
        except Exception:
            print(f"[nightly] {traceback.format_exc()}", flush=True)
            wait = NAP
        time.sleep(wait)


def path(student: str, start: str) -> str:
    if not re.fullmatch(r"\d{5}", student):
        raise ValueError("invalid student ID")
    return os.path.join(LATEST_DIR, f"{start}-{student}.json")


def forget(student: str) -> None:
    """Drop a student's kept statements, unless one of their logins is still saved here."""
    if any(login.get("student_id") == student for login in _logins().values()):
        return
    for name in os.listdir(LATEST_DIR) if os.path.isdir(LATEST_DIR) else []:
        if name.endswith(f"-{student}.json"):
            os.remove(os.path.join(LATEST_DIR, name))
