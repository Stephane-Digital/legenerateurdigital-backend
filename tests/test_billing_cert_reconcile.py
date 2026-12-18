"""B9.3 synthetic proof only. No actual provider calls or database."""
import copy
import sys
from types import ModuleType
from contextlib import contextmanager
from datetime import datetime, timezone
import unittest
from unittest.mock import patch, MagicMock

from billing_cert_reconcile.reader import load, selected, read_receipt
from billing_cert_reconcile.stripe_reader import ACCOUNT, Review, StripeRead, trace
from billing_cert_reconcile.__main__ import run

RUN="a"*32
CHARGE="ch_fixture"
PRICE="price_fixture"
START=1767225600
END=1769904000
PAID=START+10


def env():
    return dict(APP_ENV="preproduction", RENDER_SERVICE_NAME="lgd-billing-reconciliation-test",
                RENDER_GIT_BRANCH="test/sb3-b9-3-reconciliation",
                RENDER_GIT_REPO_SLUG="Stephane-Digital/legenerateurdigital-backend",
                LGD_B93_MODE="inspect",LGD_B93_RUN_ID=RUN,LGD_B93_CONTACT_ID="900004",
                LGD_B93_PLAN_ID="900003",LGD_B93_PAYMENT_ID="900011",LGD_B93_CHARGE_ID=CHARGE,
                LGD_B93_PRICE_ID=PRICE,LGD_B93_DB_HOST="dpg-fixturetest123-a",
                LGD_B93_DB_URL="postgresql://lgd_billing_cert_read:"+"p"*32+"@dpg-fixturetest123-a/lgd_billing_certification_test",
                LGD_B93_STRIPE_KEY="rk_"+"test_"+"x"*32, LGD_B93_STRIPE_ACCOUNT=ACCOUNT)


def records():
    def row(kind,id_,**fields):
        return dict(object=kind,id=id_,livemode=False,**fields)
    def collection(data):
        return dict(object="list",has_more=False,data=[data])
    charge=row("charge",CHARGE,payment_intent="pi_fixture",status="succeeded",paid=True,
               captured=True,refunded=False,disputed=False,dispute=None,currency="eur",amount=100,
               amount_refunded=0,amount_captured=100,customer="cus_fixture")
    intent=row("payment_intent","pi_fixture",latest_charge=CHARGE,status="succeeded",amount=100,
               amount_received=100,currency="eur",customer="cus_fixture")
    pay=row("invoice_payment","inpay_fixture",invoice="in_fixture",status="paid",currency="eur",
            amount_paid=100,payment={"type":"payment_intent","payment_intent":"pi_fixture"})
    line=dict(parent={"type":"subscription_item_details","subscription_item_details":
                     {"proration":False,"subscription":"sub_fixture","subscription_item":"si_fixture"}},
              pricing={"type":"price_details","price_details":{"price":PRICE}},currency="eur",quantity=1,
              amount=100,discount_amounts=[],pretax_credit_amounts=[],taxes=[],period={"start":START,"end":END})
    invoice=row("invoice","in_fixture",status="paid",currency="eur",customer="cus_fixture",
                billing_reason="subscription_cycle",amount_paid=100,amount_due=100,total=100,
                total_excluding_tax=100,subtotal=100,subtotal_excluding_tax=100,amount_remaining=0,
                starting_balance=0,ending_balance=0,pre_payment_credit_notes_amount=0,post_payment_credit_notes_amount=0,total_taxes=[],
                parent={"type":"subscription_details","subscription_details":{"subscription":"sub_fixture",
                        "metadata":{"systemeio_sid":"900008"}}},lines=collection(line),status_transitions={"paid_at":PAID})
    price=row("price",PRICE,currency="eur",tax_behavior="exclusive",unit_amount=100,
              recurring={"interval":"month","interval_count":1,"usage_type":"licensed"})
    sub=row("subscription","sub_fixture",status="active",customer="cus_fixture",
            metadata={"systemeio_sid":"900008"},items=collection(dict(id="si_fixture",quantity=1,price=price)))
    return {"/v1/account":dict(object="account",id=ACCOUNT),"/v1/charges/"+CHARGE:charge,
            "/v1/payment_intents/pi_fixture":intent,"/v1/invoice_payments":collection(pay),
            "/v1/invoices/in_fixture":invoice,"/v1/subscriptions/sub_fixture":sub}


