import unittest
from unittest.mock import Mock
from scripts.preprod.stripe_charge_reader import trace_charge
from scripts.preprod.stripe_reconciliation_candidate import Review
from test_stripe_reconciliation_candidate import fixture


def setup():
    f=fixture()
    responses={
        "/v1/account":{"object":"account","id":"acct_fixture"},
        "/v1/charges/ch_fixture":f["charge"],
        "/v1/payment_intents/pi_fixture":f["intent"],
        "/v1/invoices/in_fixture":f["invoice"],
        "/v1/subscriptions/sub_fixture":f["subscription"],
    }
    def get(path,query):
        if path=="/v1/invoice_payments":
            return f["invoice_payments"]
        return responses[path]
    return f,responses,Mock(side_effect=get)


class StripeChargeReaderTests(unittest.TestCase):
    def test_exact_reverse_lookup_and_full_invoice_check(self):
        f,_,get=setup()
        result=trace_charge(get,account="acct_fixture",charge_id="ch_fixture",sio_subscription_id=123)
        self.assertEqual((result.invoice,result.total,result.sid_check),("in_fixture",6700,"candidate_match"))
        self.assertEqual(get.call_count,7)
        get.assert_any_call("/v1/invoice_payments",{"payment":{"type":"payment_intent","payment_intent":"pi_fixture"},"limit":10})
        get.assert_any_call("/v1/invoice_payments",{"invoice":"in_fixture","limit":10})
        self.assertFalse(hasattr(result,"authorized"))

    def test_missing_and_conflicting_metadata_not_certified(self):
        for meta,expected in (({},"missing"),({"systemeio_sid":"999"},"conflict")):
            f,_,get=setup()
            f["subscription"]["metadata"]=meta
            self.assertEqual(trace_charge(get,account="acct_fixture",charge_id="ch_fixture",
                                         sio_subscription_id=123).sid_check,expected)

    def test_wrong_account_before_payment_read(self):
        _,r,get=setup()
        r["/v1/account"]["id"]="acct_other"
        with self.assertRaises(Review):
            trace_charge(get,account="acct_fixture",charge_id="ch_fixture")
        self.assertEqual(get.call_count,1)

    def test_unsafe_reference_no_call(self):
        _,_,get=setup()
        with self.assertRaises(Review):
            trace_charge(get,account="acct_fixture",charge_id="ch_x/../../account")
        get.assert_not_called()

    def test_live_and_conflicting_or_incomplete_responses(self):
        for record,key,value in (("charge","livemode",True),("charge","amount_refunded",1),
             ("intent","latest_charge","ch_other"),("invoice_payments","has_more",True),
             ("invoice","amount_remaining",1),("invoice","status","open")):
            f,_,get=setup()
            f[record][key]=value
            with self.subTest(record=record,key=key),self.assertRaises(Review):
                trace_charge(get,account="acct_fixture",charge_id="ch_fixture")

    def test_recheck_invoice_without_filter(self):
        f,_,get=setup()
        original=get.side_effect
        def second(path,query):
            if path=="/v1/invoice_payments" and "invoice" in query:
                return {"has_more":False,"data":[f["invoice_payments"]["data"][0]]*2}
            return original(path,query)
        get.side_effect=second
        with self.assertRaises(Review):
            trace_charge(get,account="acct_fixture",charge_id="ch_fixture")
