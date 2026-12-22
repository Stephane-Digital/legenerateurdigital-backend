"""Targeted native authority acceptance, exact disposable PG18.7 only.
Build the backend candidate's Dockerfile and use the same isolated namespace
and fixture environment as final_prod_1_bis_pg.py. Never point at a real DB.
No external provider calls; signatures and IDs below are local fixtures.
"""
import os
import sys
import json
import hmac
import hashlib
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch
import unittest
import final_prod_1_bis_pg as base  # existing strict DSN/DB/PG version guard
from services.commercial_event_guard import decode
from services import native_commercial_contract as contract, native_commercial_lifecycle as lifecycle
from fastapi.testclient import TestClient

NOW=datetime.now(timezone.utc)
SECRETS={"sale":"sale-fixture-"+"s"*32,"payment":"payment-fixture-"+"p"*32,"cancel":"cancel-fixture-"+"c"*32,"trial":"trial-fixture-"+"t"*32}
STRIPE_SECRET="whsec_fixture_"+"x"*32
EVENTS={"sale":"SALE_NEW","payment":"SUBSCRIPTION_PAYMENT_SUCCESSFUL","cancel":"SALE_CANCELED"}
NEW={"lgd_sio_native_orders","lgd_sio_native_payments","lgd_native_stripe_observations"}

def configure():
    os.environ.update({"LGD_SIO_NATIVE_COMMERCIAL_ENABLED":"1","LGD_SIO_SALE_STEP_ID":"22927242",
      "SYSTEMEIO_PRICEPLAN_ESSENTIEL_IDS":"3309682","SYSTEMEIO_PRICEPLAN_PRO_IDS":"3309684","SYSTEMEIO_PRICEPLAN_ULTIME_IDS":"3309687",
      "LGD_SIO_COMMERCIAL_NOT_BEFORE":(NOW-timedelta(days=90)).isoformat(),"LGD_NATIVE_PROOF_ENABLED":"1","LGD_NATIVE_PROOF_MODE":"test",
      "LGD_NATIVE_PROOF_STRIPE_ACCOUNT":"acct_fixture","LGD_NATIVE_PROOF_STRIPE_WEBHOOK_SECRET":STRIPE_SECRET,
      "LGD_NATIVE_PROOF_STRIPE_PRICE_MAP":json.dumps({"price_fixture":3309682,"price_fixture_pro":3309684,"price_fixture_ultime":3309687})})
    for k,v in SECRETS.items():os.environ["LGD_SIO_NATIVE_SECRET_"+k.upper()]=v


def setup():
    # The parent setup validates unchanged historic rows/columns/constraints.
    os.environ["LGD_SIO_NATIVE_COMMERCIAL_ENABLED"]="0"
    base.setup_schema()
    snapshot=base.snapshots()
    raw=base.engine.raw_connection()
    try:
        raw.rollback();raw.driver_connection.autocommit=True
        with raw.cursor() as cur:cur.execute(Path('/app/migrations/sql/2026_12_22_native_commercial_lifecycle.sql').read_text(encoding='utf-8'))
    finally:
        raw.driver_connection.autocommit=False;raw.close()
    after=base.snapshots(set(snapshot)-{"__sequences__"})
    if after!=snapshot or not NEW<=base.tables():raise RuntimeError('Migration native a modifie des donnees historiques.')
    print('Migration native : trois tables additives, empreintes historiques intactes.',flush=True)


def fixture(email, *, processor="stripe", price=3309682, created=NOW):
    n=(uuid4().int % 10**12)+10000000
    amount=contract.CATALOG[price][1]
    customer={"id":n+1,"contactId":n+2,"email":email,"paymentProcessor":processor}
    terms={"id":price,"amount":amount,"currency":"EUR","type":"subscription","recurringOptions":{"trialPeriod":0,"interval":"month","intervalCount":1,"limitOfPayments":None}}
    s={"customer":customer,"funnelStep":{"id":22927242,"type":"offer-form","funnel":{"id":6294704}},"order":{"id":n+3,"createdAt":created.isoformat()},"orderItem":{"id":n+4,"createdAt":created.isoformat()},"pricePlan":terms}
    p={"customer":dict(customer),"subscriptionId":n+5,"items":[{"orderId":n+3,"orderItemId":n+4,"pricePlan":terms}],"payment":{"id":n+6,"paidAt":created.isoformat(),"amount":{"net":amount,"tax":0,"total":amount,"currency":"EUR"}}}
    return s,p


