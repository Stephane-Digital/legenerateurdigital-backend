import unittest
from unittest.mock import MagicMock, patch

from services import trial_email_service as email, trial_shield_service as shield


class TrialEmailTests(unittest.TestCase):
    def test_dataset(self):
        allow, disposable = email._load_lists()
        self.assertGreaterEqual(len(disposable), 10000)
        self.assertIn("gmail.com", allow)

    def test_known_disposable(self):
        for domain in ("yopmail.com", "mailinator.com", "guerrillamail.com"):
            self.assertEqual(email.classify_email_domain("test@" + domain), email.DISPOSABLE)

    def test_case_and_trailing_dot(self):
        self.assertEqual(email.classify_email_domain(" Test@YOPMAIL.COM. "), email.DISPOSABLE)

    def test_legitimate_providers(self):
        for domain in ("gmail.com", "outlook.fr", "hotmail.com", "yahoo.fr", "orange.fr", "free.fr", "proton.me"):
            self.assertEqual(email.classify_email_domain("name+lgd@" + domain), email.ALLOWLISTED)

    def test_privacy_aliases_not_disposable(self):
        for domain in ("privaterelay.appleid.com", "mozmail.com", "simplelogin.com", "duck.com", "addy.io"):
            self.assertEqual(email.classify_email_domain("test@" + domain), email.ALLOWLISTED)

    def test_unknown_not_fraud(self):
        self.assertEqual(email.classify_email_domain("test@business.example.invalid"), email.NOT_LISTED)

    def test_no_substring_or_implicit_parent_rule(self):
        with patch.object(email, "_load_lists", return_value=(frozenset(), frozenset({"yopmail.com"}))):
            for domain in ("notyopmail.com", "yopmail.com.example.invalid", "sub.yopmail.com"):
                self.assertEqual(email.classify_email_domain("test@" + domain), email.NOT_LISTED)

    def test_allowlist_priority(self):
        with patch.object(email, "_load_lists", return_value=(frozenset({"gmail.com"}), frozenset({"gmail.com"}))):
            self.assertEqual(email.classify_email_domain("name@gmail.com"), email.ALLOWLISTED)

    def test_idna(self):
        self.assertEqual(email.email_domain("test@café.example"), "xn--caf-dma.example")

    def test_malformed(self):
        for address in ("", "no-at", "@yopmail.com", "x@@yopmail.com", "x@a..com", "x@-a.com", "x@a.com/path", "x@a.123", "x@a com"):
            self.assertEqual(email.classify_email_domain(address), email.INVALID)

    def test_missing_dataset_is_not_disposable(self):
        with patch.object(email, "_load_lists", side_effect=OSError("private detail")):
            with self.assertLogs(email.log, level="WARNING") as logs:
                self.assertEqual(email.classify_email_domain("test@yopmail.com"), email.UNAVAILABLE)
            self.assertNotIn("private detail", str(logs.output))

    @patch.object(shield, "observation_secret", return_value=b"x" * 32)
    def test_disposable_signal_observed_not_denied(self, _secret):
        db = MagicMock()
        db.execute.return_value.scalar_one.return_value = 0
        db.execute.return_value.scalar_one_or_none.return_value = 7
        self.assertTrue(shield.observe_trial_activation(db, email="test@yopmail.com", activation_id=9))
        last = db.execute.call_args_list[-1]
        self.assertIn("'observe', 'observed'", str(last.args[0]))
        self.assertEqual(last.args[1]["reasons"], '["disposable_email_domain"]')
        self.assertNotIn("yopmail.com", str(db.execute.call_args_list))
        db.commit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
