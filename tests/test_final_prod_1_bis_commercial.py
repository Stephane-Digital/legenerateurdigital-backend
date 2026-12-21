"""Pure protocol tests, no provider, no real data, no database."""
import hashlib
import hmac
import json
import unittest
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from services.commercial_event_guard import authenticate, classify, decode, Command

SECRET = "local-fictional-commercial-key-only-123456"
TRIAL_SECRET = "local-fictional-native-trial-key-only-4567"
SALE_SECRET = "local-fictional-native-sale-key-only-45678"
CANCEL_SECRET = "local-fictional-native-cancel-key-only-456"
NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
ENV = {"SYSTEMEIO_PRICEPLAN_ESSENTIEL_IDS":"910001","SYSTEMEIO_PRICEPLAN_PRO_IDS":"910002",
       "SYSTEMEIO_PRICEPLAN_ULTIME_IDS":"910003","LGD_SIO_SALE_STEP_ID":"920001",
       "LGD_SIO_TRIAL_STEP_ID":"920002","LGD_SIO_TRIAL_URLS":"https://example.invalid/trial",
       "LGD_SIO_COMMERCIAL_NOT_BEFORE":(NOW-timedelta(days=1)).isoformat(),
       "LGD_SIO_NATIVE_SECRET_TRIAL":TRIAL_SECRET,"LGD_SIO_NATIVE_SECRET_SALE":SALE_SECRET,
       "LGD_SIO_NATIVE_SECRET_CANCEL":CANCEL_SECRET}

def sale(**changes):
    return {"event":"NEW_SALE","email":"fake@example.invalid","pricePlan":{"id":910002},
            "funnelStep":{"id":920001},"orderItem":{"id":930001},
            "occurred_at":NOW.isoformat(),**changes}

def trial(**changes):
    return {"event":"TRIAL_OPTIN","email":"fake@example.invalid","funnelStep":{"id":920002},
            "external_id":"fixture-contact","occurred_at":NOW.isoformat(),**changes}

def sign(raw, secret=SECRET):
    return hmac.new(secret.encode(),raw,hashlib.sha256).hexdigest()

def verified(payload, **kw):
    raw=json.dumps(payload,separators=(",",":")).encode()
    return authenticate(raw,{"x-webhook-signature":sign(raw),
        "x-webhook-event":payload.get("event",payload.get("type",""))},SECRET,kw.get("env",ENV))

def accept(payload,env=ENV):
    return classify(verified(payload,env=env),env,NOW)

