"""Synthetic native SIO schema and conservative monthly cycle tests, no provider."""
import copy
import hashlib
import hmac
import json
import unittest
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException
from services.commercial_event_guard import authenticate, decode, Verified
from services.native_commercial_contract import parse, Notice, enabled, anniversary, next_cycle

NOW=datetime(2026,12,22,12,tzinfo=timezone.utc)
ENV={"LGD_SIO_NATIVE_COMMERCIAL_ENABLED":"1","LGD_SIO_SALE_STEP_ID":"22927242","SYSTEMEIO_PRICEPLAN_ESSENTIEL_IDS":"3309682",
     "SYSTEMEIO_PRICEPLAN_PRO_IDS":"3309684","SYSTEMEIO_PRICEPLAN_ULTIME_IDS":"3309687",
     "LGD_SIO_COMMERCIAL_NOT_BEFORE":(NOW-timedelta(days=1)).isoformat(),"SYSTEMEIO_WEBHOOK_SECRET":"relay-fixture-"+"r"*32}
for kind in ("sale","payment","cancel","trial"):ENV["LGD_SIO_NATIVE_SECRET_"+kind.upper()]=kind+"-fixture-"+"x"*32
EVENTS={"sale":"SALE_NEW","payment":"SUBSCRIPTION_PAYMENT_SUCCESSFUL","cancel":"SALE_CANCELED"}
C={"id":1,"contactId":2,"email":"native-fixture@example.invalid","paymentProcessor":"stripe"}
P={"id":3309682,"amount":2900,"currency":"EUR","type":"subscription","recurringOptions":{"trialPeriod":0,"interval":"month","intervalCount":1,"limitOfPayments":None}}
S={"customer":C,"funnelStep":{"id":22927242,"type":"offer-form","funnel":{"id":6294704}},"order":{"id":3,"createdAt":NOW.isoformat()},"orderItem":{"id":4,"createdAt":NOW.isoformat()},"pricePlan":P}
PAY={"customer":C,"subscriptionId":5,"items":[{"orderId":3,"orderItemId":4,"pricePlan":P}],"payment":{"id":6,"paidAt":NOW.isoformat(),"amount":{"net":2900,"tax":580,"total":3480,"currency":"EUR"}}}

def check(kind,body,env=ENV,sign_kind=None):
    raw=json.dumps(body).encode();_,normalized=decode(raw)
    secret=env["LGD_SIO_NATIVE_SECRET_"+(sign_kind or kind).upper()]
    h={"x-webhook-event":EVENTS[kind],"x-webhook-message-id":"fixture001","x-webhook-schema-version":"1","x-webhook-signature":hmac.new(secret.encode(),normalized,hashlib.sha256).hexdigest()}
    return parse(authenticate(raw,h,env.get("SYSTEMEIO_WEBHOOK_SECRET"),env),env,now=NOW)

