"""Unit tests for admin authorization and transactional review orchestration."""
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException, Response
from routes import admin_trial_shield as admin


class TrialAdminTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.result = self.db.execute.return_value
        self.result.mappings.return_value.one_or_none.side_effect = [
            {"activation_key": "a" * 64},
            {"id": 10, "applied_decision": "review"},
            None,
        ]
        self.result.scalar_one.return_value = False
        self.result.mappings.return_value.one.return_value = {"id": 20, "expires_at": None}

    def test_require_active_admin(self):
        for user in ({"id": 1, "is_admin": False, "is_active": True},
                     {"id": 1, "is_admin": True, "is_active": False},
                     {"id": 0, "is_admin": True, "is_active": True}):
            with self.assertRaises(HTTPException) as ctx:
                admin.require_trial_admin(user, None)
            self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(admin.require_trial_admin({"id": 1, "is_admin": True, "is_active": True}, None), 1)

    def test_allow_persists_actor(self):
        with patch.object(admin, "_lock_signals") as lock:
            result = admin.review(10, admin.ReviewAction(action="allow", reason="legitimate_user"),
                                  Response(), admin_id=7, db=self.db)
        self.assertEqual(result["id"], 20)
        lock.assert_called_once_with(self.db, "a" * 64)
        self.assertEqual(self.db.execute.call_args.args[1], {"id": 10, "admin": 7, "action": "allow", "reason": "legitimate_user"})
        self.db.commit.assert_called_once()

    def test_reason_mismatch(self):
        with self.assertRaises(HTTPException) as ctx:
            admin.review(10, admin.ReviewAction(action="allow", reason="confirmed_abuse"),
                         Response(), admin_id=7, db=self.db)
        self.assertEqual(ctx.exception.status_code, 400)
        self.db.execute.assert_not_called()

    def test_already_granted(self):
        self.result.scalar_one.return_value = True
        with self.assertRaises(HTTPException) as ctx:
            admin.review(10, admin.ReviewAction(action="deny", reason="confirmed_abuse"),
                         Response(), admin_id=7, db=self.db)
        self.assertEqual(ctx.exception.status_code, 409)
        self.db.commit.assert_not_called()
        self.db.rollback.assert_called_once()

    def test_non_review_target(self):
        self.result.mappings.return_value.one_or_none.side_effect = [None]
        with self.assertRaises(HTTPException) as ctx:
            admin.review(10, admin.ReviewAction(action="allow", reason="legitimate_user"),
                         Response(), admin_id=7, db=self.db)
        self.assertEqual(ctx.exception.status_code, 404)
        self.db.commit.assert_not_called()

    def test_revoke_missing_event(self):
        with self.assertRaises(HTTPException) as ctx:
            admin.review(10, admin.ReviewAction(action="revoke", reason="administrative_correction"),
                         Response(), admin_id=7, db=self.db)
        self.assertEqual(ctx.exception.status_code, 409)
        self.db.commit.assert_not_called()

    def test_database_failure(self):
        self.db.execute.side_effect = RuntimeError("private mock detail")
        with self.assertRaises(HTTPException) as ctx:
            admin.review(10, admin.ReviewAction(action="allow", reason="legitimate_user"),
                         Response(), admin_id=7, db=self.db)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("private mock detail", str(ctx.exception.detail))
        self.db.rollback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
