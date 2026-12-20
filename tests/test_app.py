import atexit
import base64
import io
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

# Import jamais sur la vraie instance : ces variables doivent précéder `import main`.
TEST_INSTANCE = tempfile.TemporaryDirectory()
atexit.register(TEST_INSTANCE.cleanup)
os.environ["INSTANCE_DIR"] = TEST_INSTANCE.name
os.environ["DEV"] = "1"
os.environ["MAIL_CONSOLE"] = "0"
os.environ["SMTP_HOST"] = ""
os.environ["APP_BASE_URL"] = "https://507h.test"
os.environ["PROXY_HOPS"] = "0"
os.environ["SECRET_KEY"] = "cle-de-test-507h"
os.environ["FILE_KEY"] = base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main as m  # noqa: E402


PASSWORD = "mot-de-passe-test"
m.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self.client = m.app.test_client()
        with m.app.app_context():
            db = m.get_db()
            for table in ("documents", "contracts", "email_tokens", "recovery_codes",
                          "rights", "payments", "day_limits", "trainings", "users"):
                db.execute(f"DELETE FROM {table}")
            db.commit()
        with m.FAILS_LOCK:
            m.FAILS.clear()

    def headers(self):
        with self.client.session_transaction() as sess:
            sess["csrf"] = "csrf-de-test"
        return {"X-CSRF-Token": "csrf-de-test"}

    def post_json(self, path, payload):
        return self.client.post(path, json=payload, headers=self.headers())

    def create_user(self, email="user@example.com", verified=1):
        with m.app.app_context():
            db = m.get_db()
            cur = db.execute(
                "INSERT INTO users(email, password_hash, email_verified) VALUES (?,?,?)",
                (email, m.generate_password_hash(PASSWORD, method="pbkdf2:sha256:1000"), verified))
            db.commit()
            return cur.lastrowid

    def set_session(self, uid):
        with m.app.app_context():
            sv = m.get_db().execute("SELECT session_version FROM users WHERE id=?", (uid,)).fetchone()[0]
        with self.client.session_transaction() as sess:
            sess.clear()
            sess.update(uid=uid, sv=sv, csrf="csrf-de-test")

    def scalar(self, query, params=()):
        with m.app.app_context():
            return m.get_db().execute(query, params).fetchone()[0]

    @staticmethod
    def contract_data(**overrides):
        data = {
            "employer": "Studio", "mission": "", "hours": 10,
            "start_date": "2026-01-01", "end_date": "2026-01-02",
            "annexe": 8, "gross": "", "net": "",
        }
        data.update(overrides)
        return data

    def insert_contract(self, uid, **overrides):
        vals = m.parse_contract(self.contract_data(**overrides))
        with m.app.app_context():
            db = m.get_db()
            cur = db.execute(
                "INSERT INTO contracts(user_id, employer, mission, hours, start_date, end_date,"
                " gross_cents, net_cents, comment, job_title, days_worked, annexe, cachets)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (uid, *vals))
            db.commit()
            return cur.lastrowid

    def insert_right(self, uid, **overrides):
        data = {
            "annexe": 8, "opening_type": "renewal", "fct_date": "2026-01-01",
            "start_date": "2026-01-02", "anniversary_date": "2026-12-31",
        }
        data.update(overrides)
        vals = m.parse_rights(data)
        with m.app.app_context():
            db = m.get_db()
            cur = db.execute(m.RIGHT_INSERT, (uid, *vals))
            db.commit()
            return cur.lastrowid

    def test_auth_body_limit(self):
        response = self.post_json("/api/login", {
            "email": f"{'a' * 20000}@example.com", "password": "secret",
        })
        self.assertEqual(response.status_code, 413)
        self.assertIn("authentification", response.get_json()["error"])

    def test_login_uses_fixed_size_keys(self):
        email = f"{'a' * 1000}@example.com"
        response = self.post_json("/api/login", {"email": email, "password": "secret"})
        self.assertEqual(response.status_code, 401)
        with m.FAILS_LOCK:
            keys = list(m.FAILS)
        self.assertEqual(len(keys), 2)
        self.assertTrue(all(len(key) < 80 for key in keys))
        self.assertTrue(all(email not in key for key in keys))

    def test_login_ip_limit(self):
        old = m.MAX_LOGIN_FAILS_PER_IP
        m.MAX_LOGIN_FAILS_PER_IP = 2
        try:
            for i in range(2):
                response = self.post_json("/api/login", {
                    "email": f"user{i}@example.com", "password": "incorrect",
                })
                self.assertEqual(response.status_code, 401)
            response = self.post_json("/api/login", {
                "email": "autre@example.com", "password": "incorrect",
            })
            self.assertEqual(response.status_code, 429)
        finally:
            m.MAX_LOGIN_FAILS_PER_IP = old

    def test_fail_dictionary_is_bounded(self):
        old = m.MAX_FAILS_KEYS
        m.MAX_FAILS_KEYS = 2
        try:
            for i in range(4):
                m.record_fail(m.rate_key("test", i))
            with m.FAILS_LOCK:
                self.assertLessEqual(len(m.FAILS), 2)
            self.assertTrue(m.too_many(m.rate_key("test", "nouvelle-clé")))
        finally:
            m.MAX_FAILS_KEYS = old

    def test_register_rate_limit(self):
        old = m.MAX_REGISTER_PER_WINDOW
        m.MAX_REGISTER_PER_WINDOW = 1
        try:
            first = self.post_json("/api/register", {
                "email": "premier@example.com", "password": PASSWORD, "password_confirm": PASSWORD,
            })
            self.assertEqual(first.status_code, 201)
            second = self.post_json("/api/register", {
                "email": "second@example.com", "password": PASSWORD, "password_confirm": PASSWORD,
            })
            self.assertEqual(second.status_code, 429)
        finally:
            m.MAX_REGISTER_PER_WINDOW = old

    def test_verification_link_uses_fragment(self):
        uid = self.create_user(verified=0)
        self.set_session(uid)
        with mock.patch.object(m, "mail_enabled", return_value=True), \
                mock.patch.object(m, "send_action_mail") as send:
            response = self.post_json("/api/email/send-verification", {})
        self.assertEqual(response.status_code, 200)
        link = send.call_args.kwargs["link"]
        self.assertIn("/verify#token=", link)
        self.assertNotIn("?token=", link)

    def test_reset_link_uses_fragment(self):
        self.create_user(verified=1)
        with mock.patch.object(m, "mail_enabled", return_value=True), \
                mock.patch.object(m, "send_action_mail") as send:
            response = self.post_json("/api/password/forgot", {"email": "user@example.com"})
        self.assertEqual(response.status_code, 200)
        link = send.call_args.kwargs["link"]
        self.assertIn("/reset#token=", link)
        self.assertNotIn("?token=", link)

    def test_consume_token_is_atomic(self):
        uid = self.create_user()

        def consume(raw, barrier):
            with m.app.app_context():
                barrier.wait(timeout=5)
                return m.consume_token(m.get_db(), raw, ("reset",))

        with ThreadPoolExecutor(max_workers=2) as pool:
            for _ in range(8):
                with m.app.app_context():
                    raw = m.make_token(m.get_db(), uid, "reset")
                barrier = threading.Barrier(2)
                futures = [pool.submit(consume, raw, barrier) for _ in range(2)]
                results = [future.result(timeout=10) for future in futures]
                self.assertEqual(sum(row is not None for row in results), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM email_tokens WHERE user_id=?", (uid,)), 0)

    def test_totp_replay_is_atomic(self):
        uid = self.create_user()
        secret = base64.b32encode(b"12345678901234567890").decode()
        with m.app.app_context():
            db = m.get_db()
            db.execute("UPDATE users SET totp_secret=?, totp_enabled=1, totp_last_step=0 WHERE id=?",
                       (m.FERNET.encrypt(secret.encode()).decode(), uid))
            db.commit()
        step = int(time.time() // m.TOTP_STEP)
        code = m.totp_at(secret, step)
        barrier = threading.Barrier(2)

        def verify():
            with m.app.app_context():
                barrier.wait(timeout=5)
                return m.verify_second_factor(m.get_db(), uid, code)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result(timeout=10) for future in [pool.submit(verify) for _ in range(2)]]
        self.assertEqual(sum(result == "totp" for result in results), 1)
        self.assertEqual(sum(result is None for result in results), 1)

    def test_direct_email_change_revokes_verification_and_tokens(self):
        uid = self.create_user(verified=1)
        with m.app.app_context():
            m.make_token(m.get_db(), uid, "reset")
        self.set_session(uid)
        response = self.post_json("/api/account/email", {
            "email": "nouveau@example.com", "password": PASSWORD,
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.scalar("SELECT email_verified FROM users WHERE id=?", (uid,)), 0)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM email_tokens WHERE user_id=?", (uid,)), 0)

    def test_contract_quota(self):
        uid = self.create_user()
        self.insert_contract(uid)
        self.set_session(uid)
        old = m.MAX_CONTRACTS
        m.MAX_CONTRACTS = 1
        try:
            response = self.post_json("/api/contracts", self.contract_data(employer="Autre"))
            self.assertEqual(response.status_code, 400)
        finally:
            m.MAX_CONTRACTS = old
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM contracts WHERE user_id=?", (uid,)), 1)

    def test_import_includes_contracts_in_quota(self):
        uid = self.create_user()
        self.insert_contract(uid)
        self.set_session(uid)
        old = m.MAX_CONTRACTS
        m.MAX_CONTRACTS = 1
        try:
            response = self.post_json("/api/account/import", {
                "contracts": [self.contract_data(employer="Autre")], "droits_are": [],
                "virements": [], "plafonds": [], "formations": [],
            })
            self.assertEqual(response.status_code, 400)
        finally:
            m.MAX_CONTRACTS = old
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM contracts WHERE user_id=?", (uid,)), 1)

    def test_import_caps_every_list(self):
        uid = self.create_user()
        self.set_session(uid)
        old = m.MAX_IMPORT_CONTRACTS
        m.MAX_IMPORT_CONTRACTS = 1
        try:
            response = self.post_json("/api/account/import", {
                "contracts": [], "droits_are": [{}, {}],
                "virements": [], "plafonds": [], "formations": [],
            })
            self.assertEqual(response.status_code, 400)
            self.assertIn("maximum par liste", response.get_json()["error"])
        finally:
            m.MAX_IMPORT_CONTRACTS = old

    def test_upload_storage_quota(self):
        uid = self.create_user()
        cid = self.insert_contract(uid)
        self.set_session(uid)
        old = m.MAX_STORAGE_PER_USER
        m.MAX_STORAGE_PER_USER = 10
        try:
            response = self.client.post(
                f"/api/contracts/{cid}/documents",
                data={"kind": "contrat", "file": (io.BytesIO(b"%PDF-1.4\n1234567890"), "test.pdf")},
                content_type="multipart/form-data", headers=self.headers())
            self.assertEqual(response.status_code, 400)
            self.assertIn("Stockage maximum", response.get_json()["error"])
        finally:
            m.MAX_STORAGE_PER_USER = old
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM documents WHERE user_id=?", (uid,)), 0)

    def test_future_right_does_not_replace_current_right(self):
        uid = self.create_user()
        old_id = self.insert_right(uid)
        future_id = self.insert_right(uid, fct_date="2026-07-01", start_date="2026-07-02",
                                      anniversary_date="2027-07-02")
        with m.app.app_context():
            db = m.get_db()
            current = m.current_right(db, uid, date(2026, 6, 15))
            self.assertEqual(current["id"], old_id)
            history = {r["id"]: r for r in m.rights_history(db, uid, date(2026, 6, 15))}
            self.assertTrue(history[old_id]["is_current"])
            self.assertFalse(history[future_id]["is_current"])
            self.assertFalse(history[old_id]["ended_early"])
            self.assertEqual(history[old_id]["end_date"], "2026-12-31")

            current = m.current_right(db, uid, date(2026, 7, 2))
            self.assertEqual(current["id"], future_id)
            history = {r["id"]: r for r in m.rights_history(db, uid, date(2026, 7, 2))}
            self.assertTrue(history[old_id]["ended_early"])
            self.assertEqual(history[old_id]["end_date"], "2026-07-01")

    def test_projection_contains_target(self):
        uid = self.create_user()
        fct = date.today() - timedelta(days=10)
        self.insert_right(uid, fct_date=fct.isoformat(),
                          start_date=(fct + timedelta(days=1)).isoformat(), anniversary_date=None)
        with m.app.app_context():
            overview = m.build_overview(m.get_db(), uid)
        self.assertEqual(overview["projection"]["target"], m.HOURS_TARGET)

    def test_default_anniversary_must_follow_start(self):
        with self.assertRaises(ValueError):
            m.parse_rights({
                "annexe": 8, "fct_date": "2024-01-01", "start_date": "2025-01-01",
                "anniversary_date": None,
            })

    def test_net_above_gross_is_accepted_for_pay_catch_up(self):
        uid = self.create_user()
        self.set_session(uid)
        response = self.post_json("/api/contracts", self.contract_data(gross="1000", net="1200"))
        self.assertEqual(response.status_code, 201)
        cid = response.get_json()["id"]
        self.assertEqual(
            self.scalar("SELECT gross_cents FROM contracts WHERE id=?", (cid,)), 100000)
        self.assertEqual(
            self.scalar("SELECT net_cents FROM contracts WHERE id=?", (cid,)), 120000)

        response = self.client.put(
            f"/api/contracts/{cid}", json=self.contract_data(gross="1100", net="1300"),
            headers=self.headers())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.scalar("SELECT net_cents FROM contracts WHERE id=?", (cid,)), 130000)

    def test_non_finite_numbers_are_rejected(self):
        for value in ("NaN", "Infinity", "-Infinity", float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                m.to_cents(value)
        for value in ("NaN", "Infinity", "1e308"):
            with self.subTest(cachets=value), self.assertRaises(ValueError):
                m.parse_contract(self.contract_data(annexe=10, cachets=value, hours=""))

        uid = self.create_user()
        self.set_session(uid)
        response = self.post_json("/api/contracts", self.contract_data(gross="NaN"))
        self.assertEqual(response.status_code, 400)
        response = self.post_json("/api/contracts", self.contract_data(annexe=10, cachets="Infinity", hours=""))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM contracts WHERE user_id=?", (uid,)), 0)


if __name__ == "__main__":
    unittest.main()
