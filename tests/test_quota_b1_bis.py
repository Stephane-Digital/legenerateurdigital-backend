"""Read-only fixtures for TER.4.2 A.9.4.5 B.1 BIS."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

from fastapi import HTTPException, Response

from routes import ai_quota as api
from services.ai_generation_access import classify_generation_access


class QuotaDisplayTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.user = {"id": 11}
        self.row = SimpleNamespace(credits=150000, tokens_used=3000, reset_at=None, plan="azur")
        self.daily = SimpleNamespace(tokens_used=1000)
        self.state = dict(base_plan="azur", effective_plan="azur",
                          temporary_active=False, temporary_until=None)
        self.now = datetime.now(timezone.utc)
        self.trial = dict(access_type="trial", status="trial_active",
                          starts_at=self.now - timedelta(days=1),
                          ends_at=self.now + timedelta(days=6))
        self.query = self.enterContext(patch.object(api, "_query_quota",
            side_effect=lambda db, uid, key: self.row if key == "global" else self.daily))
        self.enterContext(patch.object(api, "get_plan_state", return_value=self.state))
        self.enterContext(patch.object(api, "generation_access",
            side_effect=lambda db, uid, state: classify_generation_access(
                state, self.trial, now=self.now)))

    def check_inactive(self, reason):
        status = api.get_quota_status(Response(), self.db, self.user)
        self.assertEqual(status["access_reason"], reason)
        for result in (status, api.get_quota(self.db, self.user),
                       api.get_quota_global(self.db, self.user)):
            for key in ("available", "monthly_limit", "daily_limit",
                        "daily_remaining", "monthly_remaining"):
                self.assertEqual(result[key], 0)
            self.assertFalse(result["generation_available"])
            self.assertEqual(result["monthly_used"], 3000)
            self.assertEqual(result["daily_used"], 1000)
            self.assertEqual(result["level"], "standby")
            if "remaining" in result:
                self.assertEqual((result["remaining"], result["tokens_limit"]), (0, 0))
                self.assertEqual(result["plan"], self.state["effective_plan"])
        self.assertFalse(self.db.mock_calls)

    def test_canceled_stale_balance_and_zero(self):
        self.state.update(base_plan="canceled", effective_plan="canceled")
        for credits in (0, 2000000):
            self.row.credits = credits
            self.check_inactive("subscription_inactive")

    def test_trial_exact_expiry(self):
        self.trial["ends_at"] = self.now
        self.check_inactive("trial_expired")

    def test_missing_trial_proof(self):
        self.trial = None
        self.check_inactive("trial_unverified")

    def test_inactive_paid_period(self):
        self.state.update(base_plan="pro", effective_plan="pro")
        with patch.object(api, "generation_access", return_value={
                "allowed": False, "reason": "subscription_inactive", "trial_ends_at": None}):
            self.check_inactive("subscription_inactive")

    def test_grid_a(self):
        for plan, total, cap in (("azur", 150000, 20000), ("essentiel", 2000000, 80000),
                                 ("pro", 6000000, 250000), ("ultime", 15000000, 500000)):
            self.state.update(base_plan=plan, effective_plan=plan)
            self.row.credits = total
            result = api.get_quota_global(self.db, self.user)
            self.assertEqual((result["tokens_limit"], result["daily_limit"]), (total, cap))
            self.assertEqual(result["remaining"], total - 3000)
            self.assertEqual(result["available"], cap - 1000)
            self.assertEqual(result["plan_key"], "trial" if plan == "azur" else plan)

    def test_no_inflation(self):
        self.row.credits = 3100
        self.assertEqual(api.get_quota(self.db, self.user)["available"], 100)
        self.row.credits = 0
        self.assertEqual(api.get_quota(self.db, self.user)["remaining"], 0)

    def test_missing_row(self):
        self.row = None
        with self.assertRaises(HTTPException) as ctx:
            api.get_quota_global(self.db, self.user)
        self.assertEqual(ctx.exception.status_code, 503)
        self.db.add.assert_not_called()

    def test_success_only_after_commit(self):
        with patch.object(api, "update_quota", return_value=self.row) as update:
            self.daily.tokens_used = 20000
            data = api.consume_quota(30, self.db, self.user)
            update.assert_called_once_with(self.db, 11, 30, feature="global", commit=False)
            self.db.commit.assert_called_once()
            self.assertEqual(data["available"], 0)
            self.assertEqual(data["message"], "Quota mis à jour")

    def test_refused_or_failed(self):
        for outcome, code in ((None, 400), (HTTPException(402, detail="expired"), 402),
                              (RuntimeError("private"), 503)):
            self.db.reset_mock()
            with patch.object(api, "update_quota", side_effect=[outcome]):
                with self.assertRaises(HTTPException) as ctx:
                    api.consume_quota(30, self.db, self.user)
                self.assertEqual(ctx.exception.status_code, code)
                self.db.rollback.assert_called_once()
                self.db.commit.assert_not_called()

    def test_commit_failure(self):
        self.db.commit.side_effect = RuntimeError("private")
        with patch.object(api, "update_quota", return_value=self.row):
            with self.assertRaises(HTTPException) as ctx:
                api.consume_quota(30, self.db, self.user)
            self.assertEqual(ctx.exception.status_code, 503)
            self.assertNotIn("private", str(ctx.exception.detail))
            self.db.rollback.assert_called_once()

    def test_bad_amount(self):
        with patch.object(api, "update_quota") as update:
            for amount in (0, -1):
                with self.assertRaises(HTTPException) as ctx:
                    api.consume_quota(amount, self.db, self.user)
                self.assertEqual(ctx.exception.status_code, 422)
            update.assert_not_called()

    def test_snapshot_failure_cancels_pending_debit(self):
        self.query.side_effect = RuntimeError("private")
        with patch.object(api, "update_quota", return_value=self.row):
            with self.assertRaises(HTTPException) as ctx:
                api.consume_quota(30, self.db, self.user)
            self.assertEqual(ctx.exception.status_code, 503)
            self.db.rollback.assert_called_once()
            self.db.commit.assert_not_called()
