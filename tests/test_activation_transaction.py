"""Route-level transaction orchestration tests with mocked persistence and JWT."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException, Response
from routes import auth_activation as route
from services.trial_decision_service import Verdict


class ActivationTransactionTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        now = datetime.now(timezone.utc)
        self.record = {
            "id": 1, "email": "new@example.invalid", "access_type": "trial",
            "plan": "trial", "used": False, "expires_at": now + timedelta(hours=1),
        }
        self.pending = {
            "id": 2, "email": self.record["email"], "access_type": "trial",
            "plan": "trial", "status": "trial_pending", "full_name": "Test",
            "starts_at": now - timedelta(days=1), "ends_at": now + timedelta(days=6),
        }
        self.user = {"id": 123, "email": self.record["email"], "plan": "azur"}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {"LGD_TRIAL_SHIELD_MODE": "off", "LGD_TRIAL_TURNSTILE_MODE": "off"}))
        for name, value in {
            "_lock_token_for_consumption": self.record,
            "_get_token_metadata": self.record,
            "_pending_for_activation": self.pending,
            "_find_existing_user_id": None,
            "_activate_new_user": self.user,
            "_mark_token_used": None,
            "create_access_token": "mock-jwt",
        }.items():
            setattr(self, name, self.stack.enter_context(patch.object(route, name, return_value=value)))

    def payload(self, **kw):
        return route.ConsumeTokenPayload(**{
            "token": "mock-link", "password": "test-password", "email": self.record["email"], **kw,
        })

    def deny(self, code, **kw):
        with self.assertRaises(HTTPException) as ctx:
            route.consume_token(self.payload(**kw), db=self.db)
        self.assertEqual(ctx.exception.status_code, code)
        self.db.commit.assert_not_called()
        self.db.rollback.assert_called_once()

    def test_preview_does_not_consume_or_commit(self):
        response = Response()
        result = route.activate_token(route.ActivationTokenPayload(token="mock-link"), response, db=self.db)
        self.assertTrue(result["valid"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self._mark_token_used.assert_not_called()
        self._activate_new_user.assert_not_called()
        self.db.commit.assert_not_called()

    def test_success_commits_once_after_activation_and_consumption(self):
        order = []
        self._activate_new_user.side_effect = lambda **kw: (order.append("activate"), self.user)[1]
        self._mark_token_used.side_effect = lambda *a: order.append("consume")
        self.db.commit.side_effect = lambda: order.append("commit")
        result = route.consume_token(self.payload(), db=self.db)
        self.assertEqual(order, ["activate", "consume", "commit"])
        self.assertTrue(json.loads(result.body)["auto_login"])
        self._pending_for_activation.assert_called_once_with(self.db, self.record["email"], lock=True)
        self.db.rollback.assert_not_called()

    def test_review_persists_without_creating_account_or_consuming_link(self):
        with patch.object(route, "evaluate_trial_activation", return_value=Verdict("review")):
            result = route.consume_token(self.payload(), db=self.db)
        self.assertEqual(result.status_code, 403)
        self.db.commit.assert_called_once()
        self._activate_new_user.assert_not_called()
        self._mark_token_used.assert_not_called()

    def test_throttle_no_account(self):
        with patch.object(route, "evaluate_trial_activation", return_value=Verdict("rate_limited", 600)):
            result = route.consume_token(self.payload(), db=self.db)
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.headers["Retry-After"], "600")
        self._activate_new_user.assert_not_called()
        self._mark_token_used.assert_not_called()

    def test_paid_bypasses_trial_decision(self):
        self.record.update(access_type="paid", plan="pro")
        self.pending.update(access_type="paid", plan="pro", status="paid_pending")
        with patch.object(route, "evaluate_trial_activation") as evaluate:
            result = route.consume_token(self.payload(), db=self.db)
        self.assertEqual(result.status_code, 200)
        evaluate.assert_not_called()

    def test_invalid_token(self):
        self._lock_token_for_consumption.return_value = None
        self.deny(400)
        self._activate_new_user.assert_not_called()

    def test_password_required(self):
        self.deny(400, password="")
        self._activate_new_user.assert_not_called()
        self._mark_token_used.assert_not_called()

    def test_wrong_email(self):
        self.deny(403, email="other@example.invalid")
        self._activate_new_user.assert_not_called()

    def test_existing_account(self):
        self._find_existing_user_id.return_value = 123
        self.deny(409)
        self._activate_new_user.assert_not_called()
        self._mark_token_used.assert_not_called()

    def test_activation_failure_rolls_back_without_consuming_link(self):
        self._activate_new_user.side_effect = RuntimeError("mock database failure")
        self.deny(500)
        self._mark_token_used.assert_not_called()

    def test_token_update_failure_rolls_back_account_creation(self):
        self._mark_token_used.side_effect = HTTPException(409, detail="Lien déjà utilisé.")
        self.deny(409)
        self._activate_new_user.assert_called_once()


if __name__ == "__main__":
    unittest.main()
