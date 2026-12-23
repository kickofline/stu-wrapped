"""Dining for the Better INFO iPhone app: Flex Bucks and meals left, plus recent purchases.

The site has no accounts, so a phone proves which student it belongs to. The app signs in to
INFO (OBU's student portal) and sends the username INFO accepted, inside an Apple App Attest
statement, so only the real app can make the claim (appattest.py). If that student already has a
saved Flex guest login here, the phone reads through it. Otherwise it gets a new inbox to add as
a Flex Bucks guest. A phone holds a random token; only its sha256 is stored.

Reads are light: no AI pass, no archive, no campus stats. Only the latest snapshot is kept.
After finals Atrium drops the semester's meal plan accounts, so a read that finds less than we
already have never replaces it: the last semester stays up until the next one starts.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import traceback
from contextlib import closing
from datetime import date, datetime, timedelta

import mailbox
import nightly
import state
from insights import flex_paid, parse_when, spot_name
from mailbox import delete_credentials, load_credentials
from name_map import expand_name
from scraper import (LoginFailed, LoginLimited, NoAccounts, fetch_activity, flex_purchases,
                     statement_student_id, weekly_meal_plans)

CHALLENGE_TTL = 5 * 60
REFRESH_EVERY = 5 * 60      # seconds between reads of one student's account
PENDING_TTL = 7 * 24 * 3600  # a new inbox that never got its guest invite
UNPROVEN_LIMIT, UNPROVEN_WINDOW = 30, 600  # setups without App Attest, across everyone
MAX_READS = 24               # accounts being read or waiting for a turn, across everyone
RECENT = 40

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_USERNAME_RE = re.compile(r"^([a-z]{3})(\d{5})$")
_running: set[str] = set()  # inboxes being read by this process; a restart simply starts over
_unproven: list[float] = []
# Guards _running, and orders "save what was read" against "forget this phone".
_lock = threading.RLock()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── Proving who a phone belongs to ───────────────────────────────────────────

def new_challenge(secret: str) -> str:
    """A value the app has to sign over soon, so an old statement can't be sent again."""
    body = f"{int(time.time()) + CHALLENGE_TTL}.{secrets.token_urlsafe(16)}"
    return f"{body}.{_sign(body, secret)}"


