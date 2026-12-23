import base64
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import cbor2
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import analytics
import app
import appattest
import dining
import mailbox
import nightly
import reports
import state
from scraper import LoginFailed, NoAccounts


def flex_page(student="12345"):
    return {"account": "Resident Flex", "html": f"""
<aside aria-label="Customer Information"><h2>Customer Information</h2><div><span>Account</span> <b>{student}</b></div></aside>
<table><tr><th class="jsa_month">Oct 3, 2026 12:05PM</th>
<td class="jsa_desc"><details><summary>CFA 2</summary><div role="region"><table class="jsa_transactions">
<tr role="row"><td headers="item">Nuggets</td><td headers="quantity">1</td><td headers="unit">9.50</td><td headers="subtotal">9.50</td></tr>
</table></div></details></td><td class="jsa_amount">-9.50</td><td class="jsa_balance">190.50</td></tr></table>"""}


def activity(student="12345", balance=180.25):
    pages = [flex_page(student), {"account": "Tiger Cash", "html": flex_page(student)["html"]},
             {"account": "Resident Meals", "html": '<table><td class="jsa_desc">Automated Reset</td></table>'}]
    return ([], [{"date": "Oct 4, 2026 6:00PM", "location": "Commons 1"}],
            {"Resident Flex": balance, "Tiger Cash": 50.0, "Resident Meals": 11.0}, pages)


# After finals Atrium lists only the account that isn't a meal plan, with no rows.
EMPTY = ([], [], {"Ouachita Dollars": 0.0},
         [{"account": "Ouachita Dollars", "html": flex_page()["html"].split("<table>")[0]}])


class FakeApple:
    """A stand-in for Apple's attestation service, with its own root certificate."""

    def __init__(self):
        self.root_key, self.key = ec.generate_private_key(ec.SECP384R1()), ec.generate_private_key(ec.SECP384R1())
        self.root = self._certificate("root", self.root_key.public_key(), "root", self.root_key, ca=True)
        self.issuer = self._certificate("issuer", self.key.public_key(), "root", self.root_key, ca=True)

    def _certificate(self, subject, public, issuer, signer, ca=False, nonce=None):
        name = lambda text: x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, text)])
        now = datetime.now(timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name(issuer)).public_key(public)
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                   .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca, None), True))
        if nonce:
            builder = builder.add_extension(x509.UnrecognizedExtension(appattest._NONCE, appattest._NONCE_DER + nonce), False)
        return builder.sign(signer, hashes.SHA384())

    def attest(self, client_data: str, app_id=appattest.APP_ID, environment=b"appattest" + b"\0" * 7):
        public = ec.generate_private_key(ec.SECP256R1()).public_key()
        key_id = hashlib.sha256(public.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)).digest()
        auth = (hashlib.sha256(app_id.encode()).digest() + b"\x40" + b"\0" * 4 + environment
                + len(key_id).to_bytes(2, "big") + key_id)
        nonce = hashlib.sha256(auth + hashlib.sha256(client_data.encode()).digest()).digest()
        leaf = self._certificate("leaf", public, "issuer", self.key, nonce=nonce)
        chain = [c.public_bytes(Encoding.DER) for c in (leaf, self.issuer)]
        statement = cbor2.dumps({"fmt": "apple-appattest", "attStmt": {"x5c": chain, "receipt": b""}, "authData": auth})
        return {"attestation": base64.b64encode(statement).decode(), "key_id": base64.b64encode(key_id).decode(),
                "client_data": client_data}


