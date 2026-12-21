import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from fastapi import HTTPException
from services import trial_ip_service as ip, turnstile_service as ts, trial_shield_service as shield

ENV = {"LGD_TRIAL_TURNSTILE_MODE": "required", "LGD_TRIAL_TURNSTILE_SITE_KEY": "public-test",
       "LGD_TRIAL_TURNSTILE_SECRET_KEY": "private-test", "LGD_TRIAL_TURNSTILE_HOSTNAMES": "preview.example.invalid"}


class IPTests(unittest.TestCase):
    def req(self, host):
        return SimpleNamespace(client=SimpleNamespace(host=host), headers={"x-forwarded-for": "1.1.1.1"})

    def test_off(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(ip.trusted_client_ip(self.req("8.8.8.8")))

    def test_trusted_client_and_not_header(self):
        with patch.dict("os.environ", {"LGD_TRIAL_SHIELD_IP_MODE": "verified_client"}, clear=True):
            self.assertEqual(ip.trusted_client_ip(self.req("8.8.8.8")), "8.8.8.8")
            self.assertEqual(ip.trusted_client_ip(self.req("::ffff:8.8.8.8")), "8.8.8.8")
            for host in ("127.0.0.1", "10.1.1.1", "garbage", "224.0.0.1", "fe80::1%eth0"):
                self.assertIsNone(ip.trusted_client_ip(self.req(host)))
            self.assertIsNone(ip.trusted_client_ip(None))

    @patch.object(shield, "observation_secret", return_value=b"x" * 32)
    def test_ip_counts_and_hmac(self, _secret):
        db = MagicMock()
        result = db.execute.return_value
        result.scalar_one.return_value = 0
        result.scalar_one_or_none.return_value = 42
        result.mappings.return_value.one.return_value = {"h24": 3, "d7": 5}
        self.assertTrue(shield.observe_trial_activation(db, email="a@example.invalid",
                        activation_id=7, client_ip="8.8.8.8"))
        calls = db.execute.call_args_list
        self.assertEqual(len(calls), 6)
        self.assertEqual(calls[-1].args[1], {"attempt_id": 42, "prior": 0, "ip_24h": 3, "ip_7d": 5,
                                           "reasons": '["email_domain_not_listed"]'})
        self.assertNotIn("8.8.8.8", str(calls))
        db.commit.assert_not_called()


class TurnstileTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict("os.environ", ENV, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.db = MagicMock()
        self.db.execute.return_value.scalar_one_or_none.return_value = "inserted"
        self.http = patch.object(ts.requests, "post")
        self.post = self.http.start()
        self.addCleanup(self.http.stop)
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {
            "success": True, "hostname": "preview.example.invalid", "action": ts.ACTION}

    def denied(self, token, status):
        with self.assertRaises(HTTPException) as ctx:
            ts.verify_and_reserve(self.db, token)
        self.assertEqual(ctx.exception.status_code, status)

    def test_public_config_no_secret(self):
        self.assertEqual(ts.public_config("paid"), {"required": False})
        self.assertEqual(ts.public_config("trial"), {"required": True, "site_key": "public-test", "action": ts.ACTION})

    def test_off(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(ts.required_for_trial())
            self.assertEqual(ts.public_config("trial"), {"required": False})

    def test_missing_config(self):
        with patch.dict("os.environ", {"LGD_TRIAL_TURNSTILE_SECRET_KEY": ""}):
            self.denied("test-token", 503)
        self.post.assert_not_called()

    def test_missing_or_long_token(self):
        for token in (None, "", "a" * 2049):
            self.denied(token, 400)
        self.post.assert_not_called()

    def test_success_and_digest_only(self):
        ts.verify_and_reserve(self.db, "test-token")
        self.assertEqual(self.post.call_args.kwargs["data"], {"secret": "private-test", "response": "test-token"})
        self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
        self.assertNotIn("test-token", str(self.db.execute.call_args))
        self.db.commit.assert_not_called()

    def test_replay(self):
        self.db.execute.return_value.scalar_one_or_none.return_value = None
        self.denied("test-token", 400)

    def test_invalid_provider_token(self):
        self.post.return_value.json.return_value = {"success": False, "error-codes": ["timeout-or-duplicate"]}
        self.denied("test-token", 400)
        self.db.execute.assert_not_called()

    def test_wrong_action_or_hostname(self):
        for change in ({"action": "login"}, {"hostname": "other.example.invalid"}):
            self.post.return_value.json.return_value = {
                "success": True, "hostname": "preview.example.invalid", "action": ts.ACTION, **change}
            self.denied("test-token", 400)
        self.db.execute.assert_not_called()

    def test_provider_timeout(self):
        self.post.side_effect = requests.Timeout("mock secret")
        self.denied("test-token", 503)
        self.db.execute.assert_not_called()

    def test_provider_error(self):
        self.post.return_value.json.return_value = {"success": False, "error-codes": ["internal-error"]}
        self.denied("test-token", 503)
        self.db.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
