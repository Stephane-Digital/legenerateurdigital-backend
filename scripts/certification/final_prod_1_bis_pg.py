"""Integration of exact application code on a *disposable* PostgreSQL 18 database.
Only fake identities, fake mail delivery and a memory-only R2 implementation.
No provider credentials, payment, real customer, or AI generation.
"""
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

EXPECTED_DSN = 'postgresql+psycopg2://lgd_test:local_ci_only@127.0.0.1:5432/lgd_trial_shield_ci'
SECRET = 'lgd-final-local-synthetic-no-provider'
PASSWORD = 'Local-fixture-Password-123!'
if os.environ.get('DATABASE_URL') != EXPECTED_DSN or os.environ.get('APP_ENV') != 'test':
    raise SystemExit('Refus: DSN de certification exact requis.')
if os.environ.get('SYSTEMEIO_WEBHOOK_SECRET') != SECRET:
    raise SystemExit('Refus: cle commerciale de fixture requise.')
for key in ('LGD_TRIAL_SHIELD_MODE','LGD_TRIAL_TURNSTILE_MODE','LGD_TRIAL_SMS_MODE',
            'LGD_SIO_V2_MODE','LGD_SIO_V2_APPLY_MODE'):
    if os.environ.get(key) != 'off':
        raise SystemExit('Refus: mode non isole '+key)

FIXTURE_TIME = datetime.now(timezone.utc)
os.environ['LGD_SIO_SALE_STEP_ID']='920001'
os.environ['LGD_SIO_TRIAL_STEP_ID']='920002'
os.environ['LGD_SIO_COMMERCIAL_NOT_BEFORE']=(FIXTURE_TIME-timedelta(hours=1)).isoformat()

from sqlalchemy import text
from database import engine, SessionLocal
with engine.connect() as conn:
    host, db, version = conn.execute(text(
        "SELECT host(inet_server_addr()),current_database(),current_setting('server_version_num')")).one()
    if host != '127.0.0.1' or db != 'lgd_trial_shield_ci' or version != '180007':
        raise SystemExit('Refus: instance PostgreSQL non conforme.')

# Import real application, including real route registration and schema.
from main import app
from fastapi.testclient import TestClient
from routes import systemeio_webhook as webhook, business_assets as assets
from services import pending_access_service as pending
from services import user_entitlements as entitlements
from services import ai_quota_service as quota
from services import auth_service as auth

MIGRATIONS = [
    '2026_12_11_trial_shield.sql','2026_12_11_trial_shield_a4.sql',
    '2026_12_11_trial_shield_a6.sql','2026_12_11_trial_shield_a7.sql',
    '2026_12_11_trial_shield_a8.sql','2026_12_21_legacy_commercial_guard.sql',
]
TRIAL_TABLES = {'trial_shield_attempts','trial_shield_decisions','trial_shield_overrides',
    'trial_shield_turnstile_receipts','trial_shield_checks','trial_shield_review_events',
    'trial_shield_sms_attempts','trial_shield_phone_grants'}
COMMERCIAL_TABLES = {'lgd_commercial_receipts','lgd_commercial_bindings'}
CORE = {'users','ia_quota','activation_tokens','pending_access','user_plan_state','user_entitlements',
        'coach_profiles','content_history','business_assets','business_document_memory'}
PLAN = {'azur':(150000,20000), 'essentiel':(2000000,80000),
        'pro':(6000000,250000), 'ultime':(15000000,500000)}

def rows(sql, **params):
    with engine.connect() as conn:
        return conn.execute(text(sql),params).mappings().all()

def scalar(sql, **params):
    with engine.connect() as conn:
        return conn.execute(text(sql),params).scalar_one()

def change(sql, **params):
    with engine.begin() as conn:
        conn.execute(text(sql),params)

def tables():
    return {r['table_name'] for r in rows("SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'")}

