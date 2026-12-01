"""Tamper-evident change log (issue #26): every way of tampering must be detected.

Run:  python -m unittest tests.test_audit_chain -v
"""
import io
import os
import re
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout

from badeel import create_app, db, security
from badeel.services import auditchain

PASSWORD = "Test-pass-1234-long"


class AuditChainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.app = create_app({"TESTING": True, "INSTANCE": self.tmp,
                               "DATABASE": os.path.join(self.tmp, "test.db")})
        self.ctx = self.app.app_context()
        self.ctx.push()
        for i in range(1, 7):                       # six rows: ids 1..6
            security.audit("drug_price", f"drug {i}: price changed")
        db.commit()

    def tearDown(self):
        self.ctx.pop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def check(self):
        return auditchain.verify()

    # ------------------------------------------------------------ intact
    def test_intact_log_passes(self):
        result = self.check()
        self.assertTrue(result["ok"])
        self.assertEqual(result["checked"], 6)

    def test_every_row_is_linked_to_the_one_before(self):
        rows = db.query("SELECT * FROM audit_log ORDER BY id")
        prev = auditchain.GENESIS
        for r in rows:
            self.assertEqual(r["row_hash"], auditchain.row_hash(prev, r))
            prev = r["row_hash"]

    def test_new_rows_keep_the_chain_valid(self):
        security.audit("user_status", "user 9 -> disabled")
        db.commit()
        self.assertTrue(self.check()["ok"])

    # ------------------------------------------------------------ tampering
    def test_editing_a_row_is_detected(self):
        db.execute("UPDATE audit_log SET detail = 'nothing happened' WHERE id = 3")
        db.commit()
        result = self.check()
        self.assertFalse(result["ok"])
        self.assertEqual((result["bad_id"], result["reason"]), (3, "changed"))

    def test_changing_who_did_it_is_detected(self):
        uid = db.execute("INSERT INTO users (name, email, password_hash, role, status, created_at) "
                         "VALUES ('Someone', 'someone@test.local', 'x', 'pharmacist', 'active', ?)",
                         (db.now(),)).lastrowid
        db.execute("UPDATE audit_log SET user_id = ? WHERE id = 2", (uid,))
        db.commit()
        self.assertEqual(self.check()["bad_id"], 2)

    def test_deleting_a_row_is_detected(self):
        db.execute("DELETE FROM audit_log WHERE id = 4")
        db.commit()
        result = self.check()
        self.assertFalse(result["ok"])
        self.assertEqual((result["bad_id"], result["reason"]), (5, "missing_before"))

    def test_swapping_two_rows_is_detected(self):
        a = db.one("SELECT * FROM audit_log WHERE id = 2")
        b = db.one("SELECT * FROM audit_log WHERE id = 3")
        for target, src in ((2, b), (3, a)):       # swap everything, hashes included
            db.execute("UPDATE audit_log SET user_id = ?, action = ?, detail = ?, created_at = ?, "
                       "row_hash = ? WHERE id = ?",
                       (src["user_id"], src["action"], src["detail"], src["created_at"],
                        src["row_hash"], target))
        db.commit()
        result = self.check()
        self.assertFalse(result["ok"])
        self.assertEqual(result["bad_id"], 2)

    def test_a_row_added_by_hand_is_detected(self):
        db.execute("INSERT INTO audit_log (user_id, action, detail, created_at) "
                   "VALUES (NULL, 'fake', 'added with SQL', '2026-01-01 00:00:00')")
        db.commit()
        result = self.check()
        self.assertEqual((result["ok"], result["reason"]), (False, "no_hash"))

    def test_a_row_added_by_hand_with_a_correct_looking_hash_is_detected(self):
        # The attacker computes the hash too, but inserts the row in the middle by
        # reusing a deleted id: the row after it no longer links.
        db.execute("DELETE FROM audit_log WHERE id = 3")
        fake = {"id": 3, "user_id": None, "action": "fake", "detail": "x",
                "created_at": "2026-01-01 00:00:00"}
        prev = db.one("SELECT row_hash FROM audit_log WHERE id = 2")["row_hash"]
        db.execute("INSERT INTO audit_log (id, user_id, action, detail, created_at, row_hash) "
                   "VALUES (3, NULL, 'fake', 'x', '2026-01-01 00:00:00', ?)",
                   (auditchain.row_hash(prev, fake),))
        db.commit()
        result = self.check()
        self.assertEqual((result["ok"], result["bad_id"]), (False, 4))

    # ------------------------------------------------------------ anchors
    def test_deleting_the_newest_rows_is_detected_by_the_anchor(self):
        auditchain.write_anchor(force=True)               # anchors row 6
        db.execute("DELETE FROM audit_log WHERE id >= 5")
        db.commit()
        result = self.check()
        self.assertEqual((result["ok"], result["bad_id"], result["reason"]),
                         (False, 6, "anchor_missing"))

    def test_rewriting_the_whole_chain_is_detected_by_the_anchor(self):
        auditchain.write_anchor(force=True)
        db.execute("UPDATE audit_log SET detail = 'rewritten' WHERE id = 2")
        prev = auditchain.GENESIS                       # recompute every hash, like a careful attacker
        for r in db.query("SELECT * FROM audit_log ORDER BY id"):
            prev = auditchain.row_hash(prev, r)
            db.execute("UPDATE audit_log SET row_hash = ? WHERE id = ?", (prev, r["id"]))
        db.commit()
        result = self.check()
        self.assertEqual((result["ok"], result["reason"]), (False, "anchor_changed"))

    def test_anchor_is_written_once_a_day(self):
        self.assertIsNotNone(auditchain.write_anchor())
        security.audit("drug_price", "later the same day")
        db.commit()
        self.assertIsNone(auditchain.write_anchor())      # already anchored today
        self.assertEqual(len(auditchain.read_anchors()), 1)

    def test_anchor_lives_outside_the_database(self):
        auditchain.write_anchor(force=True)
        path = auditchain.anchor_file()
        self.assertTrue(os.path.exists(path))
        self.assertNotEqual(os.path.abspath(path), os.path.abspath(self.app.config["DATABASE"]))

    # ------------------------------------------------------------ older databases
    def test_an_older_log_gets_its_chain_once(self):
        db.execute("UPDATE audit_log SET row_hash = NULL")    # as written before this feature
        db.commit()
        self.assertEqual(auditchain.backfill(), 6)
        db.commit()
        self.assertTrue(self.check()["ok"])
        self.assertEqual(auditchain.backfill(), 0)            # never twice

    # ------------------------------------------------------------ command and admin page
    def test_command_exit_code(self):
        import manage
        out = io.StringIO()
        with redirect_stdout(out):
            manage.cmd_verify_audit_log(None)                 # intact: no exit
        self.assertIn("intact", out.getvalue())
        db.execute("UPDATE audit_log SET action = 'x' WHERE id = 1")
        db.commit()
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stop:
            manage.cmd_verify_audit_log(None)
        self.assertEqual(stop.exception.code, 1)

    def test_admin_dashboard_shows_the_result(self):
        db.execute("INSERT INTO users (name, email, password_hash, role, status, created_at) "
                   "VALUES ('Admin', 'admin@test.local', ?, 'admin', 'active', ?)",
                   (security.hash_password(PASSWORD), db.now()))
        db.commit()
        client = self.app.test_client()
        client.get("/lang/en")
        html = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
        client.post("/login", data={"email": "admin@test.local", "password": PASSWORD,
                                    "csrf_token": token})
        self.assertIn("The change log is intact", client.get("/admin/").get_data(as_text=True))

        db.execute("UPDATE audit_log SET detail = 'edited' WHERE id = 3")
        db.commit()
        page = client.get("/admin/audit").get_data(as_text=True)
        self.assertIn("Tampering detected: row 3 was changed", page)
        self.assertIn('class="tampered"', page)


if __name__ == "__main__":
    unittest.main()
