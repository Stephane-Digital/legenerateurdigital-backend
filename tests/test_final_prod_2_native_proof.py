import copy
import hashlib
import hmac
import json
import unittest
from datetime import datetime, timezone

from fastapi import HTTPException
from services.commercial_native_proof import (Review, StripeRead, verify_sio_pair, stripe_event, reconcile_stripe, verify_native_proofs)
from services.commercial_event_guard import decode

ENV = {"SYSTEMEIO_WEBHOOK_SECRET":"relay-"+"r"*40,"LGD_SIO_NATIVE_SECRET_SALE":"sale-"+"s"*40,
       "LGD_SIO_NATIVE_SECRET_PAYMENT":"payment-"+"p"*40}
SECRET = "whsec_"+"x"*40
NOW = 1797955200
PAID = datetime.fromtimestamp(NOW,timezone.utc).isoformat()
START = NOW-1000
PRICE = {"id":3309682,"amount":2900,"currency":"EUR","type":"subscription",
         "recurringOptions":{"interval":"month","intervalCount":1,"trialPeriod":0,"limitOfPayments":None}}
CUSTOMER = {"id":11,"contactId":23,"email":"fixture@example.invalid","paymentProcessor":"stripe"}
SALE={"customer":CUSTOMER,"funnelStep":{"id":22927242,"type":"offer-form","funnel":{"id":6294704}},
      "order":{"id":11,"createdAt":PAID},"orderItem":{"id":12,"createdAt":PAID},"pricePlan":PRICE}
PAY={"subscriptionId":13,"customer":CUSTOMER,"items":[{"orderId":11,"orderItemId":12,"pricePlan":PRICE}],
     "payment":{"id":14,"paidAt":PAID,"amount":{"net":2900,"tax":580,"total":3480,"currency":"EUR"}}}
EVENT={"object":"event","id":"evt_fixture","livemode":False,"type":"invoice.paid","data":{"object":{"object":"invoice","id":"in_fixture"}}}

def sio(body,event,key):
    raw=json.dumps(body).encode(); _,normalized=decode(raw)
    return raw,{"x-webhook-event":event,"x-webhook-message-id":"fixture001","x-webhook-schema-version":"1",
                "x-webhook-signature":hmac.new(ENV[key].encode(),normalized,hashlib.sha256).hexdigest()}

def pair(s=SALE,p=PAY):
    return verify_sio_pair(*sio(s,"SALE_NEW","LGD_SIO_NATIVE_SECRET_SALE"),
                           *sio(p,"SUBSCRIPTION_PAYMENT_SUCCESSFUL","LGD_SIO_NATIVE_SECRET_PAYMENT"),environ=ENV)

def signed(e=EVENT,stamp=NOW):
    raw=json.dumps(e).encode(); sig=hmac.new(SECRET.encode(),str(stamp).encode()+b"."+raw,hashlib.sha256).hexdigest()
    return raw,f"t={stamp},v1={sig}"

def exact(kind,id,**facts):
    return {"object":kind,"id":id,"livemode":False,**facts}

def collection(*items):
    return {"object":"list","has_more":False,"data":list(items)}


def graph():
    return {
     ("account",None):{"object":"account","id":"acct_fixture"},
     ("events","evt_fixture"):copy.deepcopy(EVENT),
     ("invoices","in_fixture"):exact("invoice","in_fixture",status="paid",billing_reason="subscription_create",currency="eur",customer_email="fixture@example.invalid",customer="cus_fixture",amount_paid=3480,amount_due=3480,total=3480,total_excluding_tax=2900,amount_remaining=0,starting_balance=0,ending_balance=0,pre_payment_credit_notes_amount=0,post_payment_credit_notes_amount=0,
      parent={"type":"subscription_details","subscription_details":{"subscription":"sub_fixture","metadata":{"systemeio_sid":"13"}}},
      lines=collection({"parent":{"type":"subscription_item_details","subscription_item_details":{"proration":False,"subscription":"sub_fixture","subscription_item":"si_fixture"}},"pricing":{"type":"price_details","price_details":{"price":"price_fixture"}},"currency":"eur","discount_amounts":[],"pretax_credit_amounts":[],"amount":2900,"quantity":1,"period":{"start":START,"end":START+30*86400}}),status_transitions={"paid_at":NOW}),
     ("subscriptions","sub_fixture"):exact("subscription","sub_fixture",metadata={"systemeio_sid":"13"},status="active",customer="cus_fixture",items=collection({"id":"si_fixture","quantity":1,"price":exact("price","price_fixture",metadata={"sio-price-plan-id":"3309682"},currency="eur",tax_behavior="exclusive",unit_amount=2900,recurring={"interval":"month","interval_count":1,"usage_type":"licensed"})})),
     ("invoice_payments","in_fixture"):collection(exact("invoice_payment","inpay_fixture",invoice="in_fixture",status="paid",currency="eur",amount_paid=3480,payment={"type":"payment_intent","payment_intent":"pi_fixture"})),
     ("payment_intents","pi_fixture"):exact("payment_intent","pi_fixture",status="succeeded",currency="eur",customer="cus_fixture",amount=3480,amount_received=3480,latest_charge="ch_fixture"),
     ("charges","ch_fixture"):exact("charge","ch_fixture",status="succeeded",paid=True,captured=True,refunded=False,disputed=False,dispute=None,payment_intent="pi_fixture",customer="cus_fixture",currency="eur",amount=3480,amount_captured=3480,amount_refunded=0)}


