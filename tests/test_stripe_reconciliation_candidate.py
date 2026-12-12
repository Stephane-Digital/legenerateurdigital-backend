"""All provider objects here are synthetic fixtures, not a native SIO capture."""
import unittest
from scripts.preprod.stripe_reconciliation_candidate import validate_candidate, Review

START=1799755200
END=1802433600


def fixture(tax=0):
    n=6700
    t=n+tax
    taxes=[{"amount":tax,"tax_behavior":"exclusive"}] if tax else []
    sid={"systemeio_sid":"123"}
    common={"livemode":False,"currency":"eur","customer":"cus_fixture"}
    return dict(
      sio=dict(source="synthetic_fixture",account="sio_fixture",livemode=False,payment_id=4,
               subscription_id=123,order_item_id=3,price_plan_id=3309684,charge_id="ch_fixture",
               net=n,tax=tax,total=t,currency="eur",paid_at=START),
      expected_stripe_account="acct_fixture",fetched_stripe_account="acct_fixture",
      expected_price="price_fixture",now=START+86400,
      charge=dict(common,object="charge",id="ch_fixture",payment_intent="pi_fixture",
                  paid=True,captured=True,refunded=False,disputed=False,dispute=None,status="succeeded",
                  amount=t,amount_captured=t,amount_refunded=0),
      intent=dict(common,object="payment_intent",id="pi_fixture",latest_charge="ch_fixture",
                  status="succeeded",amount=t,amount_received=t),
      invoice_payments=dict(has_more=False,data=[dict(livemode=False,object="invoice_payment",
                id="inpay_fixture",invoice="in_fixture",status="paid",amount_paid=t,currency="eur",
                payment=dict(type="payment_intent",payment_intent="pi_fixture"))]),
      subscription=dict(livemode=False,object="subscription",id="sub_fixture",customer="cus_fixture",
                status="active",metadata=dict(sid),items=dict(has_more=False,data=[
                  dict(id="si_fixture",quantity=1,price=dict(id="price_fixture",currency="eur",
                  unit_amount=n,tax_behavior="exclusive",recurring=dict(interval="month",interval_count=1,
                  usage_type="licensed")))])),
      invoice=dict(common,object="invoice",id="in_fixture",status="paid",billing_reason="subscription_cycle",
             amount_paid=t,amount_due=t,total=t,total_excluding_tax=n,subtotal=n,subtotal_excluding_tax=n,
             amount_remaining=0,pre_payment_credit_notes_amount=0,post_payment_credit_notes_amount=0,
             starting_balance=0,ending_balance=0,total_taxes=taxes,status_transitions=dict(paid_at=START),
             parent=dict(type="subscription_details",subscription_details=dict(subscription="sub_fixture",metadata=dict(sid))),
             lines=dict(has_more=False,data=[dict(id="il_fixture",amount=n,currency="eur",quantity=1,
                period=dict(start=START,end=END),discount_amounts=[],pretax_credit_amounts=[],taxes=taxes,
                parent=dict(type="subscription_item_details",subscription_item_details=dict(
                  subscription="sub_fixture",subscription_item="si_fixture",proration=False)),
                pricing=dict(type="price_details",price_details=dict(price="price_fixture")))])))


class StripeCandidateTests(unittest.TestCase):
    def test_nominal_and_tax(self):
        for tax in (0,1340):
            with self.subTest(tax=tax):
                result=validate_candidate(**fixture(tax))
                self.assertEqual((result.net,result.tax,result.total),(6700,tax,6700+tax))
                self.assertEqual((result.start,result.end),(START,END))

    def test_missing_source_and_cross_account(self):
        for key,value in (("source","provider"),("charge_id","pi_fixture"),("livemode",True)):
            f=fixture()
            f["sio"][key]=value
            with self.subTest(key=key),self.assertRaises(Review):
                validate_candidate(**f)
        f=fixture()
        f["fetched_stripe_account"]="acct_other"
        with self.assertRaises(Review):
            validate_candidate(**f)

    def test_payment_and_metadata_conflicts(self):
        for record,key,value in (
            ("charge","id","ch_other"),("charge","amount_refunded",1),("charge","disputed",True),
            ("charge","captured",False),("intent","latest_charge","ch_other"),
            ("intent","amount_received",6600),("invoice","amount_remaining",1),
            ("invoice","post_payment_credit_notes_amount",1),("invoice","livemode",True),
            ("invoice","status","open"),("invoice","customer","cus_other"),
            ("subscription","metadata",{}),("subscription","metadata",{"systemeio_sid":"124"}),
            ("subscription","status","canceled"),("sio","price_plan_id",3114411),
            ("sio","tax",True),("sio","currency","usd"),("sio","total",6600)):
            f=fixture()
            f[record][key]=value
            with self.subTest(record=record,key=key),self.assertRaises(Review):
                validate_candidate(**f)

    def test_no_partial_or_ambiguous_payments(self):
        for collection in ("invoice_payments","lines","items"):
            f=fixture()
            target=f[collection] if collection=="invoice_payments" else f["invoice"]["lines"] if collection=="lines" else f["subscription"]["items"]
            target["has_more"]=True
            with self.subTest(collection=collection),self.assertRaises(Review):
                validate_candidate(**f)
            target["has_more"]=False
            target["data"].append(target["data"][0])
            with self.assertRaises(Review):
                validate_candidate(**f)

    def test_invoice_line_and_period(self):
        for key,value in (("quantity",2),("discount_amounts",[{"amount":1}]),
                          ("period",{"start":START,"end":START}),("taxes",[{"amount":0,"tax_behavior":"inclusive"}])):
            f=fixture()
            f["invoice"]["lines"]["data"][0][key]=value
            with self.subTest(key=key),self.assertRaises(Review):
                validate_candidate(**f)
        f=fixture()
        f["invoice"]["lines"]["data"][0]["parent"]["subscription_item_details"]["proration"]=True
        with self.assertRaises(Review):
            validate_candidate(**f)
        f=fixture()
        f["now"]=END
        with self.assertRaises(Review):
            validate_candidate(**f)

    def test_tax_different_from_provider(self):
        f=fixture(1340)
        f["invoice"]["total_taxes"]=[]
        with self.assertRaises(Review):
            validate_candidate(**f)


if __name__=="__main__":
    unittest.main()