def _sign(body: str, secret: str) -> str:
    digest = hmac.new(str(secret).encode(), b"dining:" + body.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def use_challenge(value, secret: str) -> bool:
    """True once for a challenge we made in the last few minutes."""
    body, _, signature = value.rpartition(".") if isinstance(value, str) else ("", "", "")
    if not body or not hmac.compare_digest(_sign(body, secret).encode(), signature.encode()):
        return False
    expires, now = int(body.split(".")[0]), time.time()
    if expires < now:
        return False
    with closing(state.connect()) as con:
        con.execute("DELETE FROM used_challenges WHERE expires < ?", (now,))
        return con.execute("INSERT OR IGNORE INTO used_challenges (hash, expires) VALUES (?, ?)",
                           (_hash(value), expires)).rowcount == 1


def student_from_username(username) -> str | None:
    """The five-digit ID in an INFO username such as abc12345, the name part of an OBU email."""
    match = _USERNAME_RE.fullmatch(username.strip().lower()) if isinstance(username, str) else None
    return match.group(2) if match else None


def saved_login(username: str) -> str | None:
    """The inbox with this student's newest saved guest login. Both the ID and the email must
    match what an earlier run read from the student's own Flex statement."""
    username = username.strip().lower()
    return _newest_login(student_id=username[3:], email=f"{username}@obu.edu")


def _newest_login(**owner) -> str | None:
    best = None
    try:
        files = os.listdir(mailbox.CREDENTIALS_DIR)
    except FileNotFoundError:
        return None
    for name in files:
        tag = name.removesuffix(".json")
        login = load_credentials(tag) if name.endswith(".json") and mailbox.is_tag(tag) else None
        if (login and all(login.get(key) == value for key, value in owner.items())
                and (best is None or (login.get("received_at") or "") > best[0])):
            best = (login.get("received_at") or "", tag)
    return best[1] if best else None


# ── Phones ───────────────────────────────────────────────────────────────────

def _add_device(tag: str, student: str | None, owns_login: bool) -> str:
    token = secrets.token_urlsafe(32)
    with closing(state.connect()) as con:
        con.execute("INSERT INTO devices (token_hash, tag, student, owns_login, created) VALUES (?, ?, ?, ?, ?)",
                    (_hash(token), tag, student, int(owns_login), time.time()))
    return token


def link(username: str) -> str | None:
    """A token for the student's existing login, or None when there isn't one."""
    tag = saved_login(username)
    return _add_device(tag, student_from_username(username), False) if tag else None


def register(student: str | None) -> tuple[str, str] | None:
    """(token, new inbox) for a phone that has to add a guest. `student` is None when the phone
    couldn't prove who it is; those are limited. None when there is no room right now."""
    now = time.time()
    if student is None:
        with _lock:
            _unproven[:] = [t for t in _unproven if t > now - UNPROVEN_WINDOW]
            if len(_unproven) >= UNPROVEN_LIMIT:
                return None
            _unproven.append(now)
    with closing(state.connect()) as con:
        con.execute("DELETE FROM devices WHERE owns_login = 1 AND created < ? "
                    "AND NOT EXISTS (SELECT 1 FROM dining WHERE dining.tag = devices.tag)", (now - PENDING_TTL,))
    tag = mailbox.new_tag(mailbox.APP_TAG_LENGTH)
    return _add_device(tag, student, True), tag


def device(authorization: str | None) -> dict | None:
    """The phone behind an `Authorization: Bearer` header."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not _TOKEN_RE.fullmatch(token):
        return None
    with closing(state.connect()) as con:
        row = con.execute("SELECT * FROM devices WHERE token_hash = ?", (_hash(token),)).fetchone()
    return dict(row) if row else None


def connected(tag: str) -> bool:
    with closing(state.connect()) as con:
        return con.execute("SELECT 1 FROM devices WHERE tag = ?", (tag,)).fetchone() is not None


def disconnect(phone: dict) -> None:
    """Forget a phone. The guest login goes too if it was made for the app; a login the
    website also uses stays."""
    with _lock:
        with closing(state.connect()) as con:
            con.execute("DELETE FROM devices WHERE token_hash = ?", (phone["token_hash"],))
        if connected(phone["tag"]):
            return
        with closing(state.connect()) as con:
            con.execute("DELETE FROM dining WHERE tag = ?", (phone["tag"],))
        if len(phone["tag"]) == mailbox.APP_TAG_LENGTH:
            delete_credentials(phone["tag"])
            if phone["student"]:
                nightly.forget(phone["student"])


def _replace_login(tag: str) -> None:
    """The guest login behind this inbox is gone. A phone that proved who its student is moves to
    their next saved login. Any other gets a new inbox, so adding that guest is all that's left."""
    with closing(state.connect()) as con:
        read = con.execute("SELECT * FROM dining WHERE tag = ?", (tag,)).fetchone()
        for phone in con.execute("SELECT * FROM devices WHERE tag = ?", (tag,)).fetchall():
            student = phone["student"]
            other = _newest_login(student_id=student) if student and not phone["owns_login"] else None
            inbox = other or mailbox.new_tag(mailbox.APP_TAG_LENGTH)
            con.execute("UPDATE devices SET tag = ?, owns_login = ?, created = ? WHERE token_hash = ?",
                        (inbox, int(not other), time.time(), phone["token_hash"]))
            if not other and read and read["snapshot"] and read["student"] == student:
                con.execute("INSERT INTO dining (tag, snapshot, student, updated, attempted, error) "
                            "VALUES (?, ?, ?, ?, ?, 'login_failed')",
                            (inbox, read["snapshot"], student, read["updated"], read["attempted"]))
        con.execute("DELETE FROM dining WHERE tag = ?", (tag,))


def check_login(phone: dict) -> None:
    """The website may have removed the login this phone was using."""
    with _lock:
        if not phone["owns_login"] and load_credentials(phone["tag"]) is None:
            _replace_login(phone["tag"])


# ── Reading the account ──────────────────────────────────────────────────────

def week(purchases: list, balance: float, plan: dict | None, today: date) -> dict:
    """This week's share of the Flex there was on Sunday, spread evenly to the end of the
    semester, and what has been spent since."""
    if not plan or not balance or not plan.get("days_left"):
        return {"week_budget": None, "week_spent": None}
    since = (today.weekday() + 1) % 7
    sunday = today - timedelta(days=since)
    spent = round(sum(flex_paid(p) for p in purchases
                      if (when := parse_when(p.get("date", ""), today.year)) and when.date() >= sunday), 2)
    weeks = max(1, (plan["days_left"] + since) / 7)
    return {"week_budget": round((balance + spent) / weeks, 2), "week_spent": spent}


def snapshot(purchases: list, swipes: list, balances: dict, weekly: list, today: date, plan: dict | None,
             semester: str) -> dict:
    """What the app shows. `purchases` are Flex purchases only; `plan` is app._flex_plan's pace,
    None between semesters."""
    flex = [amount for name, amount in balances.items() if "flex" in name.lower()]
    balance = round(sum(flex), 2)
    spent = round(sum(flex_paid(p) for p in purchases), 2)
    # All the Flex this semester. The statement leaves out anything without a receipt, so the
    # highest balance seen before a purchase can be more than what's left plus what was spent.
    highest = max((round((p.get("balance_after") or 0) + flex_paid(p), 2) for p in purchases), default=0)
    recent = []
    for event, amount in [(p, flex_paid(p)) for p in purchases] + [(s, None) for s in swipes]:
        when = parse_when(event.get("date", ""), today.year)
        if when:
            items = [expand_name(i["name"]) for i in event.get("items") or [] if i.get("unit_price")]
            recent.append({"at": when.isoformat(timespec="minutes"), "place": spot_name(event["location"]),
                           "amount": amount, "items": items[:8]})
    recent.sort(key=lambda e: e["at"], reverse=True)
    return {
        "semester": semester,
        "flex": {
            "balance": balance, "started_with": max(balance, round(balance + spent, 2), highest), "spent": spent,
            **{key: (plan or {}).get(key) for key in
               ("end", "days_left", "per_week", "pace_per_week", "projected_left", "runs_out", "ran_out")},
            **week(purchases, balance, plan, today),
        } if flex else None,
        "meals": [{"name": name, "left": int(left), "weekly": name in weekly}
                  for name, left in balances.items() if "meal" in name.lower()],
        "recent": recent[:RECENT],
    }


def as_of(data: dict, semester: str, ended: bool) -> dict:
    """A snapshot as it stands now: once its semester is over there is no budget or pace left."""
    ended = ended or data.get("semester", semester) != semester
    flex = data["flex"]
    if ended and flex:
        flex = {**flex, **dict.fromkeys(("days_left", "per_week", "pace_per_week", "projected_left", "runs_out",
                                         "week_budget", "week_spent"))}
    return {**data, "semester": data.get("semester", semester), "ended": ended, "flex": flex}


def _worth(data: dict | None, semester: str) -> int:
    """How much a snapshot has to show for the semester: events, only a plan, or nothing."""
    if not data or data.get("semester") != semester:
        return 0
    return 2 if data["recent"] else 1 if data["flex"] or data["meals"] else 0


def _same_login(tag: str, invite: dict) -> bool:
    current = load_credentials(tag)
    return bool(current) and all(current.get(k) == invite.get(k) for k in ("username", "password", "received_at"))


def _save(tag: str, invite: dict, data: dict | None, error: str | None, student: str | None = None,
          updated: float | None = None) -> None:
    """Keep what a read found, unless the phone left or a new invite arrived meanwhile.
    `updated` is when the data was read, if that wasn't just now."""
    with _lock:
        if not connected(tag) or not _same_login(tag, invite):
            return
        if error == "login_failed":
            delete_credentials(tag)
            return _replace_login(tag)
        now = time.time()
        with closing(state.connect()) as con:
            if student:
                # A login that turns out to be another student's never reaches this phone.
                con.execute("DELETE FROM devices WHERE tag = ? AND student != ?", (tag, student))
                con.execute("UPDATE devices SET student = ? WHERE tag = ? AND student IS NULL", (student, tag))
            con.execute("INSERT OR IGNORE INTO dining (tag, attempted) VALUES (?, ?)", (tag, now))
            if data is None:
                con.execute("UPDATE dining SET attempted = ?, error = ? WHERE tag = ?", (now, error, tag))
            else:
                con.execute("UPDATE dining SET attempted = ?, error = NULL, snapshot = ?, updated = ?, student = ? WHERE tag = ?",
                            (now, json.dumps(data), updated or now, student, tag))


def _read(tag: str, dates, make_plan, saved_run, slots) -> None:
    try:
        while (invite := load_credentials(tag)) and connected(tag):
            _read_once(tag, invite, dates, make_plan, saved_run, slots)
            with _lock:
                # A new invite that arrived during the read gets a read of its own.
                if load_credentials(tag) is None or _same_login(tag, invite):
                    _running.discard(tag)
                    return
    finally:
        with _lock:
            _running.discard(tag)


def _read_once(tag: str, invite: dict, dates, make_plan, saved_run, slots) -> None:
    start, end, semester, ended = dates

    def build(swipes, balances, pages, end):
        purchases = flex_purchases(pages)
        plan = make_plan(purchases, {"balances": balances, "startdate": start, "enddate": end, "ended": ended}, swipes)
        return snapshot(purchases, swipes, balances, weekly_meal_plans(pages), date.fromisoformat(end), plan, semester)

    try:
        before = _row(tag)
        try:
            with slots:
                _, swipes, balances, pages = fetch_activity(invite["username"], invite["password"], start, end)
            student = statement_student_id(pages)
        except NoAccounts:
            if not ended:
                raise
            # Expected between semesters. The ID is the one an earlier statement gave this same login.
            swipes, balances, pages = [], {}, []
            student = invite.get("student_id") or before.get("student")
        data, updated = build(swipes, balances, pages, end), None
        if _worth(data, semester) < 2 and (run := saved_run(student, start)):
            data = build(run["swipes"], run["balances"], run["pages"], min(end, run["enddate"]))
            updated = datetime.strptime(run["archived_at"], "%Y%m%dT%H%M%S").timestamp()
        if student and before.get("student") == student and before.get("snapshot"):
            kept, last = _worth(json.loads(before["snapshot"]), semester), _worth(data, semester)
            if kept > last or (kept == last and updated and before["updated"] > updated):
                data = None  # what the phone already has is better
        _save(tag, invite, data, None, student, updated)
    except LoginFailed:
        _save(tag, invite, None, "login_failed")
    except LoginLimited:
        _save(tag, invite, None, "busy")
    except NoAccounts:
        _save(tag, invite, None, "no_accounts")
    except Exception:
        print(f"[dining] read failed:\n{traceback.format_exc()}", flush=True)
        _save(tag, invite, None, "unavailable")


def _row(tag: str) -> dict:
    with closing(state.connect()) as con:
        row = con.execute("SELECT * FROM dining WHERE tag = ?", (tag,)).fetchone()
    return dict(row) if row else {}


def refresh(tag: str, dates, make_plan, saved_run, slots) -> None:
    """Start reading this inbox's account, unless it is being read or was read moments ago."""
    with _lock:
        # When it's full, the phone asks again in a moment.
        if (tag in _running or len(_running) >= MAX_READS or load_credentials(tag) is None
                or time.time() - (_row(tag).get("attempted") or 0) < REFRESH_EVERY):
            return
        _running.add(tag)
    threading.Thread(target=_read, args=(tag, dates, make_plan, saved_run, slots), daemon=True).start()


def new_login(tag: str) -> None:
    """A new invite replaced this inbox's login: nothing read through the old one is current."""
    with closing(state.connect()) as con:
        con.execute("DELETE FROM dining WHERE tag = ?", (tag,))


def status(phone: dict) -> dict | None:
    """waiting (for the guest invite), loading, ready, error, or disconnected (the login is gone and
    the numbers are old). None when the phone has been forgotten. `guest_email` is the address to
    add as a guest; a website inbox address is the key to that browser's login, so it stays None."""
    # One query, so a phone cut off a moment ago can't get what was read for the student who replaced it.
    with closing(state.connect()) as con:
        row = con.execute(
            "SELECT devices.tag AS inbox, devices.owns_login, dining.* FROM devices LEFT JOIN dining ON dining.tag = devices.tag "
            "AND (dining.student IS NULL OR devices.student IS NULL OR dining.student = devices.student) "
            "WHERE devices.token_hash = ?", (phone["token_hash"],)).fetchone()
    if row is None:
        return None
    inbox, owns_login = row["inbox"], row["owns_login"]
    row, invite = (dict(row) if row["tag"] else {}), load_credentials(inbox)
    if invite is None:
        name = "disconnected" if row else "waiting"
    elif inbox in _running:
        name = "loading"
    elif row.get("error"):
        name = "error"
    else:
        name = "ready" if row.get("snapshot") else "loading"
    return {"status": name, "error": row.get("error"), "updated": row.get("updated"),
            "guest_email": mailbox.inbox_address(inbox) if owns_login else None,
            "dining": json.loads(row["snapshot"]) if row.get("snapshot") else None}
