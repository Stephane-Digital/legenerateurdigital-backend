import unittest
from unittest.mock import MagicMock, patch

from services import trial_shield_service as shield

SECRET = b"x" * 32


class TrialShieldTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()

    def test_default_off(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(shield.observe_trial_activation(self.db, email="a@example.invalid", activation_id=1))
        self.db.begin_nested.assert_not_called()
        self.db.execute.assert_not_called()

    def test_enforce_not_enabled_in_a3(self):
        with patch.dict("os.environ", {"LGD_TRIAL_SHIELD_MODE": "enforce",
                                      "LGD_TRIAL_SHIELD_HMAC_SECRET": "x" * 32}, clear=True):
            self.assertIsNone(shield.observation_secret())

    def test_missing_secret(self):
        with patch.dict("os.environ", {"LGD_TRIAL_SHIELD_MODE": "observe"}, clear=True):
            self.assertIsNone(shield.observation_secret())

    def test_pseudonym_stable_and_separated(self):
        email = shield.pseudonym(SECRET, "email", "a@example.invalid")
        self.assertEqual(len(email), 64)
        self.assertEqual(email, shield.pseudonym(SECRET, "email", "a@example.invalid"))
        self.assertNotEqual(email, shield.pseudonym(SECRET, "activation", "a@example.invalid"))
        self.assertNotEqual(email, shield.pseudonym(b"y" * 32, "email", "a@example.invalid"))

    def test_invalid_signal(self):
        with self.assertRaises(ValueError):
            shield.pseudonym(SECRET, "untrusted", "abc")

    @patch.object(shield, "observation_secret", return_value=SECRET)
    def test_observation_uses_savepoint_and_no_raw_email(self, _secret):
        result = self.db.execute.return_value
        result.scalar_one.return_value = 2
        result.scalar_one_or_none.return_value = 41
        self.assertTrue(shield.observe_trial_activation(self.db, email=" A@EXAMPLE.INVALID ", activation_id=7))
        self.db.begin_nested.assert_called_once()
        calls = self.db.execute.call_args_list
        self.assertEqual(len(calls), 4)
        self.assertIn("pg_advisory_xact_lock", str(calls[0].args[0]))
        self.assertEqual(calls[1].args[1]["email_key"], shield.pseudonym(SECRET, "email", "a@example.invalid"))
        self.assertEqual(calls[3].args[1], {"attempt_id": 41, "prior": 2, "ip_24h": None, "ip_7d": None,
                                             "reasons": '["email_domain_not_listed"]'})
        self.assertNotIn("a@example.invalid", str(calls).lower())
        self.db.commit.assert_not_called()
        self.db.rollback.assert_not_called()

    @patch.object(shield, "observation_secret", return_value=SECRET)
    def test_duplicate_observation_no_second_decision(self, _secret):
        self.db.execute.return_value.scalar_one.return_value = 1
        self.db.execute.return_value.scalar_one_or_none.return_value = None
        self.assertFalse(shield.observe_trial_activation(self.db, email="a@example.invalid", activation_id=7))
        self.assertEqual(self.db.execute.call_count, 3)

    @patch.object(shield, "observation_secret", return_value=SECRET)
    def test_observation_failure_is_non_blocking(self, _secret):
        self.db.execute.side_effect = RuntimeError("sensitive mock detail")
        with self.assertLogs(shield.log, level="WARNING") as logs:
            self.assertFalse(shield.observe_trial_activation(self.db, email="a@example.invalid", activation_id=7))
        self.assertNotIn("sensitive mock detail", str(logs.output))
        self.db.commit.assert_not_called()
        self.db.rollback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