def run(g=None,p=None,event=None):
    g=graph() if g is None else g; p=pair() if p is None else p
    return reconcile_stripe(p,*signed(EVENT if event is None else event),secret=SECRET,
        read=lambda resource,identity:copy.deepcopy(g[(resource,identity)]),account="acct_fixture",live=False,
        allowed_prices={"price_fixture":3309682},now=NOW)


class NativeProofTests(unittest.TestCase):
    def test_exact_native_pair(self):
        p=pair(); self.assertEqual((p.price,p.sid,p.net,p.tax,p.total),(3309682,13,2900,580,3480))
    def test_valid_graph_review_only(self):
        result=run(); self.assertEqual(result["status"],"review"); self.assertEqual(result["payment"],"stripe_confirmed"); self.assertFalse(result["apply_now"]); self.assertFalse(result["quota_write_allowed"]); self.assertEqual(result["rights"],"disabled")
        self.assertNotIn("fixture",json.dumps(result))
    def test_renewal_review_only(self):
        g=graph();g[("invoices","in_fixture")]["billing_reason"]="subscription_cycle"; self.assertEqual(run(g)["cycle"],"subscription_cycle");self.assertFalse(run(g)["apply_now"])
    def test_invalid_sio_signature(self):
        raw,h=sio(SALE,"SALE_NEW","LGD_SIO_NATIVE_SECRET_SALE");h["x-webhook-signature"]="0"*64
        with self.assertRaises(HTTPException):verify_sio_pair(raw,h,*sio(PAY,"SUBSCRIPTION_PAYMENT_SUCCESSFUL","LGD_SIO_NATIVE_SECRET_PAYMENT"),environ=ENV)
    def test_wrong_event_secret(self):
        with self.assertRaises(HTTPException):verify_sio_pair(*sio(SALE,"SALE_NEW","LGD_SIO_NATIVE_SECRET_PAYMENT"),*sio(PAY,"SUBSCRIPTION_PAYMENT_SUCCESSFUL","LGD_SIO_NATIVE_SECRET_PAYMENT"),environ=ENV)
    def test_sio_mutation_guards(self):
        cases=[("sale","funnelStep","id",99),("sale","funnelStep","type","sales_page"),("sale","customer","id",44),
               ("sale","customer","email","other@example.invalid"),("sale","pricePlan","id",999),
               ("sale","pricePlan","amount",100),("pay","payment","id",False),("pay","payment","paidAt","yesterday")]
        for which,root,key,value in cases:
            with self.subTest(case=(which,root,key)):
                s,p=copy.deepcopy(SALE),copy.deepcopy(PAY);(s if which=="sale" else p)[root][key]=value
                with self.assertRaises(Review):pair(s,p)
    def test_wrong_order_and_multiple_items(self):
        p=copy.deepcopy(PAY); p["items"][0]["orderItemId"]=99
        with self.assertRaises(Review):pair(SALE,p)
        p=copy.deepcopy(PAY);p["items"].append(copy.deepcopy(p["items"][0]))
        with self.assertRaises(Review):pair(SALE,p)
    def test_tax_and_discount(self):
        for key,value in (("tax",0),("net",100),("total",True),("currency","USD")):
            p=copy.deepcopy(PAY);p["payment"]["amount"][key]=value
            with self.subTest(key=key),self.assertRaises(Review):pair(SALE,p)
    def test_paypal_not_disguised_as_stripe(self):
        s,p=copy.deepcopy(SALE),copy.deepcopy(PAY);s["customer"]["paymentProcessor"]=p["customer"]["paymentProcessor"]="paypal"
        with self.assertRaisesRegex(Review,"paypal_separate_proof_required"):run(p=pair(s,p))
    def test_stripe_bad_signature_and_time(self):
        raw,h=signed();
        for body,sig in ((raw+b" ",h),(raw,"t=%d,v1=%s"%(NOW,"0"*64)),signed(stamp=NOW-301),signed(stamp=NOW+301)):
            with self.subTest(sig=sig[:15]),self.assertRaises(Review):stripe_event(body,sig,SECRET,now=NOW,live=False)
    def test_stripe_mode(self):
        e=copy.deepcopy(EVENT);e["livemode"]=True
        with self.assertRaises(Review):run(event=e)
    def test_stripe_wrong_account(self):
        g=graph();g[("account",None)]["id"]="acct_foreign"
        with self.assertRaises(Review):run(g)
    def test_stripe_retrieved_event_mismatch(self):
        g=graph();g[("events","evt_fixture")]["type"]="invoice.payment_failed"
        with self.assertRaises(Review):run(g)
    def test_stripe_sid_and_snapshot(self):
        g=graph();g[("subscriptions","sub_fixture")]["metadata"]["systemeio_sid"]="99"
        with self.assertRaises(Review):run(g)
        g=graph();g[("invoices","in_fixture")]["parent"]["subscription_details"]["metadata"]={}
        with self.assertRaises(Review):run(g)
    def test_stripe_wrong_price(self):
        g=graph();g[("subscriptions","sub_fixture")]["items"]["data"][0]["price"]["id"]="price_other"
        with self.assertRaises(Review):run(g)
    def test_stripe_wrong_metadata(self):
        g=graph();g[("subscriptions","sub_fixture")]["items"]["data"][0]["price"]["metadata"]={}
        with self.assertRaises(Review):run(g)
    def test_stripe_payment_graph_guards(self):
        cases=[(("invoices","in_fixture"),"amount_paid",2900),(("invoices","in_fixture"),"customer_email","other@example.invalid"),
               (("invoices","in_fixture"),"status","open"),(("subscriptions","sub_fixture"),"status","canceled"),
               (("payment_intents","pi_fixture"),"amount_received",0),(("payment_intents","pi_fixture"),"status","processing"),
               (("charges","ch_fixture"),"refunded",True),(("charges","ch_fixture"),"disputed",True),
               (("charges","ch_fixture"),"amount_refunded",1),(("charges","ch_fixture"),"livemode",True)]
        for path,key,v in cases:
            with self.subTest(path=path,key=key):
                g=graph();g[path][key]=v
                with self.assertRaises(Review):run(g)
    def test_out_of_band(self):
        g=graph();g[("invoice_payments","in_fixture")]["data"][0]["payment"]={"type":"payment_record"}
        with self.assertRaises(Review):run(g)
    def test_multiple_payments(self):
        g=graph();g[("invoice_payments","in_fixture")]["has_more"]=True
        with self.assertRaises(Review):run(g)
    def test_proration(self):
        g=graph();g[("invoices","in_fixture")]["lines"]["data"][0]["parent"]["subscription_item_details"]["proration"]=True
        with self.assertRaises(Review):run(g)
    def test_orchestrator_disabled_by_default(self):
        with self.assertRaisesRegex(Review,"disabled"):
            verify_native_proofs(sale_raw=b"",sale_headers={},payment_raw=b"",payment_headers={},stripe_raw=b"",stripe_signature="",environ={})
    def test_transport_refuses_live_key_in_test_and_arbitrary_get(self):
        with self.assertRaises(Review):StripeRead(key="rk_live_"+"x"*40,live=False)
        client=StripeRead(key="rk_test_"+"x"*40,live=False)
        with self.assertRaises(Review):client.get("customers","cus_fixture")
        with self.assertRaises(Review):client.get("events","evt_fixture/../../account")
        self.assertEqual(client.calls,0)

if __name__ == "__main__":unittest.main()
