from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from services.ai_generation_access import classify_generation_access, generation_access, require_generation_access

NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)


def state(base="azur", effective=None, temporary=False):
    return {"base_plan": base, "effective_plan": effective or base, "temporary_active": temporary}


def trial(end=NOW + timedelta(days=1), **extra):
    return {"access_type": "trial", "status": "trial_active",
            "starts_at": end - timedelta(days=7), "ends_at": end, **extra}


class TrialPolicyTests(unittest.TestCase):
    def check(self, s, t, allowed, reason):
        result = classify_generation_access(s, t, now=NOW)
        self.assertEqual((result["allowed"], result["reason"]), (allowed, reason))

    def test_active(self):
        self.check(state(), trial(), True, "active")

    def test_exact_expiration(self):
        self.check(state(), trial(NOW), False, "trial_expired")

    def test_expired_despite_stored_active(self):
        self.check(state(), trial(NOW - timedelta(days=1)), False, "trial_expired")

    def test_naive_utc(self):
        self.check(state(), trial(NOW.replace(tzinfo=None)), False, "trial_expired")

    def test_missing_trial(self):
        self.check(state(), None, False, "trial_unverified")

    def test_missing_date(self):
        t = trial()
        t["ends_at"] = None
        self.check(state(), t, False, "trial_unverified")

    def test_not_activated(self):
        self.check(state(), {**trial(), "status": "trial_pending"}, False, "trial_unverified")

    def test_future_start(self):
        self.check(state(), trial(NOW + timedelta(days=8)), False, "trial_unverified")

    def test_paid_plans_unaffected_by_old_trial(self):
        for plan in ("essentiel", "pro", "ultime"):
            self.check(state(plan), trial(NOW), True, "active")

    def test_active_paid_override(self):
        self.check(state("azur", "ultime", True), trial(NOW), True, "active")

    def test_expired_override_returns_to_trial(self):
        self.check(state(), trial(NOW), False, "trial_expired")

    def test_canceled_cannot_use_override(self):
        self.check(state("canceled", "ultime", True), trial(), False, "subscription_inactive")

    def test_stale_effective_paid_without_override(self):
        self.check(state("azur", "ultime", False), trial(), False, "subscription_inactive")

    def test_guard_does_not_mutate_business_or_quota(self):
        db = Mock()
        db.execute.return_value.mappings.return_value.all.return_value = [trial(NOW - timedelta(days=1))]
        with patch("services.ai_generation_access.classify_generation_access",
                   wraps=lambda s, t: classify_generation_access(s, t, now=NOW)):
            with self.assertRaises(HTTPException) as ctx:
                require_generation_access(db, 123, state=state())
        self.assertEqual(ctx.exception.status_code, 402)
        self.assertEqual(ctx.exception.detail["code"], "TRIAL_EXPIRED")
        db.commit.assert_not_called()
        db.add.assert_not_called()
        db.delete.assert_not_called()
        db.flush.assert_not_called()

    def test_paid_does_not_query_trial(self):
        db = Mock()
        self.assertTrue(generation_access(db, 123, state=state("pro"))["allowed"])
        db.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
