import unittest
from services.trial_risk_engine import assess, mailbox_identity


class RiskTests(unittest.TestCase):
    def risk(self, **kw):
        return assess(**{"email_signal": "email_domain_not_listed", "prior_grants": 0,
                        "mailbox_10m": 0, "ip_10m": None, "ip_24h": None,
                        "ip_grants_24h": None, "ip_grants_7d": None, **kw})

    def test_gmail_alias(self):
        self.assertEqual(mailbox_identity(" A.B+test@googlemail.com "), "ab@gmail.com")
        self.assertEqual(mailbox_identity("ab@gmail.com"), "ab@gmail.com")

    def test_other_domains_unchanged(self):
        self.assertEqual(mailbox_identity("a.b+tag@outlook.com"), "a.b+tag@outlook.com")
        self.assertEqual(mailbox_identity("a.b+tag@business.example"), "a.b+tag@business.example")

    def test_unknown_allows(self):
        self.assertEqual(self.risk().decision, "allow")
        self.assertEqual(self.risk(email_signal="email_domain_allowlisted").score, 0)

    def test_disposable_review(self):
        r = self.risk(email_signal="disposable_email_domain")
        self.assertEqual((r.score, r.decision), (60, "review"))

    def test_ip_not_permanent_block(self):
        r = self.risk(ip_grants_24h=5, ip_grants_7d=10)
        self.assertEqual((r.score, r.decision), (45, "allow"))

    def test_combined_risk_capped(self):
        r = self.risk(email_signal="disposable_email_domain", ip_grants_24h=5)
        self.assertEqual((r.score, r.decision), (100, "review"))

    def test_prior_grant_denies(self):
        r = self.risk(prior_grants=1)
        self.assertEqual((r.score, r.decision), (100, "deny"))

    def test_short_limits(self):
        for kw in ({"mailbox_10m": 3}, {"ip_10m": 10}):
            r = self.risk(**kw)
            self.assertEqual((r.decision, r.retry_after), ("rate_limited", 600))

    def test_rate_limit_precedes_duplicate_denial(self):
        r = self.risk(prior_grants=1, mailbox_10m=3)
        self.assertEqual((r.score, r.decision), (100, "rate_limited"))

    def test_daily_limit(self):
        r = self.risk(ip_24h=30)
        self.assertEqual((r.decision, r.retry_after), ("rate_limited", 86400))

    def test_below_limits(self):
        self.assertEqual(self.risk(mailbox_10m=2, ip_10m=9, ip_24h=29).decision, "allow")


if __name__ == "__main__":
    unittest.main()