class CommercialGuardTests(unittest.TestCase):
    def denies(self, code, fn, *args, **kw):
        with self.assertRaises(HTTPException) as e:
            fn(*args,**kw)
        self.assertEqual(e.exception.status_code,code)

    def test_unsigned_denied(self):
        self.denies(401,authenticate,b'{}',{},SECRET,ENV)

    def test_bad_signature_denied(self):
        raw=json.dumps(sale()).encode()
        self.denies(401,authenticate,raw,{"x-webhook-signature":"0"*64},SECRET,ENV)

    def test_empty_secret_denied(self):
        raw=b'{"event":"NEW_SALE"}'
        self.denies(503,authenticate,raw,{"x-webhook-signature":sign(raw,"")}, "",ENV)

    def test_event_header_cannot_override_signed_body(self):
        raw=json.dumps(sale()).encode()
        self.denies(401,authenticate,raw,{"x-webhook-signature":sign(raw),"x-webhook-event":"SALE_CANCELED"},SECRET,ENV)

    def test_duplicate_json_keys_denied(self):
        self.denies(400,decode,b'{"event":"NEW_SALE","event":"SALE_CANCELED"}')

    def test_non_object_and_nonfinite_denied(self):
        for raw in (b'[]',b'{"x":NaN}',b'{"x":Infinity}',b'\xff'):
            self.denies(400,decode,raw)

    def test_oversized_denied(self):
        self.denies(400,decode,b'a'*262145)

    def test_valid_signed_sale(self):
        cmd=accept(sale())
        self.assertIsInstance(cmd,Command)
        self.assertEqual((cmd.kind,cmd.plan,cmd.email),("sale","pro","fake@example.invalid"))

    def test_valid_signed_cancel_same_binding_different_event(self):
        a,b=accept(sale()),accept(sale(event="SALE_CANCELED"))
        self.assertEqual(a.business_key,b.business_key)
        self.assertNotEqual(a.event_key,b.event_key)

    def test_replay_alias_and_format_same_receipt(self):
        a=accept(sale())
        payload=sale(event="SALE_COMPLETED")
        raw=json.dumps(payload,indent=2).encode()
        b=classify(authenticate(raw,{"x-webhook-signature":sign(raw)},SECRET,ENV),ENV,NOW)
        self.assertEqual(a.event_key,b.event_key)
        self.assertEqual(a.fingerprint,b.fingerprint)

    def test_same_id_other_subject_detected_in_fingerprint(self):
        a,b=accept(sale()),accept(sale(email="other@example.invalid"))
        self.assertEqual(a.event_key,b.event_key)
        self.assertNotEqual(a.fingerprint,b.fingerprint)

    def test_foreign_catalog_ignored(self):
        self.assertEqual(accept(sale(pricePlan={"id":999999}))["reason"],"unknown_plan")

    def test_foreign_cancellation_ignored(self):
        self.assertEqual(accept(sale(event="SALE_CANCELED",pricePlan={"id":999999}))["status"],"ignored")

    def test_foreign_step_ignored(self):
        self.assertEqual(accept(sale(funnelStep={"id":999999}))["reason"],"foreign_sale_step")

    def test_missing_step_ignored(self):
        p=sale();del p["funnelStep"]
        self.assertEqual(accept(p)["reason"],"foreign_sale_step")

    def test_one_euro_never_accepted_as_lgd(self):
        self.assertEqual(accept(sale(pricePlan={"id":910002,"amount":100,"currency":"eur"}))["reason"],"catalog_terms_mismatch")

    def test_catalog_conflict_fails_closed(self):
        self.denies(503,accept,sale(),{**ENV,"SYSTEMEIO_PRICEPLAN_ULTIME_IDS":"910002"})

    def test_ambiguity_in_email_fails_closed(self):
        self.denies(409,accept,sale(customer={"email":"other@example.invalid"}))

    def test_ambiguous_price_fails_closed(self):
        self.denies(409,accept,sale(price_plan={"id":910001}))

    def test_missing_business_identity_fails_closed(self):
        p=sale();del p["orderItem"]
        self.denies(400,accept,p)

    def test_pre_cutover_sale_review(self):
        p=sale(occurred_at=(NOW-timedelta(days=2)).isoformat())
        self.assertEqual(accept(p)["reason"],"pre_cutover_occurrence")

    def test_missing_cutover_fails_closed(self):
        env=dict(ENV);del env["LGD_SIO_COMMERCIAL_NOT_BEFORE"]
        self.denies(503,accept,sale(),env)

    def test_future_event_review(self):
        self.assertEqual(accept(sale(occurred_at=(NOW+timedelta(days=1)).isoformat()))["reason"],"occurrence_outside_window")

    def test_valid_trial(self):
        self.assertEqual(accept(trial()).kind,"trial")

    def test_trial_cannot_smuggle_commercial_price(self):
        self.assertEqual(accept(trial(pricePlan={"id":910002}))["reason"],"mixed_trial_commercial")

    def test_foreign_trial_ignored(self):
        self.assertEqual(accept(trial(funnelStep={"id":999999}))["reason"],"foreign_trial_step")

    def test_heuristic_words_not_authority(self):
        self.assertEqual(accept(sale(event="UNRELATED",note="SALE_CANCELED"))["status"],"ignored")

    def test_unsigned_header_only_native_fails(self):
        self.denies(401,authenticate,b"{}",{"x-webhook-event":"SALE_NEW"},SECRET,ENV)

    def native(self,body,event,secret,env=ENV):
        raw=json.dumps(body,ensure_ascii=False,indent=2).encode()
        _,normalized=decode(raw)
        headers={"x-webhook-signature":sign(normalized,secret),"x-webhook-event":event,
                 "x-webhook-schema-version":"1","x-webhook-message-id":"fixture-msg"}
        return classify(authenticate(raw,headers,SECRET,env),env,NOW)

    def test_native_sale_is_review_not_payment_proof(self):
        self.assertEqual(self.native({"customer":{"email":"fake@example.invalid"}},"SALE_NEW",SALE_SECRET)["status"],"review")

    def test_native_cancel_is_review_not_verified_binding(self):
        self.assertEqual(self.native({"customer":{"email":"fake@example.invalid"}},"SALE_CANCELED",CANCEL_SECRET)["status"],"review")

    def test_native_header_substitution_denied(self):
        self.denies(401,self.native,{"customer":{"email":"fake@example.invalid"}},"SALE_CANCELED",SALE_SECRET)

    def test_native_reused_secret_denied(self):
        env={**ENV,"LGD_SIO_NATIVE_SECRET_CANCEL":SALE_SECRET}
        self.denies(503,self.native,{},"SALE_NEW",SALE_SECRET,env)

    def test_native_trial_source_and_unicode_signature(self):
        cmd=self.native({"contact":{"id":10,"email":"fake@example.invalid",
             "sourceURL":"https://example.invalid/trial","registeredAt":NOW.isoformat(),
             "fields":[{"fieldName":"Prénom","value":"Émile"}]}},"CONTACT_OPT_IN",TRIAL_SECRET)
        self.assertEqual(cmd.kind,"trial")

    def test_native_trial_other_source_ignored(self):
        reply=self.native({"contact":{"id":10,"email":"fake@example.invalid",
             "sourceURL":"https://example.invalid/not-trial","registeredAt":NOW.isoformat()}},
             "CONTACT_OPT_IN",TRIAL_SECRET)
        self.assertEqual(reply["reason"],"foreign_trial_source")

    def test_nested_historical_authenticated_event(self):
        payload={"type":"customer.sale.completed","created_at":NOW.isoformat(),
                 "data":{"customer":{"email":"fake@example.invalid"},"offer_price_plan":{"id":910002},
                         "funnel_step":{"id":920001},"order_item":{"id":930001}}}
        self.assertEqual(accept(payload).business_key,accept(sale()).business_key)

if __name__=="__main__":
    unittest.main()
