import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from services import trial_decision_service as service

SECRET = b"x" * 32


class DecisionServiceTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.result = self.db.execute.return_value
        self.result.scalar_one_or_none.return_value = None
        self.result.scalar_one.return_value = 41
        self.result.mappings.return_value.one_or_none.return_value = None
        self.result.mappings.return_value.one.return_value = {"grants": 0, "recent": 0}
        self.signal = patch.object(service, "classify_email_domain", return_value="email_domain_not_listed")
        self.classify = self.signal.start()
        self.addCleanup(self.signal.stop)

    def evaluate(self, mode="enforce"):
        with patch.object(service, "_config", return_value=(mode, SECRET)):
            return service.evaluate_trial_activation(self.db, email="a.b+tag@gmail.com", activation_id=1)

    def test_off_no_db(self):
        with patch.dict("os.environ", {}, clear=True):
            result = service.evaluate_trial_activation(self.db, email="x@example.invalid", activation_id=1)
        self.assertEqual(result.applied, "allow")
        self.db.execute.assert_not_called()

    def test_enforce_requires_turnstile(self):
        with patch.dict("os.environ", {"LGD_TRIAL_SHIELD_MODE": "enforce",
                                      "LGD_TRIAL_SHIELD_HMAC_SECRET": "x" * 32,
                                      "LGD_TRIAL_TURNSTILE_MODE": "off"}, clear=True):
            with self.assertRaises(HTTPException) as ctx:
                service.evaluate_trial_activation(self.db, email="a@example.invalid", activation_id=1)
        self.assertEqual(ctx.exception.status_code, 503)
        self.db.execute.assert_not_called()

    def test_observe_review_is_allow(self):
        self.classify.return_value = "disposable_email_domain"
        self.assertEqual(self.evaluate("observe").applied, "allow")
        params = self.db.execute.call_args.args[1]
        self.assertEqual((params["recommended"], params["applied"]), ("review", "allow"))

    def test_enforce_review(self):
        self.classify.return_value = "disposable_email_domain"
        self.assertEqual(self.evaluate().applied, "review")
        params = self.db.execute.call_args.args[1]
        self.assertEqual((params["recommended"], params["applied"]), ("review", "review"))
        self.assertNotIn("gmail.com", str(self.db.execute.call_args_list))
        self.db.commit.assert_not_called()

    def test_prior_grant_denies(self):
        self.result.mappings.return_value.one.return_value = {"grants": 1, "recent": 1}
        self.assertEqual(self.evaluate().applied, "deny")

    def test_sticky_review(self):
        self.result.mappings.return_value.one_or_none.side_effect = [
            {"id": 8, "applied_decision": "review"}, None]
        verdict = self.evaluate()
        self.assertEqual((verdict.applied, verdict.check_id), ("review", 8))
        self.assertEqual(self.db.execute.call_count, 4)

    def test_active_override_allows_review(self):
        self.classify.return_value = "disposable_email_domain"
        self.result.mappings.return_value.one_or_none.side_effect = [
            {"id": 8, "applied_decision": "review"}, {"id": 9, "action": "allow", "active": True}]
        self.assertEqual(self.evaluate().applied, "allow")
        self.assertEqual(self.db.execute.call_args.args[1]["event_id"], 9)

    def test_override_cannot_bypass_duplicate(self):
        self.result.mappings.return_value.one_or_none.side_effect = [
            {"id": 8, "applied_decision": "review"}, {"id": 9, "action": "allow", "active": True}]
        self.result.mappings.return_value.one.return_value = {"grants": 1, "recent": 1}
        self.assertEqual(self.evaluate().applied, "deny")

    def test_expired_override_returns_review(self):
        self.result.mappings.return_value.one_or_none.side_effect = [
            {"id": 8, "applied_decision": "review"}, {"id": 9, "action": "allow", "active": False}]
        self.assertEqual(self.evaluate().applied, "review")

    def test_revoked_override_returns_review(self):
        self.result.mappings.return_value.one_or_none.side_effect = [
            {"id": 8, "applied_decision": "review"}, {"id": 9, "action": "revoke", "active": False}]
        self.assertEqual(self.evaluate().applied, "review")

    def test_limited_does_not_append(self):
        self.result.mappings.return_value.one.return_value = {"grants": 1, "recent": 3}
        verdict = self.evaluate()
        self.assertEqual((verdict.applied, verdict.retry_after), ("rate_limited", 600))
        self.assertEqual(self.db.execute.call_count, 4)

    def test_missing_dataset_fails_closed(self):
        self.classify.return_value = service.UNAVAILABLE
        with self.assertRaises(HTTPException) as ctx:
            self.evaluate()
        self.assertEqual(ctx.exception.status_code, 503)
        self.db.execute.assert_not_called()

    def test_database_error_mode_difference(self):
        self.db.execute.side_effect = RuntimeError("private detail")
        with self.assertLogs(service.log, level="WARNING") as logs:
            self.assertEqual(self.evaluate("observe").applied, "allow")
            with self.assertRaises(HTTPException) as ctx:
                self.evaluate()
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("private detail", str(logs.output))


if __name__ == "__main__":
    unittest.main()
