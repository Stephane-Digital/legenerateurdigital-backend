import os
import unittest
from unittest.mock import patch


class B3Tests(unittest.TestCase):
    def test_restore_even_when_interrupted(self):
        import preprod_b3 as suite
        provider = suite.turnstile.requests
        classifier = suite.domains._load_lists
        with patch.dict(os.environ, {"LGD_TRIAL_SHIELD_MODE":"observe",
                                     "LGD_TRIAL_TURNSTILE_MODE":"off"}):
            before = dict(os.environ)
            with self.assertRaisesRegex(RuntimeError, "controlled"):
                with suite._isolated():
                    self.assertTrue(suite.turnstile.required_for_trial())
                    self.assertEqual(os.environ["LGD_TRIAL_SHIELD_MODE"],"enforce")
                    self.assertIsNot(suite.turnstile.requests,provider)
                    self.assertEqual(suite.domains.classify_email_domain("test@review.invalid"),
                                     suite.domains.DISPOSABLE)
                    raise RuntimeError("controlled")
            self.assertEqual(dict(os.environ),before)
            self.assertIs(suite.turnstile.requests,provider)
            self.assertIs(suite.domains._load_lists,classifier)

    def test_same_mailbox_aliases_and_independent_address(self):
        from services.trial_risk_engine import mailbox_identity
        base = mailbox_identity("B3Fixture@gmail.com")
        self.assertEqual(base,mailbox_identity("b3.fixture+test@googlemail.com"))
        self.assertNotEqual(base,mailbox_identity("independent@example.invalid"))

    def test_shared_ip_alone_is_not_prior_mailbox_grant(self):
        from services.trial_risk_engine import assess
        risk = assess(email_signal="email_domain_not_listed",prior_grants=0,mailbox_10m=0,
                      ip_10m=1,ip_24h=3,ip_grants_24h=2,ip_grants_7d=2)
        self.assertEqual(risk.decision,"allow")
