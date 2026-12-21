from datetime import datetime, timedelta, timezone
import unittest

from fastapi import HTTPException
from services.activation_policy import token_is_valid, validate_activation, validate_password

NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)


def record(**changes):
    return {"email": "new@example.invalid", "access_type": "trial", "plan": "trial",
            "used": False, "expires_at": NOW + timedelta(hours=1), **changes}


def pending(**changes):
    return {"email": "new@example.invalid", "access_type": "trial", "plan": "trial",
            "status": "trial_pending", "starts_at": NOW - timedelta(days=1),
            "ends_at": NOW + timedelta(days=6), **changes}


class ActivationPolicyTests(unittest.TestCase):
    def denied(self, r, p, status, **kw):
        with self.assertRaises(HTTPException) as ctx:
            validate_activation(r, p, now=NOW, **kw)
        self.assertEqual(ctx.exception.status_code, status)

    def test_trial(self):
        self.assertEqual(validate_activation(record(), pending(), now=NOW), ("trial", "azur"))

    def test_paid(self):
        for plan in ("essentiel", "pro", "ultime"):
            self.assertEqual(validate_activation(record(access_type="paid", plan=plan),
                             pending(access_type="paid", plan=plan, status="paid_pending", ends_at=None),
                             now=NOW), ("paid", plan))

    def test_no_token(self):
        self.denied(None, pending(), 400)

    def test_used_token(self):
        self.denied(record(used=True), pending(), 400)

    def test_exact_expiry(self):
        self.denied(record(expires_at=NOW), pending(), 400)

    def test_missing_expiry(self):
        self.denied(record(expires_at=None), pending(), 400)

    def test_naive_utc(self):
        self.assertTrue(token_is_valid(record(expires_at=(NOW + timedelta(seconds=1)).replace(tzinfo=None)), now=NOW))

    def test_wrong_email(self):
        self.denied(record(), pending(email="other@example.invalid"), 403)

    def test_wrong_type(self):
        self.denied(record(), pending(access_type="paid"), 403)

    def test_wrong_plan(self):
        self.denied(record(), pending(plan="pro"), 403)

    def test_trial_expiry(self):
        self.denied(record(), pending(ends_at=NOW), 403)

    def test_missing_trial_date(self):
        self.denied(record(), pending(ends_at=None), 403)

    def test_no_pending_access(self):
        self.denied(record(), None, 403)

    def test_active_access_not_reusable(self):
        self.denied(record(), pending(status="trial_active"), 403)

    def test_existing_trial(self):
        self.denied(record(), pending(), 409, existing_user=True)

    def test_existing_paid(self):
        self.denied(record(access_type="paid", plan="pro"),
                    pending(access_type="paid", plan="pro", status="paid_pending"), 409, existing_user=True)

    def test_unknown_paid_plan(self):
        self.denied(record(access_type="paid", plan="unknown"),
                    pending(access_type="paid", plan="unknown", status="paid_pending"), 403)

    def test_password(self):
        for password in ("", "abc", "é" * 37):
            with self.assertRaises(HTTPException):
                validate_password(password)
        validate_password("example-test-password")


if __name__ == "__main__":
    unittest.main()