def snapshots(names=None, *, include_sequences=True):
    names=sorted(tables() if names is None else names)
    data={}
    for name in names:
        if not re.fullmatch(r'[A-Za-z0-9_]+',name):
            raise RuntimeError('Unexpected fixture table identifier')
        val=scalar(f"""SELECT COALESCE(jsonb_agg(v ORDER BY v::text),'[]'::jsonb)::text
                      FROM (SELECT to_jsonb(t) v FROM public."{name}" t) q""")
        data[name]=hashlib.sha256(val.encode()).hexdigest()
    if include_sequences:
        seq=rows("SELECT sequencename,last_value FROM pg_sequences WHERE schemaname='public' ORDER BY sequencename")
        data['__sequences__']={r['sequencename']:r['last_value'] for r in seq}
    return data

def user_state(uid):
    return {t:[dict(r) for r in rows(f'SELECT * FROM public.{t} WHERE user_id=:uid ORDER BY id',uid=uid)]
            for t in ('ia_quota','user_plan_state','user_entitlements','coach_profiles')}

def credentials(uid,email):
    token=auth.create_access_token({'sub':str(uid),'email':email,'user_id':uid})
    return {'Authorization':'Bearer '+token}

def new_email():
    return 'fx-'+uuid4().hex+'@example.invalid'

def seed(plan='pro'):
    email=new_email()
    with SessionLocal() as db:
        uid=int(db.execute(text("INSERT INTO users (email,full_name,hashed_password) VALUES (:email,'Fixture',:password) RETURNING id"),
            {'email':email,'password':auth.hash_password(PASSWORD)}).scalar_one())
        quota.sync_plan_quotas(db,uid,plan)
        db.commit()
        if plan=='azur':
            pending.upsert_pending_access(db=db,email=email,access_type='trial',plan='trial',source_event='FIXTURE',
                                          duration_days=7)
            pending.mark_pending_access_active(db=db,email=email)
            db.commit()
    return uid,email,credentials(uid,email)

def profile(uid):
    payload={'coach_v2':{'context':{'startedAtISO':'2026-01-01T00:00:00Z'}},
             'alex_conversation_v1':{'messages':[{'role':'user','content':'Patrimoine fictif'}]},
             'alex_dynamic_mission_v1':{'id':'fixture-mission'},
             'alex_business_project':{'business_memory_v4':{'revision':4,'mission_results':{'fixed':{'status':'declared_completed','source':'user_feedback'}}}}}
    change("INSERT INTO coach_profiles(user_id,profile_json,created_at,updated_at) VALUES (:uid,:data,NOW(),NOW())",
           uid=uid,data=json.dumps(payload))
    change("INSERT INTO content_history(user_id,action,payload,created_at) VALUES (:uid,'fixture',:data,NOW())",
           uid=uid,data=json.dumps({'owner':uid,'text':'Patrimoine fictif'}))
    return payload

def fixture_mail(**kw):
    return {'sent':True,'provider':'local-test-double'}

def notify(client,email,event='NEW_SALE',plan_id=910002,*,signed=True,wrong_signature=False,path='/webhooks/systemeio',business_id=None,occurred=None):
    # Pure fixture, no real provider endpoint, no real product identifiers.
    payload={'email':email,'event':event,'external_id':business_id or 'fx-event-'+email.split('@')[0],
             'occurred_at':(occurred or FIXTURE_TIME).isoformat(),
             'funnelStep':{'id':920002 if event=='TRIAL_OPTIN' else 920001}}
    if event!='TRIAL_OPTIN':
        payload['pricePlan']={'id':plan_id}
    raw=json.dumps(payload,separators=(',',':')).encode()
    headers={'Content-Type':'application/json','X-Webhook-Event':event}
    if signed:
        headers['X-Webhook-Signature']=hmac.new(SECRET.encode(),raw,hashlib.sha256).hexdigest()
    if wrong_signature: headers['X-Webhook-Signature']='0'*64
    client.cookies.clear()
    with patch.object(webhook,'send_activation_email_safely',side_effect=fixture_mail):
        return client.post(path,content=raw,headers=headers)

