import unittest
from unittest.mock import patch, MagicMock
from scripts.preprod import sio_subscription_probe as p


class SioEvidenceProbeTests(unittest.TestCase):
    def test_summary_never_returns_values(self):
        result = p.summarize({"items": [{"id": 12345, "customer": {"email": "private@example.invalid"},
                                        "currentPeriodEnd": "2026-12-30", "unknown": "secret"}], "hasMore": True})
        self.assertEqual(result["records_examined"], 1)
        self.assertEqual(result["candidate_fields"]["currentPeriodEnd"], {"present": 1, "non_null": 1})
        self.assertNotIn("private@", repr(result))
        self.assertNotIn("2026-12-30", repr(result))
        self.assertNotIn("secret", repr(result))
        self.assertNotIn("12345", repr(result))

    def test_empty_and_unexpected(self):
        self.assertEqual(p.summarize({"items": []})["records_examined"], 0)
        self.assertEqual(p.summarize({"items": ["bad"]})["shape"], "unexpected")
        self.assertEqual(p.summarize({"items": [{}] * 11})["shape"], "unexpected")

    def test_tax_and_old_catalog_are_review_only(self):
        payload = {"items": [{"pricePlan": {"id": 3309684}}],
                   "payment": {"amount": {"net": 6700, "tax": 1340, "total": 8040, "currency": "EUR"}}}
        self.assertEqual(p.inspect_payment(payload), {"status": "review", "reason": "tax_difference", "period_verified": False})
        payload["items"][0]["pricePlan"]["id"] = 3114411
        self.assertEqual(p.inspect_payment(payload)["reason"], "outside_audited_catalog")

    def test_never_approves_even_matching_price(self):
        payload = {"items": [{"pricePlan": {"id": 3309682}}],
                   "payment": {"amount": {"net": 2900, "tax": 0, "total": 2900, "currency": "eur"}}}
        self.assertEqual(p.inspect_payment(payload)["status"], "review")
        payload["payment"]["amount"]["total"] = 3000
        self.assertEqual(p.inspect_payment(payload)["reason"], "inconsistent_amount")

    def test_probe_mocked_get_only(self):
        with patch.object(p.urllib.request, "build_opener") as factory:
            response = MagicMock()
            response.status = 200
            response.read.return_value = b'{"items":[],"hasMore":false}'
            factory.return_value.open.return_value.__enter__.return_value = response
            self.assertEqual(p.probe("fake-ci-key")["http_status"], 200)
            req = factory.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, p.URL)
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(p.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.invalid"))
        with patch.object(p.urllib.request, "build_opener") as factory:
            self.assertEqual(p.probe("invalid\nkey")["status"], "invalid_key_format")
            factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
