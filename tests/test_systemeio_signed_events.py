import hashlib
import hmac
import json
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from services import systemeio_signed_event_service as svc

ENV = {
    "LGD_SIO_V2_MODE": "capture",
    "LGD_SIO_V2_SECRET_TRIAL": "t"*32,
    "LGD_SIO_V2_SECRET_SALE": "s"*32,
    "LGD_SIO_V2_SECRET_PAYMENT": "p"*32,
    "LGD_SIO_V2_SECRET_CANCEL": "c"*32,
    "LGD_SIO_V2_SECRET_FAILURE": "f"*32,
    "LGD_SIO_V2_IDENTITY_SECRET": "i"*32,
    "LGD_SIO_V2_TRIAL_URLS": "https://preview.example.invalid/trial",
    "LGD_SIO_V2_SALE_STEP_ID": "42",
    "LGD_SIO_V2_PLAN_IDS": '{"50":"pro"}',
}


def payment():
    return {"subscriptionId": 123, "customer": {"id": 10, "email": "ci@example.invalid"},
            "items": [{"orderId": 70, "orderItemId": 80,
                       "pricePlan": {"id": 50, "type": "subscription", "amount": 6700,
                                     "currency": "EUR", "recurringOptions": {
                                         "trialPeriod": 0, "interval": "month",
                                         "intervalCount": 1, "limitOfPayments": None}}}],
            "payment": {"id": 90, "amount": {"total": 6700, "currency": "EUR"},
                        "paidAt": "2026-12-01T10:00:00+00:00"}}


def headers(kind, body):
    # Independent reference serializer based on official documented example.
    canonical = json.dumps(body, ensure_ascii=True, separators=(",", ":")).replace("/", "\\/")
    signature = hmac.new(ENV["LGD_SIO_V2_SECRET_"+kind.upper()].encode(),
                         canonical.encode(), hashlib.sha256).hexdigest()
    return {"x-webhook-signature":signature,"x-webhook-event":svc.EVENTS[kind],
            "x-webhook-schema-version":"1","x-webhook-message-id":"ci-message-1"}


class SignedEventsTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", ENV, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def decode(self, kind, body, head=None):
        data, message, digest = svc.authenticate(kind, json.dumps(body).encode(), head or headers(kind,body))
        return svc.parse_event(kind,data,digest)

    def test_normalization_official_shape(self):
        raw = '{"contact":{"sourceURL":"http://example.com","name":"Prénom"}}'.encode()
        _, normalized = svc.normalized_payload(raw)
        self.assertEqual(normalized, b'{"contact":{"sourceURL":"http:\\/\\/example.com","name":"Pr\\u00e9nom"}}')

    def test_off(self):
        with patch.dict("os.environ",{"LGD_SIO_V2_MODE":"off"}):
            with self.assertRaises(HTTPException) as ctx:
                self.decode("payment",payment())
            self.assertEqual(ctx.exception.status_code,503)

    def test_missing_signature(self):
        b=payment(); h=headers("payment",b);h.pop("x-webhook-signature")
        with self.assertRaises(HTTPException) as ctx:self.decode("payment",b,h)
        self.assertEqual(ctx.exception.status_code,401)

    def test_tampered_body(self):
        b=payment();h=headers("payment",b);b["payment"]["id"]=91
        with self.assertRaises(HTTPException) as ctx:self.decode("payment",b,h)
        self.assertEqual(ctx.exception.status_code,401)

    def test_cross_event_signature(self):
        b=payment();h=headers("payment",b);h["x-webhook-event"]="SUBSCRIPTION_PAYMENT_FAILED"
        with self.assertRaises(HTTPException) as ctx:self.decode("failure",b,h)
        self.assertEqual(ctx.exception.status_code,401)

    def test_reused_secrets_fail_closed(self):
        with patch.dict("os.environ",{"LGD_SIO_V2_SECRET_CANCEL":ENV["LGD_SIO_V2_SECRET_PAYMENT"]}):
            with self.assertRaises(HTTPException) as ctx:self.decode("payment",payment())
            self.assertEqual(ctx.exception.status_code,503)

    def test_reject_duplicate_keys(self):
        with self.assertRaises(HTTPException):svc.normalized_payload(b'{"a":1,"a":2}')

    def test_reject_invalid_json_constants(self):
        with self.assertRaises(HTTPException):svc.normalized_payload(b'{"a":NaN}')

    def test_trial_exact_source(self):
        body={"contact":{"id":12,"email":"ci@example.invalid","sourceURL":"https://preview.example.invalid/trial?utm_source=ci"}}
        self.assertEqual(self.decode("trial",body).business_key,"contact:12")
        body["contact"]["sourceURL"]="https://preview.example.invalid/not-trial"
        self.assertIsNone(self.decode("trial",body))

    def test_payment_candidate_and_no_raw_email(self):
        event=self.decode("payment",payment())
        self.assertEqual((event.disposition,event.business_key,event.amount_total),("payment_candidate","payment:90",6700))
        self.assertNotIn("ci@example.invalid",repr(event))
        self.assertEqual(len(event.subject_key),64)

    def test_unknown_plan_is_ignored(self):
        b=payment();b["items"][0]["pricePlan"]["id"]=99
        self.assertIsNone(self.decode("payment",b))

    def test_old_nonmonthly_plan_rejected(self):
        b=payment();b["items"][0]["pricePlan"]["recurringOptions"]["interval"]="day"
        with self.assertRaises(HTTPException) as ctx:self.decode("payment",b)
        self.assertEqual(ctx.exception.status_code,409)

    def test_zero_payment_rejected(self):
        b=payment();b["payment"]["amount"]["total"]=0
        with self.assertRaises(HTTPException):self.decode("payment",b)

    def test_multiple_items_no_automatic_candidate(self):
        b=payment();b["items"].append(dict(b["items"][0]))
        with self.assertRaises(HTTPException) as ctx:self.decode("payment",b)
        self.assertEqual(ctx.exception.status_code,409)

    def test_sale_and_cancel_are_not_payment(self):
        b=payment()
        body={"customer":b["customer"],"funnelStep":{"id":42},"order":{"id":70},
              "orderItem":{"id":80},"pricePlan":b["items"][0]["pricePlan"]}
        for kind, expected in (("sale","sale_notice"),("cancel","cancel_candidate")):
            event=self.decode(kind,body)
            self.assertEqual(event.disposition,expected)
            self.assertIsNone(event.payment_id)

    def test_payment_failure_not_payment(self):
        b=payment();del b["payment"]
        self.assertEqual(self.decode("failure",b).disposition,"failure_notice")

    def test_receipt_write_only_no_commit(self):
        event=self.decode("payment",payment())
        db=MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value=1
        self.assertEqual(svc.record_event(db,event,"ci-message-1","a"*64),"captured")
        query,params=db.execute.call_args.args
        self.assertIn("lgd_sio_signed_events",str(query))
        self.assertEqual(params["payment_id"],90)
        self.assertNotIn("ci@example.invalid",str(params))
        db.commit.assert_not_called()


if __name__=="__main__":
    unittest.main()