def token_for(email):
    return scalar('SELECT token FROM activation_tokens WHERE email=:email ORDER BY id DESC LIMIT 1',email=email)

def status(client,headers,path='/ai-quota/status'):
    client.cookies.clear()
    r=client.get(path,headers=headers)
    if r.status_code!=200: raise AssertionError('Statut quota HTTP '+str(r.status_code)+' '+r.text[:180])
    return r.json()

def setup_schema():
    with SessionLocal() as db:
        pending.ensure_pending_access_table(db)
        entitlements.ensure_table(db)
        assets.schema(db)
        webhook._ensure_systemeio_webhook_logs_table(db)
        db.commit()
    if not CORE<=tables(): raise RuntimeError('Schema coeur manquant : '+str(CORE-tables()))
    uid,email,headers=seed('pro')
    profile(uid)
    with SessionLocal() as db:
        if quota.update_quota(db,uid,777) is None: raise RuntimeError('Seed quota non valide')
    before=snapshots()
    old_columns=[dict(r) for r in rows("SELECT table_name,column_name,ordinal_position,data_type,is_nullable,column_default FROM information_schema.columns WHERE table_schema='public' ORDER BY table_name,ordinal_position")]
    old_constraints=[dict(r) for r in rows("SELECT c.relname AS table_name,k.conname,pg_get_constraintdef(k.oid) AS definition FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.relname,k.conname")]
    # Execute the exact six source files on the disposable database, not on a production dump.
    for file in MIGRATIONS:
        sql=(Path('/app/migrations/sql')/file).read_text(encoding='utf-8')
        raw=engine.raw_connection()
        try:
            raw.rollback()
            raw.driver_connection.autocommit=True
            with raw.cursor() as cur: cur.execute(sql)
        finally:
            raw.driver_connection.autocommit=False
            raw.close()
        print('Migration appliquee : '+file,flush=True)
    after=snapshots(set(before)-{'__sequences__'})
    if any(after[k]!=v for k,v in before.items() if k!='__sequences__'):
        raise RuntimeError('Migration a touche des donnees historiques')
    if any(after['__sequences__'].get(k)!=v for k,v in before['__sequences__'].items()):
        raise RuntimeError('Migration a touche une sequence historique')
    old_names=set(before)-{'__sequences__'}
    new_columns=[dict(r) for r in rows("SELECT table_name,column_name,ordinal_position,data_type,is_nullable,column_default FROM information_schema.columns WHERE table_schema='public' ORDER BY table_name,ordinal_position") if r['table_name'] in old_names]
    new_constraints=[dict(r) for r in rows("SELECT c.relname AS table_name,k.conname,pg_get_constraintdef(k.oid) AS definition FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.relname,k.conname") if r['table_name'] in old_names]
    if new_columns!=old_columns or new_constraints!=old_constraints:
        raise RuntimeError('Migration a touche le schema historique')
    if not (TRIAL_TABLES|COMMERCIAL_TABLES)<=tables(): raise RuntimeError('Tables Trial Shield manquantes')
    print(f'MIGRATIONS_OK : {len(before)-1} tables existantes intactes, 6 scripts executes, {len(TRIAL_TABLES)} tables Trial Shield.',flush=True)

class MemoryR2:
    def __init__(self): self.data={}
    def put_object(self,*,Bucket,Key,Body,**kw): self.data[(Bucket,Key)]=bytes(Body)
    def get_object(self,*,Bucket,Key,**kw): return {'Body':io.BytesIO(self.data[(Bucket,Key)])}
    def delete_object(self,*,Bucket,Key,**kw): self.data.pop((Bucket,Key),None)