class NativeAuthorityTests(unittest.TestCase):
    def test_flag_disabled_by_default(self):self.assertFalse(enabled({}));self.assertTrue(enabled(ENV))
    def test_bad_flag(self):
        with self.assertRaises(HTTPException):enabled({"LGD_SIO_NATIVE_COMMERCIAL_ENABLED":"yes"})
    def test_signed_sale_shape(self):
        a=check("sale",S);self.assertIsInstance(a,Notice);self.assertEqual(a.scope_facts["item_id"],4);self.assertIsNone(a.payment_id);self.assertNotIn("email",a.order_facts)
    def test_signed_payment_scope_and_tax(self):
        a,b=check("sale",S),check("payment",PAY);self.assertEqual(a.scope_facts,b.scope_facts);self.assertEqual((b.subscription_id,b.payment_id,b.tax,b.total),(5,6,580,3480));self.assertNotIn("email",b.payment_facts)
    def test_paypal_signed_authority(self):
        s,p=copy.deepcopy(S),copy.deepcopy(PAY);s["customer"]["paymentProcessor"]="paypal";p["customer"]["paymentProcessor"]="paypal-rest"
        self.assertEqual(check("sale",s).scope_facts,check("payment",p).scope_facts)
    def test_native_cancel_order_identity(self):
        self.assertEqual(check("cancel",S).order_facts,check("sale",S).order_facts)
    def test_sale_and_payment_separate_secrets(self):
        with self.assertRaises(HTTPException):check("payment",PAY,sign_kind="sale")
    def test_no_legacy(self):
        with self.assertRaises(HTTPException):parse(Verified(S,"sale",False,"NEW_SALE"),ENV,now=NOW)
    def test_catalog_config_exact(self):
        env={**ENV,"SYSTEMEIO_PRICEPLAN_ESSENTIEL_IDS":"3309682,111"}
        with self.assertRaises(HTTPException):check("sale",S,env)
    def test_secret_config(self):
        env=dict(ENV);del env["LGD_SIO_NATIVE_SECRET_TRIAL"]
        with self.assertRaises(HTTPException):check("sale",S,env)
    def test_foreign_scope_before_customer(self):
        s=copy.deepcopy(S);s["funnelStep"]["id"]=999;s.pop("customer");self.assertEqual(check("sale",s)["status"],"ignored")
    def test_test_price_rejected(self):
        p=copy.deepcopy(PAY);p["items"][0]["pricePlan"]={"id":99,"amount":100};self.assertEqual(check("payment",p)["status"],"ignored")
    def test_ambiguous_line(self):
        p=copy.deepcopy(PAY);p["items"].append(copy.deepcopy(p["items"][0]));self.assertEqual(check("payment",p)["reason"],"ambiguous_order_items")
    def test_discount_and_zero_ignored(self):
        for val in (0,100,2800):
            p=copy.deepcopy(PAY);p["payment"]["amount"]["net"]=val;self.assertEqual(check("payment",p)["status"],"review")
    def test_pre_cutover_not_grant(self):
        s=copy.deepcopy(S);s["order"]["createdAt"]=s["orderItem"]["createdAt"]=(NOW-timedelta(days=2)).isoformat();self.assertEqual(check("sale",s)["reason"],"pre_cutover_order")
    def test_payment_future(self):
        p=copy.deepcopy(PAY);p["payment"]["paidAt"]=(NOW+timedelta(hours=1)).isoformat();self.assertEqual(check("payment",p)["status"],"review")
    def test_different_identity_different_facts(self):
        p=copy.deepcopy(PAY);p["customer"]["email"]="other@example.invalid";self.assertNotEqual(check("sale",S).scope_facts,check("payment",p).scope_facts)
    def test_paid_recurring_terms(self):
        p=copy.deepcopy(PAY);p["items"][0]["pricePlan"]["recurringOptions"]["intervalCount"]=12
        with self.assertRaises(HTTPException):check("payment",p)
    def test_no_money_without_full_price(self):
        p=copy.deepcopy(PAY);p["payment"]["amount"]["total"]=1;self.assertEqual(check("payment",p)["status"],"review")
    def test_calendar_anchor_end_of_month(self):
        a=datetime(2026,1,31,20,tzinfo=timezone.utc);b=datetime(2026,2,28,5,tzinfo=timezone.utc);c=datetime(2026,3,31,1,tzinfo=timezone.utc)
        self.assertEqual(anniversary(a,1).isoformat(),"2026-02-28");self.assertEqual(next_cycle(a,a,b,0),1);self.assertEqual(next_cycle(a,b,c,1),2)
    def test_early_duplicate_gap_no_cycle(self):
        a=datetime(2026,1,31,tzinfo=timezone.utc);b=datetime(2026,2,28,tzinfo=timezone.utc)
        for paid,last,cycle in [(a+timedelta(days=15),a,0),(b+timedelta(days=1),b,1),(a+timedelta(days=100),a,0),(a,b,1)]:
            self.assertIsNone(next_cycle(a,last,paid,cycle))
    def test_late_payment_short_gap_review(self):
        a=datetime(2026,1,1,tzinfo=timezone.utc);b=datetime(2026,2,20,tzinfo=timezone.utc);c=datetime(2026,3,1,tzinfo=timezone.utc)
        self.assertEqual(next_cycle(a,a,b,0),1);self.assertIsNone(next_cycle(a,b,c,1))

if __name__=="__main__":unittest.main()