def inspect(d):
    return trace(lambda path,q:copy.deepcopy(d[path]),charge_id=CHARGE,expected_price=PRICE,sio_subscription=900008)


def rows():
    shared=dict(run_id=RUN,contact_id=900004,price_plan_id=900003,customer_id=900005,
                order_id=900006,order_item_id=900007)
    return [dict(kind="sale",**shared),dict(kind="payment",payment_id=900011,subscription_id=900008,
            paid_at=datetime.fromtimestamp(PAID,timezone.utc),amount_net=100,amount_tax=0,amount_total=100,**shared)]


@contextmanager
def mock_database():
    driver=ModuleType("psycopg2")
    driver.connect=MagicMock()
    extras=ModuleType("psycopg2.extras")
    extras.RealDictCursor=object()
    with patch.dict(sys.modules, {"psycopg2":driver,"psycopg2.extras":extras}):
        yield driver.connect


class ReconcileTests(unittest.TestCase):
    def test_candidate_never_certifies_link_or_rights(self):
        r=inspect(records())
        self.assertEqual((r["stripe"],r["metadata"],r["link"],r["decision"],r["rights"]),
                         ("candidate_consistent","candidate_match","unverified","review","disabled"))

    def test_missing_metadata_not_authority(self):
        d=records();d["/v1/subscriptions/sub_fixture"]["metadata"]={}
        self.assertEqual(inspect(d)["metadata"],"missing")
        self.assertEqual(inspect(d)["link"],"unverified")

    def test_stripe_bad_objects_and_states(self):
        for path,key,value in [("/v1/account","id","acct_other"),
             ("/v1/charges/"+CHARGE,"livemode",True),("/v1/charges/"+CHARGE,"amount",6700),
             ("/v1/charges/"+CHARGE,"refunded",True),("/v1/charges/"+CHARGE,"disputed",True),
             ("/v1/payment_intents/pi_fixture","latest_charge","ch_other"),
             ("/v1/invoice_payments","has_more",True),("/v1/invoices/in_fixture","total_taxes",[{}]),
             ("/v1/invoices/in_fixture","amount_remaining",1),
             ("/v1/subscriptions/sub_fixture","metadata",{"systemeio_sid":"1"}),
             ("/v1/subscriptions/sub_fixture","customer","cus_other"),
             ("/v1/subscriptions/sub_fixture","status","canceled")]:
            with self.subTest(path=path,key=key):
                d=records();d[path][key]=value
                with self.assertRaises(Review): inspect(d)

    def test_wrong_price_and_proration(self):
        for field in ("price","proration"):
            d=records()
            if field=="price":
                d["/v1/subscriptions/sub_fixture"]["items"]["data"][0]["price"]["id"]="price_other"
            else:
                d["/v1/invoices/in_fixture"]["lines"]["data"][0]["parent"]["subscription_item_details"]["proration"]=True
            with self.assertRaises(Review): inspect(d)

    def test_config_fail_closed(self):
        self.assertEqual(load(env()).plan,900003)
        for key,value in [("APP_ENV","production"),("LGD_B93_MODE","off"),
                           ("LGD_B93_PLAN_ID","3309682"),("LGD_B93_STRIPE_ACCOUNT","acct_other"),
                           ("LGD_B93_STRIPE_KEY","rk_"+"live_"+"x"*32),
                           ("DATABASE_URL","production"),("OPENAI_API_KEY","fake"),
                           ("LGD_B9_SECRET_SALE","fake"),("LGD_B93_DB_HOST","prod.example"),
                           ("RENDER_GIT_BRANCH","main")]:
            with self.subTest(key=key):
                e=env();e[key]=value
                with self.assertRaises(Review): load(e)

    def test_receipt_cross_scope_cancel_and_amount(self):
        s=load(env())
        self.assertEqual(selected(s,rows())["payment_id"],900011)
        for k,v in [("run_id","b"*32),("price_plan_id",3309682),("contact_id",1),
                    ("amount_total",6700),("order_id",123)]:
            data=rows();data[1][k]=v
            with self.assertRaises(Review): selected(s,data)
        data=rows();data.append(dict(data[0],kind="cancel"))
        with self.assertRaises(Review): selected(s,data)

    def test_no_provider_lookup_without_receipt(self):
        def fail(s):
            raise Review("receipt_scope")
        with patch("billing_cert_reconcile.__main__.StripeRead", side_effect=AssertionError("network")):
            with self.assertRaises(Review): run(load(env()),reader=fail,
                                                transport=lambda _:self.fail("network"))

    def test_run_diagnostic_masks_identifiers(self):
        d=records()
        class Fake:
            def __init__(self,key): pass
            def get(self,path,q): return copy.deepcopy(d[path])
        r=run(load(env()),reader=lambda s:selected(s,rows()),transport=Fake)
        self.assertEqual(r,dict(stripe="candidate_consistent",metadata="candidate_match",
                                link="unverified",decision="review",rights="disabled"))

    def test_timestamp_mismatch(self):
        d=records()
        class Fake:
            def __init__(self,key): pass
            def get(self,path,q): return copy.deepcopy(d[path])
        data=rows();data[1]["paid_at"]=datetime.fromtimestamp(PAID+1000,timezone.utc)
        with self.assertRaises(Review): run(load(env()),reader=lambda s:selected(s,data),transport=Fake)

    def test_database_readonly_identity_and_query(self):
        s=load(env())
        with mock_database() as connect:
            conn=connect.return_value
            cur=MagicMock()
            rowscur=MagicMock()
            conn.cursor.side_effect=[cur,rowscur]
            guard=cur.__enter__.return_value
            guard.fetchone.side_effect=[
                ("lgd_billing_certification_test","lgd_billing_cert_read","lgd_billing_cert_read",180007,"on",5432,True),
                (False,)*10+(True,True,False,False)]
            guard.fetchall.side_effect=[
                [("lgd_b9_capture","manifest","r"),("lgd_b9_capture","receipts","r")],
                [("sb3-b9-2-v1",)]]
            rowscur.__enter__.return_value.fetchall.return_value=rows()
            self.assertEqual(read_receipt(s)["payment_id"],900011)
            conn.set_session.assert_called_once_with(readonly=True,isolation_level="REPEATABLE READ")
            self.assertEqual(connect.call_args.kwargs["sslmode"],"verify-full")
            self.assertEqual(connect.call_args.kwargs["user"],"lgd_billing_cert_read")
            for cursor in (guard,rowscur.__enter__.return_value):
                for call in cursor.execute.call_args_list:
                    self.assertTrue(call.args[0].strip().startswith("SELECT"))
            conn.close.assert_called_once()

    def test_database_rejects_wrong_identity_before_receipt_query(self):
        with mock_database() as connect:
            conn=connect.return_value
            guard=conn.cursor.return_value.__enter__.return_value
            guard.fetchone.return_value=("lgd_production","lgd_billing_cert_read","lgd_billing_cert_read",180007,"on",5432,True)
            with self.assertRaises(Review):read_receipt(load(env()))
            self.assertEqual(conn.cursor.call_count,1)
            self.assertEqual(guard.execute.call_count,1)
            conn.close.assert_called_once()

    def test_http_allowlist_get_no_redirect(self):
        reader=StripeRead(env()["LGD_B93_STRIPE_KEY"])
        with patch("billing_cert_reconcile.stripe_reader.http.client.HTTPSConnection") as factory:
            for path,q in [("https://example.invalid",{}),("/v1/refunds",{}),("/v1/charges/ch_fixture/../x",{}),
                           ("/v1/account",{"expand":"anything"}),("/v1/invoice_payments",{"limit":100})]:
                with self.assertRaises(Review):reader.get(path,q)
            factory.assert_not_called()
            conn=factory.return_value
            response=conn.getresponse.return_value
            response.status=302
            with self.assertRaises(Review):reader.get("/v1/account",{})
            self.assertEqual(conn.request.call_args.args[:2],("GET","/v1/account"))
            self.assertEqual(factory.call_args.args[:2],("api.stripe.com",443))
            conn.close.assert_called_once()

    def test_response_cap_and_budget(self):
        reader=StripeRead(env()["LGD_B93_STRIPE_KEY"])
        with patch("billing_cert_reconcile.stripe_reader.http.client.HTTPSConnection") as factory:
            response=factory.return_value.getresponse.return_value
            response.status=200;response.getheader.return_value="application/json"
            response.read.return_value=b'{"object":"account"}'
            for _ in range(8):
                self.assertEqual(reader.get("/v1/account",{})["object"],"account")
            with self.assertRaises(Review):reader.get("/v1/account",{})
            self.assertEqual(factory.call_count,8)


if __name__=="__main__":
    unittest.main()
