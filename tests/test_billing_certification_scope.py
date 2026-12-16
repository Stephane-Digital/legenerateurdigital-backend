import copy
import hashlib
import hmac
import json
import unittest
from dataclasses import replace
from scripts.preprod.billing_certification_scope import Scope, ScopeError, capture_payment
from services.systemeio_signed_event_service import normalized_payload

SECRET = b"x" * 32
SCOPE = Scope(900001, 900002, "billing@example.invalid", "acct_fixture")
BODY = {
    "subscriptionId": 10,
    "customer": {"id": 20, "email": SCOPE.email, "paymentProcessor": "stripe"},
    "items": [{"orderId": 30, "orderItemId": 40, "pricePlan": {
        "id": SCOPE.plan_id, "amount": 100, "currency": "EUR", "type": "subscription",
        "recurringOptions": {"interval": "month", "intervalCount": 1,
                             "trialPeriod": 0, "limitOfPayments": None}}}],
    "payment": {"id": 50, "paidAt": "2026-12-16T18:00:00+01:00",
                "amount": {"net": 100, "tax": 0, "total": 100, "currency": "EUR"}}
}


def run(body, scope=SCOPE, tamper=False):
    raw = json.dumps(body).encode()
    _, norm = normalized_payload(raw)
    sig = hmac.new(SECRET, norm, hashlib.sha256).hexdigest()
    return capture_payment(raw, {"x-webhook-event": "SUBSCRIPTION_PAYMENT_SUCCESSFUL",
        "x-webhook-schema-version": "1", "x-webhook-message-id": "fixture",
        "x-webhook-signature": "0"*64 if tamper else sig}, scope=scope, secret=SECRET)


class CertificationTests(unittest.TestCase):
    def test_candidate(self):
        e = run(BODY)
        self.assertEqual((e.payment_id, e.subscription_id, e.amount), (50, 10, 100))
        self.assertNotIn(SCOPE.email, repr(e))

    def test_signature(self):
        with self.assertRaises(ScopeError):
            run(BODY, tamper=True)

    def test_production_scope(self):
        for scope in (replace(SCOPE, plan_id=3309682), replace(SCOPE, step_id=22927242)):
            with self.assertRaises(ScopeError):
                run(BODY, scope)

    def test_wrong_email(self):
        b = copy.deepcopy(BODY)
        b["customer"]["email"] = "other@example.invalid"
        with self.assertRaises(ScopeError):
            run(b)

    def test_wrong_plan(self):
        b = copy.deepcopy(BODY)
        b["items"][0]["pricePlan"]["id"] = 3309684
        with self.assertRaises(ScopeError):
            run(b)

    def test_wrong_amount(self):
        b = copy.deepcopy(BODY)
        b["payment"]["amount"]["total"] = 101
        with self.assertRaises(ScopeError):
            run(b)

    def test_multiple_items(self):
        b = copy.deepcopy(BODY)
        b["items"].append(copy.deepcopy(b["items"][0]))
        with self.assertRaises(ScopeError):
            run(b)

    def test_repeat_is_same_evidence_not_grant(self):
        self.assertEqual(run(BODY), run(BODY))