class BaseTest(unittest.TestCase):
    def setUp(self):
        self.client=TestClient(app,raise_server_exceptions=False)
        self.addCleanup(self.client.close)
    def call(self,method,path,headers=None,**kw):
        self.client.cookies.clear()
        return self.client.request(method,path,headers=headers or {},**kw)
    def ok(self,r,code=200):
        self.assertEqual(r.status_code,code,r.text[:300])
        return r.json()
    def activate(self,email,expected_type):
        token=token_for(email)
        r=self.ok(self.call('POST','/auth/activate-token',json={'token':token}))
        self.assertEqual(r['access_type'],expected_type)
        self.assertFalse(scalar('SELECT used FROM activation_tokens WHERE token=:token',token=token))
        response=self.ok(self.call('POST','/auth/consume-token',json={'token':token,'email':email,'password':PASSWORD}))
        uid=int(response['user']['id'])
        self.assertTrue(scalar('SELECT used FROM activation_tokens WHERE token=:token',token=token))
        self.assertGreaterEqual(self.call('POST','/auth/consume-token',json={'token':token,'password':PASSWORD}).status_code,400)
        headers={'Authorization':'Bearer '+response['access_token']}
        logged=self.ok(self.call('POST','/auth/login',json={'email':email,'password':PASSWORD}))
        self.assertEqual(logged['user']['id'],uid)
        return uid,headers