def notify(client,kind,payload,path="/webhooks/systemeio",bad=False):
    raw=json.dumps(payload,separators=(',',':')).encode();_,canonical=decode(raw)
    sig=hmac.new(SECRETS[kind].encode(),canonical,hashlib.sha256).hexdigest()
    return client.post(path,content=raw,headers={"Content-Type":"application/json","X-Webhook-Event":EVENTS[kind],"X-Webhook-Schema-Version":"1","X-Webhook-Message-Id":"fixture-"+uuid4().hex,"X-Webhook-Signature":"0"*64 if bad else sig})


def pending_count(email):return base.scalar('SELECT count(*) FROM activation_tokens WHERE email=:email',email=email)

class Clock(datetime):
    anchor=NOW
    @classmethod
    def now(cls,tz=None):return cls.anchor if tz is not None else cls.anchor.replace(tzinfo=None)

class Native(base.BaseTest):
    def setUp(self):
        super().setUp()
        p=patch.object(base.webhook,'send_activation_email_safely',side_effect=base.fixture_mail)
        self.mail=p.start();self.addCleanup(p.stop)
    def native(self,kind,payload,**kw):return self.ok(notify(self.client,kind,payload,**kw))
    def test_01_sale_without_payment_then_paid_replay_and_cancel(self):
        e=base.new_email();s,p=fixture(e)
        self.assertEqual(self.native('sale',s)['status'],'review');self.assertEqual(pending_count(e),0)
        self.assertEqual(self.native('payment',p)['status'],'paid_pending');self.assertEqual(pending_count(e),1)
        self.assertEqual(self.native('payment',p,path='/systeme-webhooks/events')['status'],'ignored');self.assertEqual(pending_count(e),1)
        self.assertEqual(self.mail.call_count,1)
        uid,h=self.activate(e,'paid');base.profile(uid)
        self.ok(self.call('POST','/ai-quota/consume?amount=321',h));before=base.snapshots({'coach_profiles','content_history','business_assets','business_document_memory'},include_sequences=False)
        self.assertEqual(self.native('cancel',s)['status'],'canceled');self.assertEqual(base.status(self.client,h)['monthly_used'],321);self.assertEqual(base.status(self.client,h)['available'],0)
        self.assertEqual(base.snapshots(set(before),include_sequences=False),before)
    def test_02_paypal_payment_before_sale(self):
        e=base.new_email();s,p=fixture(e,processor='paypal')
        self.assertEqual(self.native('payment',p)['status'],'review');self.assertEqual(pending_count(e),0)
        self.assertEqual(self.native('sale',s)['status'],'paid_pending');self.assertEqual(pending_count(e),1)
        self.assertEqual(self.native('sale',s)['status'],'review');self.assertEqual(self.mail.call_count,1)
    def test_03_cancel_before_sale_is_terminal(self):
        e=base.new_email();s,p=fixture(e)
        self.assertEqual(self.native('cancel',s)['status'],'ignored');self.assertEqual(self.native('sale',s)['status'],'ignored')
        self.assertEqual(self.native('payment',p)['status'],'ignored');self.assertEqual(pending_count(e),0)
    def test_04_mismatched_identity_no_grant(self):
        e=base.new_email();s,p=fixture(e);self.native('sale',s)
        p['customer']['email']=base.new_email();self.assertEqual(self.native('payment',p)['status'],'review');self.assertEqual(pending_count(e),0)
        p['customer']['email']=e;self.assertEqual(notify(self.client,'payment',p).status_code,409);self.assertEqual(pending_count(e),0)
    def test_05_renewal_once_daily_and_business_preserved(self):
        uid,e,h=base.seed('essentiel');base.profile(uid)
        other,_,_=base.seed('pro');base.profile(other);other_before=base.user_state(other)
        y,m=divmod(NOW.year*12+NOW.month-2,12);m+=1
        anchor=NOW.replace(year=y,month=m,day=min(NOW.day,monthrange(y,m)[1]))
        s,p=fixture(e,created=anchor);Clock.anchor=anchor
        with patch.object(contract,'datetime',Clock),patch.object(lifecycle,'datetime',Clock):
            self.native('sale',s);self.assertEqual(self.native('payment',p)['status'],'success_existing_user')
        self.ok(self.call('POST','/ai-quota/consume?amount=1234',h));before=base.status(self.client,h)
        business=base.snapshots({'coach_profiles','content_history','business_assets','business_document_memory'},include_sequences=False)
        p['payment']['id']+=1;p['payment']['paidAt']=NOW.isoformat()
        self.assertEqual(self.native('payment',p)['status'],'renewal_applied')
        after=base.status(self.client,h);self.assertEqual(after['monthly_used'],0);self.assertEqual(after['daily_used'],before['daily_used'])
        self.assertEqual(base.scalar('SELECT prior_global_used FROM lgd_sio_native_payments WHERE payment_id=:id',id=p['payment']['id']),1234)
        self.ok(self.call('POST','/ai-quota/consume?amount=111',h));self.assertEqual(self.native('payment',p)['status'],'ignored')
        p['payment']['id']+=1;self.assertEqual(self.native('payment',p)['status'],'review');self.assertEqual(base.status(self.client,h)['monthly_used'],111)
        self.assertEqual(base.snapshots(set(business),include_sequences=False),business);self.assertEqual(base.user_state(other),other_before)
    def test_06_initial_rollback_and_retry(self):
        uid,e,h=base.seed('essentiel');s,p=fixture(e,price=3309687);self.native('sale',s);before=base.snapshots(include_sequences=False)
        with patch.object(base.webhook,'sync_commercial_plan',side_effect=RuntimeError('fixture failure')):
            self.assertEqual(notify(self.client,'payment',p).status_code,503)
        self.assertEqual(base.snapshots(include_sequences=False),before);self.assertEqual(self.native('payment',p)['status'],'success_existing_user')
    def test_07_concurrent_replay_across_routes(self):
        e=base.new_email();s,p=fixture(e);self.native('sale',s);barrier=Barrier(2)
        def submit(path):
            with TestClient(base.app) as client:barrier.wait(timeout=10);return notify(client,'payment',p,path=path)
        with ThreadPoolExecutor(max_workers=2) as pool:r=list(pool.map(submit,('/webhooks/systemeio','/systeme-webhooks/events')))
        self.assertEqual(sorted(x.status_code for x in r),[200,200]);self.assertEqual(sorted(x.json()['status'] for x in r),['ignored','paid_pending']);self.assertEqual(pending_count(e),1);self.assertEqual(self.mail.call_count,1)
    def test_08_stripe_observation_never_grants_rights(self):
        e='evt_fixture_'+uuid4().hex;i='in_fixture_'+uuid4().hex
        ev={"object":"event","id":e,"type":"invoice.paid","livemode":False,"data":{"object":{"object":"invoice","id":i,"lines":{"object":"list","has_more":False,"data":[{"pricing":{"type":"price_details","price_details":{"price":"price_fixture"}}}]}}}}
        raw=json.dumps(ev).encode();t=str(int(datetime.now(timezone.utc).timestamp()));sig=hmac.new(STRIPE_SECRET.encode(),t.encode()+b'.'+raw,hashlib.sha256).hexdigest()
        before=base.snapshots(base.tables()-{'lgd_native_stripe_observations'},include_sequences=False)
        for expected in ('review','ignored'):
            r=self.client.post('/webhooks/systemeio/stripe-proof',content=raw,headers={'Stripe-Signature':'t='+t+',v1='+sig});self.assertEqual(self.ok(r)['status'],expected)
        self.assertEqual(base.snapshots(set(before),include_sequences=False),before)
        self.assertEqual(base.scalar('SELECT count(*) FROM lgd_native_stripe_observations WHERE event_id=:id',id=e),1)
    def test_09_unsigned_and_legacy_no_effect(self):
        e=base.new_email();s,p=fixture(e);before=base.snapshots()
        self.assertEqual(notify(self.client,'sale',s,bad=True).status_code,401)
        self.assertEqual(self.ok(base.notify(self.client,e))['reason'],'native_authority_required')
        self.assertEqual(base.snapshots(),before)
    def test_10_foreign_catalog_ignored(self):
        e=base.new_email();s,p=fixture(e);s['pricePlan']={'id':999,'amount':100};before=base.snapshots()
        self.assertEqual(self.native('sale',s)['status'],'ignored');self.assertEqual(base.snapshots(),before)

if __name__=='__main__':
    if os.environ.get('LGD_NATIVE_LOCAL_DISPOSABLE')!='1':raise SystemExit('Refus: indicateur de banc local requis.')
    if len(sys.argv)!=2 or sys.argv[1] not in ('setup','native'):raise SystemExit('Usage: setup | native')
    if sys.argv[1]=='setup':setup()
    else:
        if not (base.CORE|base.TRIAL_TABLES|base.COMMERCIAL_TABLES|NEW)<=base.tables():raise SystemExit('Schema jetable incomplet.')
        configure();r=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Native));sys.exit(0 if r.wasSuccessful() else 1)