class DiningTests(unittest.TestCase):
    def setUp(self):
        self._on(date(2026, 10, 5))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.apple = FakeApple()
        self.fetch = mock.Mock(return_value=activity())
        for target, name, value in [
            (mailbox, "CREDENTIALS_DIR", os.path.join(self.tmp.name, "credentials")),
            (state, "DB_FILE", os.path.join(self.tmp.name, "state.db")),
            (app, "ARCHIVE_DIR", os.path.join(self.tmp.name, "archive")),
            (nightly, "LATEST_DIR", os.path.join(self.tmp.name, "latest")), (nightly, "fetch_activity", self.fetch),
            (analytics, "DB_FILE", os.path.join(self.tmp.name, "analytics.db")),
            (analytics, "SALT_FILE", os.path.join(self.tmp.name, "salt")), (analytics, "_salt", None),
            (dining, "fetch_activity", self.fetch), (dining, "_unproven", []), (reports, "_recent", []), (appattest, "ROOT", self.apple.root)]:
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self._settle)
        self.client = app.app.test_client()

    def _on(self, day):
        patch = mock.patch.object(app, "_today", lambda: day)
        patch.start()
        self.addCleanup(patch.stop)

    def _refresh(self, token):
        with mock.patch.object(dining, "REFRESH_EVERY", -1):
            self._dining(token, "?refresh=1")
            self._settle()
        return self._dining(token).json

    def _archive(self, student="12345", stamp="20261124T120000", **dates):
        purchases, swipes, balances, pages = activity(student, balance=33.0)
        os.makedirs(app.ARCHIVE_DIR, exist_ok=True)
        with open(os.path.join(app.ARCHIVE_DIR, f"{stamp}-{student}.json"), "w", encoding="utf-8") as f:
            json.dump({"archived_at": stamp, "student_id": student, "balances": balances, "purchases": purchases,
                       "swipes": swipes, "pages": pages, **dates}, f)

    def _settle(self):
        deadline = time.time() + 5
        while dining._running and time.time() < deadline:
            time.sleep(0.01)

    def _website_login(self, tag="abc123", student="12345", email="doe12345@obu.edu", received="2026-10-01T00:00:00"):
        mailbox.save_credentials(tag, {"username": "u", "password": "p", "name": "Pat Doe", "student_id": student,
                                       "email": email, "received_at": received})

    def _claim(self, username="doe12345", challenge=None, **attest):
        challenge = challenge or self.client.post("/api/app/challenge").json["challenge"]
        return self.apple.attest(json.dumps({"challenge": challenge, "username": username}), **attest)

    def _connect(self, **claim):
        return self.client.post("/api/app/connect", json=self._claim(**claim))

    def _dining(self, token, query=""):
        return self.client.get("/api/app/dining" + query, headers={"Authorization": f"Bearer {token}"})

    def _invite(self, address, password="hunter2"):
        raw = ("From: Atrium <noreply@atriumcampus.com>\r\nSubject: Guest Access\r\nContent-Type: text/plain\r\n\r\n"
               f"Name: Pat Doe\nPassword: {password}\n").encode()
        with mock.patch.dict(os.environ, {"CREDENTIAL_SECRET": "s", "NTFY_URL": ""}):
            return self.client.post("/api/inbound", data=raw, headers={"X-Credential-Secret": "s", "X-Envelope-To": address}).status_code

    def test_a_student_already_on_the_website_connects_with_no_setup(self):
        self._website_login("old123", received="2026-09-01T00:00:00")
        self._website_login("abc123")
        self._website_login("zzz999", student="54321", email="roe54321@obu.edu", received="2026-12-01T00:00:00")
        made = self._connect(username="DOE12345")
        self.assertEqual((made.status_code, made.json["guest_email"]), (201, None))
        self._settle()
        body = self._dining(made.json["token"])
        self.assertEqual((body.json["status"], body.json["guest_email"]), ("ready", None))
        self.assertEqual(body.headers["Cache-Control"], "private, no-store")
        self.assertNotIn("abc123", body.get_data(as_text=True))
        data = body.json["dining"]
        # Tiger Cash isn't Flex, so its balance and purchases stay out.
        self.assertEqual((data["flex"]["balance"], data["flex"]["started_with"], data["flex"]["spent"]), (180.25, 200.0, 9.5))
        self.assertEqual(data["meals"], [{"name": "Resident Meals", "left": 11, "weekly": True}])
        self.assertEqual([e["place"] for e in data["recent"]], ["the Caf", "CFA"])

        # Disconnecting the phone leaves the website's own login alone.
        headers = {"Authorization": f"Bearer {made.json['token']}"}
        self.assertEqual(self.client.delete("/api/app/devices", headers=headers).status_code, 204)
        self.assertIsNotNone(mailbox.load_credentials("abc123"))
        self.assertEqual(self._dining(made.json["token"]).status_code, 401)

    def test_a_new_student_adds_a_guest_and_sees_flex(self):
        for made in (self._connect(), self.client.post("/api/app/devices")):  # proven, then not
            self.assertEqual(made.status_code, 201)
            token, address = made.json["token"], made.json["guest_email"]
            self.assertRegex(address, r"^[a-z0-9]{20}@stu\.exposed$")
            self.assertEqual(self._dining(token).json["status"], "waiting")
            self.assertEqual(self._invite(address), 200)
            self._settle()
            self.assertEqual(self._dining(token).json["dining"]["flex"]["balance"], 180.25)

    def test_only_the_real_app_can_claim_a_student(self):
        self._website_login()
        good = self._claim()
        elsewhere = FakeApple()
        challenge = self.client.post("/api/app/challenge").json["challenge"]
        for bad in (
            self._claim(app_id="ABCDE12345.com.drewdettmer.betterinfo"),
            self._claim(environment=b"appattestdevelop"),
            elsewhere.attest(good["client_data"]),
            {**good, "client_data": good["client_data"].replace("12345", "54321")},
            {**good, "key_id": base64.b64encode(b"x" * 32).decode()},
            {**good, "attestation": "AAAA"},
            self._claim(challenge="1.x.y"), self._claim(challenge=challenge + "x"),
            self._claim(username="../../etc"), self._claim(username=None),
        ):
            self.assertEqual(self.client.post("/api/app/connect", json=bad).status_code, 403)
        self.assertEqual(self.client.post("/api/app/connect", json={"username": "doe12345"}).status_code, 400)
        self.assertEqual(self.client.post("/api/app/connect", json=good).status_code, 201)
        self.assertEqual(self.client.post("/api/app/connect", json=good).status_code, 403)  # one use

    def test_nothing_is_readable_without_a_token(self):
        self._website_login()
        self.client.set_cookie(app.INBOX_COOKIE, "abc123")
        for header in ({}, {"Authorization": "Bearer abc123"}, {"Authorization": "Bearer " + "x" * 43}):
            self.assertEqual(self.client.get("/api/app/dining", headers=header).status_code, 401)
            self.assertEqual(self.client.delete("/api/app/devices", headers=header).status_code, 401)

    def test_a_phone_never_sees_another_students_login(self):
        self._website_login()
        token = self._connect().json["token"]
        self._settle()
        self.fetch.return_value = activity("54321", 5.0)  # someone else's invite lands in the same inbox
        self.assertEqual(self._invite("abc123@stu.exposed"), 200)
        self._settle()
        self.assertEqual(self._dining(token).status_code, 401)

    def test_disconnecting_during_a_read_leaves_nothing_behind(self):
        made = self.client.post("/api/app/devices").json
        tag = made["guest_email"].split("@")[0]
        started, gate = threading.Event(), threading.Event()
        self.fetch.side_effect = lambda *a: (started.set(), gate.wait(5), activity())[2]
        self._invite(made["guest_email"])
        started.wait(5)
        self.client.delete("/api/app/devices", headers={"Authorization": f"Bearer {made['token']}"})
        gate.set()
        self._settle()
        self.assertIsNone(mailbox.load_credentials(tag))
        self.assertEqual(dining._row(tag), {})
        self.assertEqual(self._invite(made["guest_email"]), 422)

    def test_a_new_invite_during_a_read_wins(self):
        self._website_login()
        started, gate = threading.Event(), threading.Event()

        def fetch(username, password, *dates):
            if password == "p":
                started.set()
                gate.wait(5)
                raise LoginFailed("old password")
            return activity(balance=42.0)
        self.fetch.side_effect = fetch
        token = self._connect().json["token"]
        started.wait(5)
        self._invite("abc123@stu.exposed", password="new")
        gate.set()
        self._settle()
        self.assertEqual(mailbox.load_credentials("abc123")["password"], "new")
        self.assertEqual(self._dining(token).json["dining"]["flex"]["balance"], 42.0)

    def test_refreshes_are_spaced_out_and_shared(self):
        self._website_login()
        gate = threading.Event()
        self.fetch.side_effect = lambda *a: gate.wait(5) and activity()
        token = self._connect().json["token"]
        self.assertEqual(self._dining(token, "?refresh=1").json["status"], "loading")
        gate.set()
        self._settle()
        self._dining(token, "?refresh=1")
        self.assertEqual(self.fetch.call_count, 1)

    def test_a_refused_login_is_reported_and_the_last_numbers_stay(self):
        self._website_login()
        token = self._connect().json["token"]
        self._settle()
        self.fetch.side_effect = LoginFailed("no")
        with mock.patch.object(dining, "REFRESH_EVERY", -1):
            self._dining(token, "?refresh=1")
            self._settle()
        body = self._dining(token).json
        self.assertEqual((body["status"], body["error"]), ("disconnected", "login_failed"))
        self.assertEqual(body["dining"]["flex"]["balance"], 180.25)
        # The same phone is one step from working again, at an address that was never used before.
        self.fetch.side_effect = None
        self.fetch.return_value = activity(balance=42.0)
        self.assertRegex(body["guest_email"], r"^[a-z0-9]{20}@stu\.exposed$")
        self.assertEqual(self._invite(body["guest_email"]), 200)
        self._settle()
        body = self._dining(token).json
        self.assertEqual((body["status"], body["dining"]["flex"]["balance"]), ("ready", 42.0))

    def _refuse(self, *refused):
        def fetch(username, password, *dates):
            if password in refused:
                raise LoginFailed("no")
            return activity(balance=42.0)
        self.fetch.side_effect = fetch

    def _until_settled(self, token):
        for _ in range(10):
            body = self._dining(token).json
            self._settle()
            if body["status"] != "loading":
                return body
        self.fail("still loading")

    def test_connecting_skips_every_saved_login_that_no_longer_works(self):
        for i, password in enumerate(["works", "dead", "dead"]):
            self._website_login(f"site0{i}", received=f"2026-10-0{i + 1}T00:00:00")
            mailbox.save_credentials(f"site0{i}", {**mailbox.load_credentials(f"site0{i}"), "password": password})
        self._refuse("dead")
        token = self._connect().json["token"]
        self._settle()
        body = self._until_settled(token)
        self.assertEqual((body["status"], body["guest_email"]), ("ready", None))
        self.assertEqual(body["dining"]["flex"]["balance"], 42.0)

        # Once none of them work, the phone goes to setup, not to an error.
        self._refuse("dead", "works")
        token = self._connect().json["token"]
        self._settle()
        self._refresh(token)
        body = self._until_settled(token)
        self.assertRegex(body["guest_email"], r"^[a-z0-9]{20}@stu\.exposed$")
        self.assertEqual(os.listdir(mailbox.CREDENTIALS_DIR), [])

    def test_a_first_connection_to_a_dead_login_goes_to_setup(self):
        self._website_login()
        self._refuse("p")
        token = self._connect().json["token"]
        self._settle()
        body = self._until_settled(token)
        self.assertEqual((body["status"], body["error"], body["dining"]), ("waiting", None, None))
        self.assertIsNotNone(body["guest_email"])

    def test_a_phone_that_proved_nothing_never_moves_to_a_saved_login(self):
        made = self.client.post("/api/app/devices").json
        self._invite(made["guest_email"])
        self._settle()
        self._website_login()
        self._refuse("hunter2")
        body = self._refresh(made["token"])
        self.assertEqual(body["status"], "disconnected")
        self.assertNotIn(body["guest_email"], (None, made["guest_email"]))

    def test_a_login_the_website_removed_leads_to_setup(self):
        self._website_login()
        token = self._connect().json["token"]
        self._settle()
        mailbox.delete_credentials("abc123")
        body = self._dining(token).json
        self.assertEqual((body["status"], body["dining"]["flex"]["balance"]), ("disconnected", 180.25))
        self.assertEqual(self._dining(token).json["guest_email"], body["guest_email"])  # and stays put
        self.assertIsNotNone(body["guest_email"])

    def test_an_empty_read_never_replaces_a_good_snapshot_of_the_semester(self):
        self._website_login()
        token = self._connect().json["token"]
        self._settle()
        before = self._dining(token).json
        self.assertEqual((before["dining"]["semester"], before["dining"]["ended"]), ("Fall 2026", False))
        self.assertIsNotNone(before["dining"]["flex"]["days_left"])
        self.assertIsNotNone(before["dining"]["flex"]["week_budget"])

        self._on(date(2027, 1, 5))  # Atrium has dropped the plan's accounts, then every account
        for gone in ({"return_value": EMPTY}, {"side_effect": NoAccounts("none")}):
            self.fetch.configure_mock(**gone)
            after = self._refresh(token)
            self.assertEqual((after["status"], after["error"], after["updated"]), ("ready", None, before["updated"]))
            self.assertEqual((after["dining"]["semester"], after["dining"]["ended"]), ("Fall 2026", True))
            self.assertEqual(after["dining"]["recent"], before["dining"]["recent"])
            flex = after["dining"]["flex"]
            self.assertEqual((flex["balance"], flex["started_with"], flex["spent"]), (180.25, 200.0, 9.5))
            for key in ("week_budget", "week_spent", "pace_per_week", "projected_left", "runs_out", "days_left"):
                self.assertIsNone(flex[key])

        self._on(date(2027, 1, 12))  # classes begin: an empty new semester does replace the old one
        self.fetch.configure_mock(side_effect=None, return_value=EMPTY)
        fresh = self._refresh(token)["dining"]
        self.assertEqual((fresh["semester"], fresh["ended"], fresh["flex"], fresh["recent"]), ("Spring 2027", False, None, []))

    def test_between_semesters_a_new_phone_gets_the_students_own_archived_run(self):
        self._website_login()
        self._archive()
        self._archive("54321", "20261210T120000")  # newer, but another student's
        self._on(date(2026, 12, 23))
        self.fetch.return_value = EMPTY
        token = self._connect().json["token"]
        self._settle()
        got = self._dining(token).json
        self.assertEqual((got["dining"]["semester"], got["dining"]["ended"]), ("Fall 2026", True))
        self.assertEqual(got["dining"]["flex"]["balance"], 33.0)
        self.assertEqual(len(got["dining"]["recent"]), 2)
        self.assertEqual(got["updated"], datetime(2026, 11, 24, 12).timestamp())  # when it was really read

    def _step(self, *when):
        """One look by the nightly reader at this campus time."""
        now = datetime(*when, tzinfo=nightly.ZoneInfo("America/Chicago"))
        self._on(now.date())
        with mock.patch.object(nightly, "_now", lambda: now):
            return nightly.step(app._semester_dates, app._keep_latest, threading.BoundedSemaphore(1))

    def test_nightly_reads_everyone_once_spread_over_the_night(self):
        for n in range(4):
            self._website_login(f"abc12{n}", f"1234{n}")
        self._website_login("old123", "12340", received="2026-09-01T00:00:00")  # a student's older login
        self.assertEqual(self._step(2026, 10, 5, 21, 59), nightly.NAP)
        self.fetch.assert_not_called()
        self.assertEqual(self._step(2026, 10, 5, 22), 2 * 3600)  # 4 left, 8 hours
        self.assertEqual(self._step(2026, 10, 6, 0), 2 * 3600)
        self.assertEqual(self._step(2026, 10, 6, 2), 2 * 3600)
        self.assertEqual(self._step(2026, 10, 6, 4), 2 * 3600)
        self.assertEqual(self._step(2026, 10, 6, 5), nightly.NAP)
        self.assertEqual(self.fetch.call_count, 4)
        self._step(2026, 10, 6, 22)  # the next night starts over
        self.assertEqual(self.fetch.call_count, 5)

    def test_a_phone_shows_the_last_nightly_read_after_the_plan_is_gone(self):
        self._website_login()
        self._archive()
        self._step(2026, 12, 17, 23)
        self._step(2026, 12, 18, 23)  # still there a night later: fine
        self.fetch.return_value = EMPTY
        self._step(2026, 12, 19, 23)
        calls = self.fetch.call_count
        self._step(2027, 1, 2, 23)  # long over, so Atrium is left alone
        self.assertEqual(self.fetch.call_count, calls)
        token = self._connect().json["token"]
        self._settle()
        got = self._dining(token).json["dining"]
        self.assertEqual((got["semester"], got["flex"]["balance"], len(got["recent"])), ("Fall 2026", 180.25, 2))

    def test_nightly_misses_keep_the_login_and_go_weekly(self):
        self._website_login()
        self.fetch.side_effect = LoginFailed("maintenance")
        for day in range(5, 12):
            self._step(2026, 10, day, 23)
        self.assertEqual(self.fetch.call_count, 3)
        self.assertIsNotNone(mailbox.load_credentials("abc123"))
        self._step(2026, 10, 14, 23)
        self.assertEqual(self.fetch.call_count, 4)
        self._website_login(received="2026-10-15T00:00:00")  # a new invite is tried right away
        self._step(2026, 10, 15, 23)
        self.assertEqual(self.fetch.call_count, 5)

    def test_disconnecting_an_app_login_drops_its_kept_statement(self):
        made = self._connect()
        self._invite(made.json["guest_email"])
        self._settle()
        self._dining(made.json["token"], "?refresh=1")
        self._settle()
        self._step(2026, 10, 5, 23)
        self.assertEqual(len(os.listdir(nightly.LATEST_DIR)), 1)
        self.client.delete("/api/app/devices", headers={"Authorization": f"Bearer {made.json['token']}"})
        self.assertEqual(os.listdir(nightly.LATEST_DIR), [])

    def test_nothing_saved_between_semesters_is_an_empty_ended_semester(self):
        self._website_login()
        self._on(date(2026, 12, 23))
        self.fetch.side_effect = NoAccounts("none")
        token = self._connect().json["token"]
        self._settle()
        got = self._dining(token).json
        self.assertEqual((got["status"], got["error"]), ("ready", None))
        self.assertEqual(got["dining"], {"semester": "Fall 2026", "ended": True, "flex": None, "meals": [], "recent": []})

    def test_an_app_inbox_address_opens_nothing_on_the_website(self):
        made = self._connect()
        tag = made.json["guest_email"].split("@")[0]
        self.assertEqual(self._invite(made.json["guest_email"]), 200)
        self._settle()
        self.client.set_cookie(app.INBOX_COOKIE, tag)
        with mock.patch.object(app, "_start_job") as started:
            self.client.post("/start")
        started.assert_not_called()

    def test_a_snapshot_only_goes_to_the_student_it_is_about(self):
        self._website_login()
        token = self._connect().json["token"]
        self._settle()
        phone = dining.device(f"Bearer {token}")
        with state.connect() as con:
            con.execute("UPDATE dining SET student = '54321'")
        self.assertIsNone(dining.status(phone)["dining"])
        dining.disconnect(phone)
        self.assertIsNone(dining.status(phone))

    def test_the_week_is_an_even_share_of_what_was_left_on_sunday(self):
        bought = lambda day, paid: {"date": f"Oct {day}, 2026 12:05PM", "items": [], "total": paid}
        with mock.patch.object(dining, "flex_paid", lambda p: p["total"]):
            # Wednesday, Oct 7. Sunday was Oct 4, and 32 days later makes five weeks from Sunday.
            got = dining.week([bought(3, 50.0), bought(4, 6.0), bought(6, 4.0)], 90.0, {"days_left": 32}, date(2026, 10, 7))
            self.assertEqual(got, {"week_budget": 20.0, "week_spent": 10.0})
            # In the last week, everything left is this week's.
            self.assertEqual(dining.week([], 12.0, {"days_left": 2}, date(2026, 10, 7))["week_budget"], 12.0)
            self.assertIsNone(dining.week([], 12.0, None, date(2026, 10, 7))["week_budget"])

    def test_setups_without_proof_are_limited(self):
        codes = [self.client.post("/api/app/devices").status_code for _ in range(dining.UNPROVEN_LIMIT + 1)]
        self.assertEqual(codes[-2:], [201, 503])
        self.assertEqual(self._connect().status_code, 201)


    def test_reports_from_the_app_are_counted(self):
        report = {"page": "schedule", "problem": "Schedule courses not found", "app": "1.2.0 (202612232100)", "ios": "26.2",
                  "layout": "listtable 12x10, table 3x2; Seq#, Time Slot"}
        for _ in range(3):
            self.assertEqual(self.client.post("/api/app/reports", json=report).status_code, 204)
        got = self.client.get("/api/app/reports").get_json()
        self.assertEqual([(r["page"], r["count"]) for r in got], [("schedule", 3)])
        for bad in [None, [], {}, {**report, "layout": "<b>x</b>"}, {**report, "page": "a" * 99}, {**report, "ios": 26}]:
            self.assertEqual(self.client.post("/api/app/reports", json=bad).status_code, 400)
        with mock.patch.object(reports, "LIMIT", 4):
            self.assertEqual(self.client.post("/api/app/reports", json=report).status_code, 204)
            self.assertEqual(self.client.post("/api/app/reports", json=report).status_code, 400)
        with mock.patch.object(reports, "MAX_KINDS", 2):
            for name in ("a", "b", "c"):
                self.client.post("/api/app/reports", json={**report, "page": name})
        self.assertEqual(len(self.client.get("/api/app/reports").get_json()), 2)


if __name__ == "__main__":
    unittest.main()