class Functional(BaseTest):
    def test_01_health_and_route_inventory(self):
        self.assertEqual(self.ok(self.call('GET','/health'))['status'],'ok')
        paths={r.path for r in app.routes}
        self.assertTrue({'/webhooks/systemeio','/systeme-webhooks/events','/auth/activate-token',
                         '/auth/consume-token','/ai-quota/status','/business-assets','/coach-profile'}<=paths)
        self.assertFalse(any(path.startswith(('/preprod','/alex-v4','/billing-cert')) for path in paths))
        self.assertEqual(self.call('GET','/ai-quota/status').status_code,401)

    def test_02_trial_activation_and_replay(self):
        email=new_email()
        result=self.ok(notify(self.client,email,'TRIAL_OPTIN'))
        self.assertEqual(result['status'],'trial_pending')
        self.assertNotIn('token',result);self.assertNotIn('activation_url',result)
        initial=rows('SELECT starts_at,ends_at FROM pending_access WHERE email=:email',email=email)
        token=token_for(email)
        replay=self.ok(notify(self.client,email,'TRIAL_OPTIN'))
        self.assertEqual(replay['status'],'ignored')
        self.assertEqual(rows('SELECT starts_at,ends_at FROM pending_access WHERE email=:email',email=email),initial)
        self.assertEqual(token_for(email),token)
        uid,headers=self.activate(email,'trial')
        self.assertEqual(status(self.client,headers)['monthly_limit'],150000)
        before=user_state(uid)
        self.assertEqual(self.ok(notify(self.client,email,'TRIAL_OPTIN'))['status'],'ignored')
        self.assertEqual(user_state(uid),before)
        self.assertEqual(self.call('POST','/auth/register',json={'email':new_email().replace('@example.invalid','@example.com'),'password':PASSWORD,'full_name':'Fixture'}).status_code,403)

    def test_03_signed_paid_and_cancel_preserves_business(self):
        email=new_email()
        result=self.ok(notify(self.client,email))
        self.assertEqual(result['status'],'paid_pending')
        uid,headers=self.activate(email,'paid')
        profile(uid)
        self.assertEqual(status(self.client,headers)['effective_plan'],'pro')
        keep=snapshots({'coach_profiles','content_history','business_assets','business_document_memory'},include_sequences=False)
        response=self.ok(notify(self.client,email,'SALE_CANCELED'))
        self.assertEqual(response['status'],'canceled')
        s=status(self.client,headers)
        self.assertEqual(s['effective_plan'],'canceled')
        self.assertEqual(s['available'],0)
        self.assertEqual(snapshots(set(keep),include_sequences=False),keep)
        self.assertEqual(self.call('GET','/coach-profile',headers).status_code,200)

    def test_04_read_only_quota_plan_matrix(self):
        accounts=[(plan,*seed(plan)) for plan in PLAN]
        before=snapshots()
        for plan,uid,email,header in accounts:
            for endpoint in ('/ai-quota/status','/ai-quota/global','/ai-quota/'):
                s=status(self.client,header,endpoint)
                self.assertEqual((s['monthly_limit'],s['daily_limit']),PLAN[plan])
                self.assertEqual(s['effective_plan'],plan)
                self.assertEqual(s['monthly_used'],0)
        self.assertEqual(snapshots(),before)

    def test_05_transactional_quota_settlement_and_rollback(self):
        uid,email,headers=seed('essentiel')
        self.ok(self.call('POST','/ai-quota/consume?amount=1300',headers))
        self.assertEqual(status(self.client,headers)['monthly_used'],1300)
        with SessionLocal() as db:
            reservation=quota.reserve_coach_quota(db,uid,500)
            self.assertIsNotNone(reservation)
            quota.settle_coach_quota(db,reservation,200)
            db.commit()
        s=status(self.client,headers)
        self.assertEqual((s['monthly_used'],s['daily_used']),(1500,1500))
        before=user_state(uid)
        with SessionLocal() as db:
            reservation=quota.reserve_coach_quota(db,uid,800)
            self.assertIsNotNone(reservation)
            db.rollback()
        self.assertEqual(user_state(uid),before)
        response=self.call('POST','/ai-quota/consume?amount=100000',headers)
        self.assertGreaterEqual(response.status_code,400)
        self.assertEqual(user_state(uid),before)

    def test_06_expired_trial_preserves_all_data(self):
        uid,email,headers=seed('azur')
        profile(uid)
        self.ok(self.call('POST','/ai-quota/consume?amount=1000',headers))
        change("UPDATE pending_access SET starts_at=NOW()-INTERVAL '8 days',ends_at=NOW()-INTERVAL '1 day' WHERE email=:email",email=email)
        before=snapshots()
        s=status(self.client,headers)
        self.assertEqual(s['access_reason'],'trial_expired')
        self.assertEqual((s['available'],s['monthly_used']),(0,1000))
        denied=self.call('POST','/ai-quota/consume?amount=1',headers)
        self.assertEqual(denied.status_code,402)
        self.assertEqual(self.call('GET','/coach-profile',headers).status_code,200)
        self.assertEqual(self.call('GET','/business-assets',headers).status_code,200)
        self.assertEqual(snapshots(),before)

    def test_07_business_isolation_and_profile_persistence(self):
        a,ae,ah=seed('pro'); b,be,bh=seed('pro')
        old=profile(a);profile(b)
        other_before=user_state(b)
        storage=MemoryR2()
        with patch.object(assets,'_client',return_value=(storage,'fixture-only')):
            blob=b'Patrimoine fictif LGD, sans appel externe.'
            result=self.ok(self.call('POST','/business-assets',ah,files={'file':('fixture.txt',blob,'text/plain')}),201)
            aid=result['id']
            self.assertEqual(self.call('GET',f'/business-assets/{aid}/download',ah).content,blob)
            self.assertEqual(self.call('GET',f'/business-assets/{aid}/download',bh).status_code,404)
            self.assertEqual(self.call('POST',f'/business-assets/{aid}/extract',bh).status_code,404)
            self.assertEqual(self.call('DELETE',f'/business-assets/{aid}',bh).status_code,404)
            self.assertEqual(self.ok(self.call('GET','/business-assets',bh))['items'],[])
            f=self.ok(self.call('POST',f'/business-assets/{aid}/extract',ah))
            self.assertEqual(f['text'],blob.decode());self.assertFalse(f['memory_hit'])
            self.assertTrue(self.ok(self.call('POST',f'/business-assets/{aid}/extract',ah))['memory_hit'])
            self.assertEqual(self.call('GET',f'/business-assets/{aid}/download',ah).content,blob)
            response=self.ok(self.call('GET','/content-history/',ah))
            self.assertTrue(response)
            self.assertTrue(all(x['user_id']==a for x in response))
            self.assertEqual(user_state(b),other_before)
            from services.coach_profile_service import write_profile_replace
            with SessionLocal() as db:
                write_profile_replace(db,a,{'coach_v2':old['coach_v2'],'alex_conversation_v1':{},
                    'alex_dynamic_mission_v1':{},'alex_business_project':{'business_memory_v4':{}}})
            now=json.loads(scalar('SELECT profile_json FROM coach_profiles WHERE user_id=:uid',uid=a))
            for key in ('alex_conversation_v1','alex_dynamic_mission_v1'):
                self.assertEqual(now[key],old[key])
            self.assertEqual(now['alex_business_project']['business_memory_v4'],old['alex_business_project']['business_memory_v4'])
            self.assertEqual(self.call('GET',f'/business-assets/{aid}/download',ah).content,blob)

    def test_08_invalid_signature_unknown_sale_and_trial_paid_no_downgrade(self):
        uid,email,headers=seed('pro');profile(uid)
        self.ok(self.call('POST','/ai-quota/consume?amount=800',headers))
        before=user_state(uid)
        self.assertEqual(notify(self.client,email,wrong_signature=True).status_code,401)
        self.assertEqual(self.ok(notify(self.client,email,plan_id=919999))['status'],'ignored')
        self.assertEqual(self.ok(notify(self.client,email,'TRIAL_OPTIN'))['status'],'ignored')
        self.assertEqual(user_state(uid),before)

    def test_09_concurrent_consumption_cannot_exceed_daily_limit(self):
        uid,email,headers=seed('essentiel')
        self.ok(self.call('POST','/ai-quota/consume?amount=75000',headers))
        barrier=Barrier(2,timeout=15)
        def worker():
            with SessionLocal() as db:
                db.execute(text("SET LOCAL lock_timeout='12s'"))
                db.execute(text("SET LOCAL statement_timeout='20s'"))
                barrier.wait()
                result=quota.update_quota(db,uid,4000,commit=False)
                if result is None:
                    db.rollback()
                    return False
                db.commit()
                return True
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(worker) for _ in range(2)]
            results=[f.result(timeout=45) for f in futures]
        self.assertEqual(sorted(results),[False,True])
        state=status(self.client,headers)
        self.assertEqual((state['monthly_used'],state['daily_used']),(79000,79000))
        self.assertEqual(state['daily_remaining'],1000)

class Security(BaseTest):
    # These are release blockers, not expected failures or skipped tests.
    def test_01_unsigned_native_path_must_not_mutate(self):
        uid,email,headers=seed('pro');profile(uid)
        self.ok(self.call('POST','/ai-quota/consume?amount=800',headers))
        before=user_state(uid)
        result=notify(self.client,email,'SALE_CANCELED',signed=False)
        self.assertEqual(user_state(uid),before,'NO_GO: mutation commerciale sans preuve (route historique principale).')
        self.assertTrue(result.status_code in (401,403) or result.json().get('status')=='ignored')

    def test_02_unsigned_alternate_path_must_not_mutate(self):
        uid,email,headers=seed('pro');profile(uid)
        self.ok(self.call('POST','/ai-quota/consume?amount=800',headers))
        before=user_state(uid)
        result=notify(self.client,email,'NEW_SALE',plan_id=910003,signed=False,path='/systeme-webhooks/events')
        self.assertEqual(user_state(uid),before,'NO_GO: mutation commerciale sans preuve (route historique alternative).')
        self.assertTrue(result.status_code in (401,403) or result.json().get('status')=='ignored')

    def test_03_signed_replay_must_not_reset_usage(self):
        uid,email,headers=seed('pro')
        self.ok(notify(self.client,email))
        self.ok(self.call('POST','/ai-quota/consume?amount=800',headers))
        before=status(self.client,headers)
        self.ok(notify(self.client,email))
        after=status(self.client,headers)
        self.assertEqual((after['monthly_used'],after['daily_used']),(before['monthly_used'],before['daily_used']),
                         'NO_GO: replay commercial ne doit jamais recrediter la consommation.')

    def test_04_cross_route_replay_and_new_paid_plan_preserves_usage(self):
        uid,email,headers=seed('pro')
        self.ok(self.call('POST','/ai-quota/consume?amount=800',headers))
        original=status(self.client,headers)
        self.ok(notify(self.client,email))
        self.assertEqual(self.ok(notify(self.client,email,path='/systeme-webhooks/events'))['reason'],'duplicate_event')
        self.ok(notify(self.client,email,plan_id=910003,business_id='new-'+uuid4().hex,
                       occurred=FIXTURE_TIME+timedelta(seconds=1)))
        after=status(self.client,headers)
        self.assertEqual((after['monthly_used'],after['daily_used']),
                         (original['monthly_used'],original['daily_used']))
        self.assertEqual(after['effective_plan'],'ultime')

    def test_05_unrelated_cancel_and_unbound_legacy_preserve_entitlement(self):
        uid,email,headers=seed('pro')
        before=user_state(uid)
        self.assertEqual(self.ok(notify(self.client,email,'SALE_CANCELED'))['status'],'review')
        self.assertEqual(user_state(uid),before)
        self.assertEqual(self.ok(notify(self.client,email))['reason'],'order_already_canceled')
        self.assertEqual(user_state(uid),before)
        self.ok(notify(self.client,email,business_id='active-'+email.split('@')[0]))
        before=user_state(uid)
        self.assertEqual(self.ok(notify(self.client,email,'SALE_CANCELED',business_id='foreign-'+email.split('@')[0]))['status'],'review')
        self.assertEqual(user_state(uid),before)

    def test_06_transaction_rolls_back_receipt_binding_and_rights(self):
        uid,email,headers=seed('pro')
        before=snapshots(include_sequences=False)
        with patch.object(webhook,'sync_commercial_plan',side_effect=RuntimeError('FAKE_FAILURE')):
            self.assertEqual(notify(self.client,email,plan_id=910003).status_code,503)
        self.assertEqual(snapshots(include_sequences=False),before)
        self.assertEqual(self.ok(notify(self.client,email,plan_id=910003))['status'],'success_existing_user')

    def test_07_cancel_before_activation_invalidates_token(self):
        email=new_email()
        self.assertEqual(self.ok(notify(self.client,email))['status'],'paid_pending')
        token=token_for(email)
        self.assertEqual(self.ok(notify(self.client,email,'SALE_CANCELED'))['status'],'canceled')
        self.assertTrue(scalar('SELECT used FROM activation_tokens WHERE token=:token',token=token))

    def test_08_simultaneous_duplicate_has_one_receipt_and_one_token(self):
        email=new_email()
        barrier=Barrier(2)
        def submit(path):
            with TestClient(app) as client:
                barrier.wait(timeout=10)
                return notify(client,email,path=path)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses=list(pool.map(submit,('/webhooks/systemeio','/systeme-webhooks/events')))
        self.assertEqual(sorted(r.status_code for r in responses),[200,200])
        self.assertEqual(sorted(r.json()['status'] for r in responses),['ignored','paid_pending'])
        self.assertEqual(scalar('SELECT count(*) FROM activation_tokens WHERE email=:email',email=email),1)

if __name__=='__main__':
    mode=sys.argv[1]
    if mode=='setup':
        setup_schema()
    elif mode in ('functional','security'):
        if not (CORE|TRIAL_TABLES|COMMERCIAL_TABLES)<=tables():raise SystemExit('Schema fixture incomplet.')
        cls=Functional if mode=='functional' else Security
        res=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(cls))
        sys.exit(0 if res.wasSuccessful() else 1)
    else:
        raise SystemExit('Mode fixture inconnu')
