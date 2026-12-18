"""Integration on disposable localhost PostgreSQL only. No real provider calls."""
from pathlib import Path
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sqlalchemy.engine import make_url

url = make_url(os.environ.get("DATABASE_URL", ""))
if (os.getenv("LGD_PREPROD_ISOLATED") != "1" or url.host != "127.0.0.1"
        or url.port != 5432 or url.database != "lgd_trial_shield_ci"
        or url.username != "lgd_test"):
    raise SystemExit("REFUSED: isolated local CI database required")

from sqlalchemy import text
from fastapi import HTTPException, Response
from database import engine, SessionLocal
from routes import auth_activation as activation
from routes import admin_trial_shield as admin
from services.user_entitlements import ensure_table
from services.trial_decision_service import evaluate_trial_activation
from services.ai_generation_access import generation_access

from preprod_schema import apply_schema, TABLES, SchemaRejected, verify_schema


def setup_schema():
    raw=engine.raw_connection()
    try:
        conn=raw.driver_connection
        expected=("lgd_trial_shield_ci","lgd_test")
        from preprod_schema import manifest
        # Force a failure after valid DDL; the whole install must disappear.
        with patch("preprod_schema.manifest",return_value=manifest()+[
            ("ci_injected_failure.sql","0"*64,"SELECT * FROM public.nonexistent_ci_table;")]):
            try:
                apply_schema(conn,expected)
            except SchemaRejected:
                pass
            else:
                raise RuntimeError("Expected rollback of injected failure")
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM pg_tables WHERE schemaname='public'")
            if cur.fetchone()[0]!=0:
                raise RuntimeError("Schema rollback left tables")
        conn.rollback()
        print("LGD CI: atomic schema rollback verified",flush=True)
        if apply_schema(conn,expected)!="installed":
            raise RuntimeError("Expected new disposable database")
        if apply_schema(conn,expected)!="verified":
            raise RuntimeError("Schema replay must be verification-only")
        print("LGD CI: schema installed and replay verified",flush=True)
    finally:
        raw.close()


def seed(email, token, plan="trial", expired=False):
    kind = "trial" if plan == "trial" else "paid"
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO pending_access(email,full_name,status,access_type,plan,starts_at,ends_at)
            VALUES (:email,'CI Test',:status,:kind,:plan,
              (NOW() AT TIME ZONE 'UTC')-INTERVAL '1 day',
              CASE WHEN :expired THEN (NOW() AT TIME ZONE 'UTC')-INTERVAL '1 hour'
                   ELSE (NOW() AT TIME ZONE 'UTC')+INTERVAL '6 days' END)
        """), {"email":email,"status":kind+"_pending","kind":kind,"plan":plan,"expired":expired})
        return conn.execute(text("""
            INSERT INTO activation_tokens(email,token,access_type,plan,expires_at)
            VALUES (:email,:token,:kind,:plan,NOW()+INTERVAL '1 hour') RETURNING id
        """), {"email":email,"token":token,"kind":kind,"plan":plan}).scalar_one()


def submit(token, mode="off"):
    # Siteverify is simulated here; real provider test is a separate staging gate.
    with patch.dict(os.environ, {"LGD_TRIAL_SHIELD_MODE":mode,
                                 "LGD_TRIAL_TURNSTILE_MODE":"required" if mode=="enforce" else "off"}):
        with patch.object(activation,"verify_and_reserve"), SessionLocal() as db:
            return activation.consume_token(
                activation.ConsumeTokenPayload(token=token,password="ci-test-password",full_name="CI Test"), db=db)


class IsolatedPostgresTests(unittest.TestCase):
    def test_trial_quota_and_link_atomic(self):
        seed("ci-trial@example.invalid","ci-trial")
        self.assertEqual(submit("ci-trial").status_code,200)
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("""
                SELECT q.credits FROM ia_quota q JOIN users u ON u.id=q.user_id
                WHERE u.email='ci-trial@example.invalid' AND q.feature='global'
            """)).scalar_one(),150000)
            self.assertTrue(conn.execute(text("SELECT used FROM activation_tokens WHERE token='ci-trial'")).scalar_one())
        with self.assertRaises(HTTPException):
            submit("ci-trial")

    def test_paid_plan_bypass_and_quota(self):
        seed("ci-paid@example.invalid","ci-paid","pro")
        self.assertEqual(submit("ci-paid","enforce").status_code,200)
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("""
                SELECT q.credits FROM ia_quota q JOIN users u ON u.id=q.user_id
                WHERE u.email='ci-paid@example.invalid' AND q.feature='global'
            """)).scalar_one(),6000000)

    def test_expired_trial_no_account(self):
        seed("ci-expired@example.invalid","ci-expired",expired=True)
        with self.assertRaises(HTTPException):
            submit("ci-expired")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM users WHERE email='ci-expired@example.invalid'")).scalar_one(),0)

    def test_rollback_after_quota_allocation(self):
        seed("ci-rollback@example.invalid","ci-rollback")
        with patch.object(activation,"_mark_token_used",side_effect=RuntimeError("CI injected failure")):
            with self.assertRaises(HTTPException):
                submit("ci-rollback","observe")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM users WHERE email='ci-rollback@example.invalid'")).scalar_one(),0)
            self.assertFalse(conn.execute(text("SELECT used FROM activation_tokens WHERE token='ci-rollback'")).scalar_one())

    def test_review_and_exception(self):
        import json
        seed("ci-review@yopmail.com","ci-review")
        reply = submit("ci-review","enforce")
        self.assertEqual(reply.status_code,403)
        check_id = int(json.loads(reply.body)["detail"].rsplit("TS-",1)[1].rstrip("."))
        with SessionLocal() as db:
            admin.review(check_id, admin.ReviewAction(action="allow",reason="legitimate_user"),
                         Response(),admin_id=1,db=db)
        self.assertEqual(submit("ci-review","enforce").status_code,200)

    def test_signed_payment_id_dedup_concurrent(self):
        from services.systemeio_signed_event_service import Event, record_event
        from datetime import datetime, timezone
        from dataclasses import replace
        event=Event(kind="payment",business_key="payment:900001",
                    disposition="payment_candidate",subject_key="a"*64,
                    customer_id=1,order_id=2,order_item_id=3,price_plan_id=50,
                    plan="pro",subscription_id=4,payment_id=900001,
                    paid_at=datetime(2026,12,1,tzinfo=timezone.utc),amount_total=6700)
        barrier=Barrier(2)
        def run(message,digest):
            with SessionLocal() as db:
                barrier.wait(timeout=10)
                result=record_event(db,event,message,digest)
                db.commit()
                return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(run,"payment-message-a","a"*64)
            b=pool.submit(run,"payment-message-b","b"*64)
            self.assertEqual(sorted([a.result(timeout=30),b.result(timeout=30)]),["captured","duplicate"])
        with SessionLocal() as db:
            self.assertEqual(db.execute(text("SELECT COUNT(*) FROM public.lgd_sio_signed_events WHERE payment_id=900001")).scalar_one(),1)
            with self.assertRaises(HTTPException) as ctx:
                record_event(db,replace(event,amount_total=1),"payment-message-c","c"*64)
            self.assertEqual(ctx.exception.status_code,409)
            db.rollback()

    def test_concurrent_aliases_one_grant(self):
        barrier=Barrier(2)
        def run(email, aid):
            with SessionLocal() as db:
                barrier.wait(timeout=10)
                verdict=evaluate_trial_activation(db,email=email,activation_id=aid)
                db.commit()
                return verdict.applied
        with patch.dict(os.environ,{"LGD_TRIAL_SHIELD_MODE":"enforce","LGD_TRIAL_TURNSTILE_MODE":"required"}):
            with ThreadPoolExecutor(max_workers=2) as pool:
                a=pool.submit(run,"ci.parallel@gmail.com",100000)
                b=pool.submit(run,"ciparallel+test@gmail.com",100001)
                self.assertEqual(sorted([a.result(timeout=30),b.result(timeout=30)]),["allow","deny"])


class BillingPostgresTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timedelta, timezone
        from services import systemeio_billing_service as billing
        from services.systemeio_signed_event_service import Event, record_event, _identity
        from services.ai_quota_service import _daily_feature
        import hashlib
        self.billing=billing
        self.Event=Event
        self.record_event=record_event
        self.hashlib=hashlib
        self.daily_feature=_daily_feature()
        self.start=datetime.now(timezone.utc)-timedelta(days=1)
        self.end=self.start+timedelta(days=30)
        self.previous=self.start-timedelta(days=30)
        self.env=patch.dict(os.environ, {"LGD_SIO_V2_APPLY_MODE":"internal",
            "LGD_SIO_V2_IDENTITY_SECRET":"ci-billing-identity-secret-123456789",
            "LGD_SIO_V2_PLAN_IDS":'{"50":"pro"}'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.email=self._testMethodName+"@example.invalid"
        self.subject=_identity(self.email.lower())
        self.baseid=2000000+sum((i+1)*ord(c) for i,c in enumerate(self._testMethodName))*100
        self.facts=dict(subject_key=self.subject,customer_id=self.baseid+1,order_id=self.baseid+2,
                        order_item_id=self.baseid+3,price_plan_id=50,plan="pro")
        self.subid=self.baseid+4

    def capture(self,kind,offset=0):
        from datetime import timedelta
        kwargs=dict(self.facts)
        if kind=="payment":
            pid=self.baseid+10+offset
            event=self.Event(kind=kind,business_key=f"payment:{pid}",disposition="payment_candidate",
                             subscription_id=self.subid,payment_id=pid,
                             paid_at=self.start+timedelta(hours=1,minutes=offset),amount_total=6700,**kwargs)
        else:
            event=self.Event(kind=kind,business_key=f"item:{self.facts['order_item_id']}",
                             disposition="sale_notice" if kind=="sale" else "cancel_candidate",**kwargs)
        message=f"ci-{kind}-{self.baseid}-{offset}"
        digest=self.hashlib.sha256(message.encode()).hexdigest()
        with SessionLocal() as db:
            self.record_event(db,event,message,digest)
            eid=db.execute(text("SELECT id FROM public.lgd_sio_signed_events WHERE kind=:kind AND message_id=:msg"),
                           {"kind":kind,"msg":message}).scalar_one()
            db.commit()
            return eid

    def account(self,plan="trial",past_binding=False):
        seed(self.email.lower(),self._testMethodName,plan)
        # Seed pre-existing legacy accounts before enabling managed billing.
        with patch.dict(os.environ, {"LGD_SIO_V2_APPLY_MODE":"off"}):
            self.assertEqual(submit(self._testMethodName).status_code,200)
        with engine.begin() as conn:
            uid=conn.execute(text("SELECT id FROM users WHERE email=:email"),{"email":self.email.lower()}).scalar_one()
            conn.execute(text("UPDATE ia_quota SET tokens_used=1234 WHERE user_id=:uid AND feature='global'"),{"uid":uid})
            conn.execute(text("UPDATE ia_quota SET tokens_used=321 WHERE user_id=:uid AND feature=:feature"),
                         {"uid":uid,"feature":self.daily_feature})
            if past_binding:
                conn.execute(text("""
                    INSERT INTO public.lgd_sio_subscription_bindings
                     (user_id,subscription_id,order_item_id,customer_id,order_id,price_plan_id,
                      subject_key,plan,status,period_start,period_end,last_paid_at)
                    VALUES (:uid,:sub,:order_item_id,:customer_id,:order_id,:price_plan_id,
                            :subject_key,:plan,'active',:previous,:start,:previous)
                """),dict(self.facts,uid=uid,sub=self.subid,previous=self.previous,start=self.start))
        return uid

    def apply(self,eid,uid):
        with SessionLocal() as db:
            result=self.billing.apply_payment(db,event_id=eid,user_id=uid,period_start=self.start,
                    period_end=self.end,reconciliation_ref="ci-verified-period")
            db.commit()
            return result

    def usage(self,uid):
        with engine.connect() as conn:
            rows=conn.execute(text("""
                SELECT feature,tokens_used,credits FROM ia_quota
                WHERE user_id=:uid AND feature IN ('global',:feature)
            """),{"uid":uid,"feature":self.daily_feature}).all()
            return {r[0]:(r[1],r[2]) for r in rows}

    def test_b71_cycle_renewal_and_replay(self):
        from scripts.preprod.commercial_cycle import run_verified_cycle
        uid=self.account("pro",past_binding=True)
        self.capture("sale")
        eid=self.capture("payment")
        job=dict(kind="payment",event_id=eid,email=self.email.lower(),
                 period_start=self.start,period_end=self.end,reconciliation_ref="ci-verified-period")
        self.assertEqual(run_verified_cycle(SessionLocal,[job])["jobs"],["renewal"])
        self.assertEqual(self.usage(uid),{"global":(0,6000000),self.daily_feature:(321,250000)})
        with engine.begin() as conn:
            conn.execute(text("UPDATE ia_quota SET tokens_used=444 WHERE user_id=:uid AND feature='global'"),{"uid":uid})
        self.assertEqual(run_verified_cycle(SessionLocal,[job])["jobs"],["duplicate"])
        self.assertEqual(self.usage(uid)["global"],(444,6000000))
        cancel=dict(kind="cancel",event_id=self.capture("cancel"),email=self.email.lower(),
                    effective_at=self.end,reconciliation_ref="ci-verified-cancel")
        # A future cancellation cannot take the paid period away early.
        self.assertEqual(run_verified_cycle(SessionLocal,[cancel])["jobs"],["review"])
        self.assertEqual(self.usage(uid)["global"],(444,6000000))

    def test_initial_and_duplicate_preserve_daily(self):
        uid=self.account()
        self.capture("sale")
        eid=self.capture("payment")
        self.assertEqual(self.apply(eid,uid),"initial")
        self.assertEqual(self.usage(uid),{"global":(0,6000000),self.daily_feature:(321,250000)})
        with engine.begin() as conn:
            conn.execute(text("UPDATE ia_quota SET tokens_used=444 WHERE user_id=:uid AND feature='global'"),{"uid":uid})
        self.assertEqual(self.apply(eid,uid),"duplicate")
        self.assertEqual(self.usage(uid)["global"],(444,6000000))
        second=self.capture("payment",1)
        with self.assertRaises(HTTPException): self.apply(second,uid)
        self.assertEqual(self.usage(uid)["global"],(444,6000000))

    def test_paid_baseline_preserves_usage(self):
        uid=self.account("pro")
        self.capture("sale")
        self.assertEqual(self.apply(self.capture("payment"),uid),"baseline")
        self.assertEqual(self.usage(uid),{"global":(1234,6000000),self.daily_feature:(321,250000)})

    def test_renewal_from_expired_period(self):
        uid=self.account("pro",past_binding=True)
        with SessionLocal() as db:
            self.assertFalse(generation_access(db,uid)["allowed"])
        self.capture("sale")
        eid=self.capture("payment")
        self.assertEqual(self.apply(eid,uid),"renewal")
        self.assertEqual(self.usage(uid),{"global":(0,6000000),self.daily_feature:(321,250000)})
        with SessionLocal() as db:
            self.assertTrue(generation_access(db,uid)["allowed"])

    def test_cancellation_first_blocks_new_grant(self):
        uid=self.account()
        self.capture("cancel")
        self.capture("sale")
        eid=self.capture("payment")
        with self.assertRaises(HTTPException): self.apply(eid,uid)
        self.assertEqual(self.usage(uid)["global"],(1234,150000))

    def test_payment_before_sale_retry(self):
        uid=self.account()
        eid=self.capture("payment")
        with self.assertRaises(HTTPException): self.apply(eid,uid)
        self.capture("sale")
        self.assertEqual(self.apply(eid,uid),"initial")

    def test_cancellation_preserves_consumption(self):
        uid=self.account("pro",past_binding=True)
        eid=self.capture("cancel")
        for expected in ("canceled","duplicate"):
            with SessionLocal() as db:
                self.assertEqual(self.billing.apply_cancellation(db,event_id=eid,user_id=uid,
                    effective_at=self.start,reconciliation_ref="ci-verified-cancel"),expected)
                db.commit()
        self.assertEqual(self.usage(uid),{"global":(1234,0),self.daily_feature:(321,0)})
        with SessionLocal() as db:
            self.assertFalse(generation_access(db,uid)["allowed"])

    def test_rollback_all_billing_writes(self):
        uid=self.account()
        self.capture("sale")
        eid=self.capture("payment")
        original=self.billing._sync_quota
        def fail_after_sync(*args,**kwargs):
            original(*args,**kwargs)
            raise RuntimeError("ci injected billing failure")
        with patch.object(self.billing,"_sync_quota",side_effect=fail_after_sync):
            with self.assertRaises(RuntimeError): self.apply(eid,uid)
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM public.lgd_sio_applied_payments WHERE user_id=:uid"),{"uid":uid}).scalar_one(),0)
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM public.lgd_sio_subscription_bindings WHERE user_id=:uid"),{"uid":uid}).scalar_one(),0)
        self.assertEqual(self.usage(uid)["global"],(1234,150000))
        self.assertEqual(self.apply(eid,uid),"initial")

    def test_concurrent_same_payment(self):
        uid=self.account()
        self.capture("sale")
        eid=self.capture("payment")
        barrier=Barrier(2)
        def run():
            barrier.wait(timeout=10)
            return self.apply(eid,uid)
        with ThreadPoolExecutor(max_workers=2) as pool:
            a=pool.submit(run); b=pool.submit(run)
            self.assertEqual(sorted([a.result(timeout=30),b.result(timeout=30)]),["duplicate","initial"])
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM public.lgd_sio_applied_payments WHERE user_id=:uid"),{"uid":uid}).scalar_one(),1)


class AccessLifecyclePostgresTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timedelta, timezone
        from services import systemeio_access_service as access
        from services.systemeio_signed_event_service import Event, record_event, _identity
        from services import activation_outbox_service as outbox
        import hashlib
        self.access=access
        self.outbox=outbox
        self.Event=Event
        self.record_event=record_event
        self.hashlib=hashlib
        self.now=datetime.now(timezone.utc)
        self.start=self.now-timedelta(days=1)
        self.end=self.start+timedelta(days=30)
        self.env=patch.dict(os.environ,{"LGD_SIO_V2_APPLY_MODE":"internal",
            "LGD_SIO_V2_IDENTITY_SECRET":"ci-access-identity-secret-123456789",
            "LGD_SIO_V2_PLAN_IDS":'{"50":"pro"}',"LGD_SIO_ACTIVATION_MAIL_MODE":"off"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.email=self._testMethodName.lower()+"@access.example.invalid"
        self.subject=_identity(self.email)
        self.baseid=3000000+sum((i+1)*ord(c) for i,c in enumerate(self._testMethodName))*100
        self.facts=dict(subject_key=self.subject,customer_id=self.baseid+1,order_id=self.baseid+2,
            order_item_id=self.baseid+3,price_plan_id=50,plan="pro")

    def capture(self,kind):
        if kind=="trial":
            event=self.Event(kind=kind,business_key=f"contact:{self.baseid}",
                disposition="trial_candidate",subject_key=self.subject,contact_id=self.baseid)
        elif kind=="payment":
            event=self.Event(kind=kind,business_key=f"payment:{self.baseid+4}",
                disposition="payment_candidate",subscription_id=self.baseid+5,
                payment_id=self.baseid+4,paid_at=self.start,amount_total=6700,**self.facts)
        else:
            event=self.Event(kind=kind,business_key=f"item:{self.baseid+3}",
                disposition="sale_notice" if kind=="sale" else "cancel_candidate",**self.facts)
        msg=f"access-{kind}-{self.baseid}"
        with SessionLocal() as db:
            self.record_event(db,event,msg,self.hashlib.sha256(msg.encode()).hexdigest())
            eid=db.execute(text("SELECT id FROM public.lgd_sio_signed_events WHERE kind=:kind AND message_id=:msg"),
                           {"kind":kind,"msg":msg}).scalar_one()
            db.commit()
            return eid

    def paid(self,eid):
        with SessionLocal() as db:
            result=self.access.provision_paid(db,event_id=eid,email=self.email,period_start=self.start,
                 period_end=self.end,reconciliation_ref="ci-source")
            db.commit()
            return result

    def trial(self,eid):
        with SessionLocal() as db:
            result=self.access.provision_trial(db,event_id=eid,email=self.email,
                 verified_optin_at=self.start,reconciliation_ref="ci-source")
            db.commit()
            return result

    def token(self):
        with engine.connect() as conn:
            return dict(conn.execute(text("SELECT * FROM activation_tokens WHERE email=:email"),
                 {"email":self.email}).mappings().one())

    def test_b71_cycle_trial_and_mocked_mail(self):
        from scripts.preprod.commercial_cycle import run_verified_cycle
        with engine.begin() as conn:
            conn.execute(text("""
                UPDATE public.lgd_activation_outbox SET status='obsolete',finished_at=clock_timestamp()
                WHERE status='queued'
            """))
        job=dict(kind="trial",event_id=self.capture("trial"),email=self.email,
                 verified_optin_at=self.start,reconciliation_ref="ci-verified-optin")
        incomplete={k:v for k,v in job.items() if k!="verified_optin_at"}
        with patch.dict(os.environ,{"LGD_SIO_ACTIVATION_MAIL_MODE":"send",
              "LGD_SIO_ACTIVATION_FRONTEND_ORIGIN":"https://ci.example.invalid",
              "RESEND_API_KEY":"ci-fake"}), patch.object(self.outbox,"send_activation_email_safely",return_value={"sent":True}) as send:
            result=run_verified_cycle(SessionLocal,[incomplete,job,job],
                                      dispatch=self.outbox.dispatch_one,mail_limit=2)
            self.assertEqual(result,{"jobs":["review","queued","already_requested"],"mail":["sent","empty"]})
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["to_email"],self.email)
        self.assertFalse(self.token()["used"])
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM users WHERE email=:email"),{"email":self.email}).scalar_one(),0)

    def test_b71_cycle_missing_sale_then_retry(self):
        from scripts.preprod.commercial_cycle import run_verified_cycle
        job=dict(kind="payment",event_id=self.capture("payment"),email=self.email,
                 period_start=self.start,period_end=self.end,reconciliation_ref="ci-verified-period")
        self.assertEqual(run_verified_cycle(SessionLocal,[job])["jobs"],["review"])
        self.capture("sale")
        self.assertEqual(run_verified_cycle(SessionLocal,[job,job])["jobs"],["queued","duplicate"])

    def test_paid_new_account_atomic_and_duplicate(self):
        self.capture("sale")
        eid=self.capture("payment")
        self.assertEqual(self.paid(eid),"queued")
        self.assertEqual(self.paid(eid),"duplicate")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM users WHERE email=:email"),{"email":self.email}).scalar_one(),0)
        token=self.token()
        self.assertEqual(submit(token["token"]).status_code,200)
        with engine.connect() as conn:
            uid=conn.execute(text("SELECT id FROM users WHERE email=:email"),{"email":self.email}).scalar_one()
            self.assertEqual(conn.execute(text("SELECT credits FROM ia_quota WHERE user_id=:uid AND feature='global'"),{"uid":uid}).scalar_one(),6000000)
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM public.lgd_sio_applied_payments WHERE user_id=:uid"),{"uid":uid}).scalar_one(),1)
            self.assertEqual(conn.execute(text("SELECT activated_user_id FROM public.lgd_sio_pending_grants WHERE email_key=:key"),{"key":self.subject}).scalar_one(),uid)
        self.assertEqual(self.paid(eid),"duplicate")

    def test_cancel_before_activation(self):
        self.capture("sale")
        self.assertEqual(self.paid(self.capture("payment")),"queued")
        self.capture("cancel")
        with self.assertRaises(HTTPException): submit(self.token()["token"])
        self.assertFalse(self.token()["used"])
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM users WHERE email=:email"),{"email":self.email}).scalar_one(),0)

    def test_trial_recovery_same_id_original_window(self):
        from datetime import timedelta
        eid=self.capture("trial")
        self.assertEqual(self.trial(eid),"queued")
        self.assertEqual(self.trial(eid),"already_requested")
        old=self.token()
        with engine.begin() as conn:
            conn.execute(text("UPDATE public.lgd_activation_outbox SET created_at=NOW()-INTERVAL '2 hours' WHERE token_id=:id"),{"id":old["id"]})
            conn.execute(text("UPDATE activation_tokens SET expires_at=NOW()-INTERVAL '1 hour' WHERE id=:id"),{"id":old["id"]})
        with SessionLocal() as db:
            self.assertEqual(self.access.recover_link(db,email=self.email),"queued")
            db.commit()
        new=self.token()
        self.assertEqual(new["id"],old["id"])
        self.assertNotEqual(new["token"],old["token"])
        with self.assertRaises(HTTPException):submit(old["token"])
        with engine.connect() as conn:
            end=conn.execute(text("SELECT ends_at FROM pending_access WHERE email=:email"),{"email":self.email}).scalar_one()
            self.assertEqual(end,self.start.replace(tzinfo=None)+timedelta(days=7))
        self.assertEqual(submit(new["token"]).status_code,200)

    def test_expired_trial_cannot_recover(self):
        self.assertEqual(self.trial(self.capture("trial")),"queued")
        with engine.begin() as conn:
            conn.execute(text("UPDATE pending_access SET starts_at=NOW()-INTERVAL '8 days',ends_at=NOW()-INTERVAL '1 day' WHERE email=:email"),{"email":self.email})
        with SessionLocal() as db:
            with self.assertRaises(HTTPException):self.access.recover_link(db,email=self.email)

    def test_provision_rollback_with_outbox_failure(self):
        eid=self.capture("trial")
        with patch.object(self.access,"_queue_token",side_effect=RuntimeError("ci queue failure")):
            with self.assertRaises(RuntimeError):self.trial(eid)
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM pending_access WHERE email=:email"),{"email":self.email}).scalar_one(),0)
        self.assertEqual(self.trial(eid),"queued")

    def test_trial_pending_converts_to_paid(self):
        self.assertEqual(self.trial(self.capture("trial")),"queued")
        old=self.token()
        self.capture("sale")
        self.assertEqual(self.paid(self.capture("payment")),"queued")
        new=self.token()
        self.assertEqual(new["id"],old["id"])
        self.assertEqual(new["access_type"],"paid")
        self.assertNotEqual(new["token"],old["token"])
        with self.assertRaises(HTTPException):submit(old["token"])
        self.assertEqual(submit(new["token"]).status_code,200)
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("""
                SELECT q.credits FROM ia_quota q JOIN users u ON u.id=q.user_id
                WHERE u.email=:email AND q.feature='global'
            """),{"email":self.email}).scalar_one(),6000000)

    def test_email_dispatch_mocked_once(self):
        # Only the disposable test DB is touched; isolate this scenario's queue.
        with engine.begin() as conn:
            conn.execute(text("""
                UPDATE public.lgd_activation_outbox SET status='obsolete',finished_at=clock_timestamp()
                WHERE status='queued'
            """))
        self.assertEqual(self.trial(self.capture("trial")),"queued")
        token=self.token()
        with patch.dict(os.environ,{"LGD_SIO_ACTIVATION_MAIL_MODE":"send",
              "LGD_SIO_ACTIVATION_FRONTEND_ORIGIN":"https://ci.example.invalid",
              "RESEND_API_KEY":"ci-fake"}), patch.object(self.outbox,"send_activation_email_safely",return_value={"sent":True}) as send:
            self.assertEqual(self.outbox.dispatch_one(SessionLocal),"sent")
            self.assertEqual(self.outbox.dispatch_one(SessionLocal),"empty")
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["to_email"],self.email)
            self.assertIn(token["token"],send.call_args.kwargs["activation_url"])
            self.assertTrue(send.call_args.kwargs["idempotency_key"].startswith("lgd-activation-"))

    def test_email_worker_off_no_provider(self):
        with patch.object(self.outbox,"send_activation_email_safely") as send:
            self.assertEqual(self.outbox.dispatch_one(SessionLocal),"off")
            send.assert_not_called()


class SchemaInitializationPostgresTests(unittest.TestCase):
    def test_exact_inventory_and_manifest(self):
        raw=engine.raw_connection()
        try:
            verify_schema(raw.driver_connection,("lgd_trial_shield_ci","lgd_test"))
            with raw.cursor() as cur:
                cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
                self.assertEqual({r[0] for r in cur.fetchall()},TABLES)
                cur.execute("SELECT COUNT(*) FROM public.lgd_preprod_schema_manifest")
                self.assertEqual(cur.fetchone()[0],9)
        finally:
            raw.rollback()
            raw.close()

    def test_wrong_database_identity_rejected(self):
        raw=engine.raw_connection()
        try:
            with self.assertRaises(SchemaRejected):
                apply_schema(raw.driver_connection,("lgd_trial_shield_test","lgd_test_user"))
        finally:
            raw.close()

    def test_replay_preserves_account_and_quota_rows(self):
        seed("ci-schema-replay@example.invalid","ci-schema-replay")
        self.assertEqual(submit("ci-schema-replay").status_code,200)
        with engine.connect() as conn:
            before=conn.execute(text("SELECT id,email,hashed_password FROM users WHERE email='ci-schema-replay@example.invalid'")).one()
        raw=engine.raw_connection()
        try:
            self.assertEqual(apply_schema(raw.driver_connection,("lgd_trial_shield_ci","lgd_test")),"verified")
        finally:
            raw.close()
        with engine.connect() as conn:
            after=conn.execute(text("SELECT id,email,hashed_password FROM users WHERE email='ci-schema-replay@example.invalid'")).one()
            self.assertEqual(before,after)
            self.assertEqual(conn.execute(text("SELECT credits FROM ia_quota WHERE user_id=:uid AND feature='global'"),{"uid":before[0]}).scalar_one(),150000)


class BusinessApiPostgresTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from preprod_business import build_api,ORIGIN
        self.key="ci-private-access-key"
        self.headers={"X-LGD-Preprod-Key":self.key}
        self.client=TestClient(build_api(self.key,lambda:None))
        self.origin=ORIGIN
        self.env=patch.dict(os.environ,{"LGD_PREPROD_RUNTIME":"business-v1"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_gate_and_route_inventory(self):
        self.assertEqual(self.client.get("/health").json()["mode"],"business_core")
        self.assertEqual(self.client.get("/auth/me").status_code,401)
        self.assertEqual(self.client.get("/auth/me",headers=self.headers).status_code,401)
        self.assertEqual(self.client.get("/health",headers={"Origin":"https://legenerateurdigital.com"}).status_code,403)
        for route in ("/docs","/openapi.json","/auth/pending-access","/auth/subscription/cancel",
                      "/ai-quota/consume","/admin/ia/quotas","/webhooks/systemeio/","/coach-ia/chat"):
            self.assertEqual(self.client.get(route,headers=self.headers).status_code,404)
            self.assertEqual(self.client.post(route,headers=self.headers,json={}).status_code,404)

    def test_b4_diagnostic_private_and_opt_in(self):
        with patch.dict(os.environ, {"LGD_PREPROD_B4":"off"}):
            self.assertNotIn("b4",self.client.get("/health",headers=self.headers).json())
        with patch.dict(os.environ, {"LGD_PREPROD_B4":"rollback-v1"}):
            self.assertNotIn("b4",self.client.get("/health").json())
            self.assertNotIn("b4",self.client.get("/health",headers={"X-LGD-Preprod-Key":"bad"}).json())
            reply=self.client.get("/health",headers=self.headers)
            self.assertEqual(reply.json()["b4"]["trust"],"unverified")
            self.assertIn("no-store",reply.headers["Cache-Control"])

    def test_real_http_activation_login_and_quota(self):
        email="ci-business-api@example.invalid"
        seed(email,"ci-business-api")
        with patch.dict(os.environ,{"LGD_TRIAL_SHIELD_MODE":"observe","LGD_SIO_V2_APPLY_MODE":"off"}):
            result=self.client.post("/auth/activate-token",headers=self.headers,json={"token":"ci-business-api"})
            self.assertEqual(result.status_code,200)
            result=self.client.post("/auth/consume-token",headers=self.headers,
                json={"token":"ci-business-api","password":"ci-test-password"})
            self.assertEqual(result.status_code,200)
        result=self.client.post("/auth/login",headers=self.headers,json={"email":email,"password":"ci-test-password"})
        self.assertEqual(result.status_code,200)
        auth=dict(self.headers,Authorization="Bearer "+result.json()["access_token"])
        self.assertEqual(result.json()["user"]["plan"],"azur")
        me=self.client.get("/auth/me",headers=auth)
        self.assertEqual(me.status_code,200)
        self.assertEqual(me.json()["plan"],"azur")
        status=self.client.get("/ai-quota/status",headers=auth)
        self.assertEqual(status.status_code,200)
        self.assertEqual(status.json()["base_plan"],"azur")
        self.assertEqual(status.json()["monthly_limit"],150000)
        self.assertEqual(status.json()["daily_limit"],20000)
        self.assertEqual(self.client.get("/ai-quota/global",headers=auth).status_code,200)
        with patch.dict(os.environ,{"LGD_ADMIN_KEY":"a"*64}):
            self.assertEqual(self.client.get("/admin/trial-shield/access",headers=dict(auth,**{"X-LGD-Admin-Key":"a"*64})).status_code,403)
        with engine.begin() as conn:
            conn.execute(text("UPDATE users SET is_active=FALSE WHERE email=:email"),{"email":email})
        self.assertEqual(self.client.get("/ai-quota/status",headers=auth).status_code,401)


class B2RollbackTests(unittest.TestCase):
    def test_isolation_failure_and_replay(self):
        import preprod_b2 as b2
        import secrets
        env = {"LGD_PREPROD_RUNTIME":"business-v1", "LGD_TRIAL_SHIELD_MODE":"observe",
               "LGD_SIO_V2_APPLY_MODE":"internal","LGD_SIO_V2_MODE":"off",
               "LGD_SIO_V2_IDENTITY_SECRET":secrets.token_hex(32),
               "LGD_TRIAL_SHIELD_HMAC_SECRET":secrets.token_hex(32)}
        def counts():
            with engine.connect() as conn:
                return tuple(conn.exec_driver_sql("SELECT count(*) FROM public."+name).scalar_one()
                             for name in sorted(TABLES))
        original = b2._exercise
        reached = []
        def fail_after_activation(db, case, email):
            uid = original(db,case,email)
            if case=="A":
                reached.append(case)
                raise RuntimeError("forced after activation commit")
            return uid
        with patch.dict(os.environ,env):
            initial = counts()
            with patch.object(b2,"_exercise",side_effect=fail_after_activation) as exercise, patch("builtins.print"):
                with self.assertRaises(b2.CaseFailure):
                    b2.run_cases(engine,None)
                self.assertEqual(exercise.call_count,1)
                self.assertEqual(reached, ["A"])
            self.assertEqual(counts(),initial)
            for _ in range(2):
                b2.run_cases(engine,None)
                self.assertEqual(counts(),initial)


class B3RollbackTests(unittest.TestCase):
    def test_decisions_replay_and_restoration(self):
        import secrets
        import preprod_b3 as suite
        from services import turnstile_service as turnstile
        provider = turnstile.requests
        env = {"LGD_PREPROD_RUNTIME":"business-v1","LGD_TRIAL_SHIELD_MODE":"observe",
               "LGD_TRIAL_TURNSTILE_MODE":"off","LGD_SIO_V2_APPLY_MODE":"internal",
               "LGD_SIO_V2_IDENTITY_SECRET":secrets.token_hex(32),
               "LGD_TRIAL_SHIELD_HMAC_SECRET":secrets.token_hex(32)}
        def counts():
            with engine.connect() as conn:
                return tuple(conn.exec_driver_sql("SELECT count(*) FROM public."+name).scalar_one()
                             for name in sorted(TABLES))
        original = suite._case
        reached = []
        def fail(db,case,*args):
            original(db,case,*args)
            reached.append(case)
            raise RuntimeError("controlled failure")
        with patch.dict(os.environ,env):
            initial = counts()
            with patch.object(suite,"_case",side_effect=fail), patch("builtins.print"):
                with self.assertRaises(suite.CaseFailure):
                    suite.run_cases(engine,None)
            self.assertEqual(reached,["first"])
            for index in range(3):
                if index:
                    suite.run_cases(engine,None)
                self.assertEqual(counts(),initial)
                self.assertIs(turnstile.requests,provider)
                self.assertEqual(os.environ["LGD_TRIAL_SHIELD_MODE"],"observe")
                self.assertFalse(turnstile.required_for_trial())


class B4RollbackTests(unittest.TestCase):
    def test_shared_network_rollback_and_replay(self):
        import secrets
        import preprod_b4 as suite
        env = {"LGD_PREPROD_RUNTIME":"business-v1","LGD_TRIAL_SHIELD_MODE":"observe",
               "LGD_TRIAL_TURNSTILE_MODE":"off","LGD_TRIAL_SHIELD_IP_MODE":"off",
               "LGD_TRIAL_SHIELD_HMAC_SECRET":secrets.token_hex(32)}
        def counts():
            with engine.connect() as conn:
                return tuple(conn.exec_driver_sql("SELECT count(*) FROM public."+name).scalar_one()
                             for name in sorted(TABLES))
        with patch.dict(os.environ,env):
            initial = counts()
            before = (suite.decisions.assess,suite.turnstile.requests,dict(os.environ))
            with patch.object(suite,"_network",side_effect=RuntimeError("controlled")) as fail, patch("builtins.print"):
                with self.assertRaises(suite.CaseFailure):
                    suite.run_cases(engine,None)
                fail.assert_called_once()
            for index in range(3):
                if index:
                    suite.run_cases(engine,None)
                self.assertEqual(initial,counts())
                self.assertEqual(before,(suite.decisions.assess,suite.turnstile.requests,dict(os.environ)))


class B5Tests(unittest.TestCase):
    def test_synthetic_activation_rollback(self):
        import secrets
        import preprod_b5 as b5
        from services import turnstile_service as ts
        env = {"LGD_PREPROD_RUNTIME":"business-v1","LGD_TRIAL_SHIELD_MODE":"observe",
               "LGD_TRIAL_TURNSTILE_MODE":"off","LGD_TRIAL_SHIELD_IP_MODE":"off",
               "LGD_SIO_V2_APPLY_MODE":"internal","LGD_SIO_V2_IDENTITY_SECRET":secrets.token_hex(32),
               "LGD_TRIAL_SHIELD_HMAC_SECRET":secrets.token_hex(32)}
        widget = b5.Widget("x"*23,"y"*35,"synthetic")
        def counts():
            with engine.connect() as conn:
                return tuple(conn.exec_driver_sql("SELECT count(*) FROM public."+name).scalar_one()
                             for name in sorted(TABLES))
        with patch.dict(os.environ,env):
            initial=counts()
            for valid in (False,True,True):
                with patch.object(b5.Widget,"validate",return_value=dict(
                        success=valid,hostname=b5.HOST,action=ts.ACTION)) as validate:
                    if valid:
                        b5.exercise(engine,None,widget,secrets.token_hex(32))
                    else:
                        with self.assertRaises(HTTPException) as exc:
                            b5.exercise(engine,None,widget,secrets.token_hex(32))
                        self.assertEqual(exc.exception.status_code,400)
                    validate.assert_called_once()
                self.assertIsNone(ts._test_widget.get())
                self.assertFalse(ts.required_for_trial())
                self.assertEqual(counts(),initial)


class B6Tests(unittest.TestCase):
    def test_vercel_journey(self):
        import secrets
        import preprod_b6 as b6
        from services import turnstile_service as ts
        env = {"LGD_PREPROD_RUNTIME":"business-v1","LGD_TRIAL_SHIELD_MODE":"observe",
               "LGD_TRIAL_TURNSTILE_MODE":"off","LGD_TRIAL_SHIELD_IP_MODE":"off",
               "LGD_SIO_V2_APPLY_MODE":"internal","LGD_SIO_V2_IDENTITY_SECRET":secrets.token_hex(32),
               "LGD_TRIAL_SHIELD_HMAC_SECRET":secrets.token_hex(32)}
        gate=b6.Gate(lambda:b6.Journey(engine,None,"x"*23,"y"*35))
        def counts():
            with engine.connect() as conn:
                return tuple(conn.exec_driver_sql("SELECT count(*) FROM public."+name).scalar_one()
                             for name in sorted(TABLES))
        with patch.dict(os.environ,env):
            initial=counts()
            for valid in (False,True,True):
                code=gate.start()["code"]
                key=gate.run(code,"exchange",{})["session"]
                with self.assertRaises(HTTPException):
                    gate.run(code,"exchange",{})
                with self.assertRaises(HTTPException):
                    gate.run(key,"dashboard",{})
                pwd=secrets.token_hex(12)
                with patch.object(b6.Widget,"validate",return_value=dict(
                        success=True,hostname=b6.HOST if valid else "wrong.invalid",action=ts.ACTION)):
                    if not valid:
                        with self.assertRaises(HTTPException):
                            gate.run(key,"activate",dict(password=pwd,proof="bad"))
                        self.assertEqual(counts(),initial)
                        continue
                    self.assertTrue(gate.run(key,"activate",dict(password=pwd,proof=secrets.token_hex(32)))["activated"])
                self.assertIsNone(ts._test_widget.get())
                with self.assertRaises(HTTPException):
                    gate.run(key,"login",dict(password="bad"))
                self.assertTrue(gate.run(key,"login",dict(password=pwd))["authenticated"])
                self.assertEqual(gate.run(key,"dashboard",{})["monthly_remaining"],150000)
                self.assertEqual(gate.run(key,"dashboard",{})["daily_remaining"],20000)
                final=gate.run(key,"expire",{})
                self.assertTrue(final["preserved"] and final["denied"] and final["rollback"])
                self.assertEqual(final["available"],0)
                with self.assertRaises(HTTPException):
                    gate.run(key,"expire",{})
                self.assertEqual(counts(),initial)
            gate.run(gate.start()["code"],"exchange",{})
            gate.timeout(gate.current)
            self.assertIsNone(gate.current)
            self.assertEqual(counts(),initial)


class B714CandidateJournalTests(unittest.TestCase):
    def test_atomic_candidate_replay_and_conflicts(self):
        from dataclasses import replace
        from scripts.preprod.stripe_reconciliation_candidate import Candidate
        from scripts.preprod import stripe_candidate_journal as journal
        first=Candidate("sio_fixture",1,2,3,3309684,"acct_fixture","ch_first","pi_first",
                        "in_first","inpay_first","sub_fixture","si_fixture","price_fixture",
                        1797076800,1799755200,6700,0,6700)
        with engine.begin() as conn:
            journal.create_journal(conn)
            before=tuple(conn.exec_driver_sql("SELECT count(*) FROM public."+name).scalar_one()
                         for name in sorted(TABLES))
        try:
            def write(c):
                with engine.begin() as conn:
                    return journal.stage(conn,c)
            barrier=Barrier(2)
            def concurrent():
                barrier.wait(timeout=10)
                return write(first)
            with ThreadPoolExecutor(max_workers=2) as pool:
                a=pool.submit(concurrent)
                b=pool.submit(concurrent)
                self.assertEqual(sorted([a.result(timeout=20),b.result(timeout=20)]),["duplicate","staged"])
            self.assertEqual(write(replace(first,sio_payment=9)), "review")
            later=replace(first,sio_payment=2,charge="ch_next",intent="pi_next",
                          invoice="in_next",invoice_payment="inpay_next",start=first.end,end=1802433600)
            self.assertEqual(write(replace(later,start=first.start,end=first.end)), "review")
            self.assertEqual(write(replace(later,start=first.end-1)), "review")
            self.assertEqual(write(replace(later,charge=first.charge)), "review")
            self.assertEqual(write(replace(later,subscription="sub_other")), "review")
            self.assertEqual(write(later), "staged")
            self.assertEqual(write(later), "duplicate")
            with engine.begin() as conn:
                self.assertEqual(conn.execute(text("SELECT count(*) FROM lgd_bis4_ci.candidates")).scalar_one(),2)
                self.assertEqual(before,tuple(conn.exec_driver_sql("SELECT count(*) FROM public."+name).scalar_one()
                                            for name in sorted(TABLES)))
        finally:
            with engine.begin() as conn:
                journal.drop_journal(conn)


class B73BusinessAssetsTests(unittest.TestCase):
    def test_asset_integrity_isolation_and_access_expiry(self):
        import io
        import json
        from fastapi import UploadFile
        from sqlalchemy.orm import Session
        from routes import business_assets as assets
        from models.coach_profile_model import CoachProfile
        from services.ai_generation_access import require_generation_access
        from services.user_entitlements import set_base_plan

        # Actual route handlers; provider transport replaced with a strict fake.
        # All SQL writes below (except the ordinary CI account seeds) roll back.
        class FakeR2:
            def __init__(self):
                self.objects={}
                self.calls=[]
            def put_object(self, *, Bucket, Key, Body, ContentType):
                assert Bucket=="ci-only" and Key.startswith("business/")
                self.calls.append(("put",Key))
                self.objects[Key]=bytes(Body)
            def get_object(self, *, Bucket, Key):
                assert Bucket=="ci-only"
                self.calls.append(("get",Key))
                return {"Body":io.BytesIO(self.objects[Key])}
            def delete_object(self, *, Bucket, Key):
                assert Bucket=="ci-only"
                self.calls.append(("delete",Key))
                self.objects.pop(Key,None)

        emails=("ci-b73-a@example.invalid","ci-b73-b@example.invalid")
        for email,token,plan in zip(emails,("ci-b73-a","ci-b73-b"),("trial","pro")):
            seed(email,token,plan)
            with patch.dict(os.environ,{"LGD_SIO_V2_APPLY_MODE":"off"}):
                self.assertEqual(submit(token).status_code,200)
        fake=FakeR2()
        with engine.connect() as conn:
            outer=conn.begin()
            try:
                self.assertEqual(conn.execute(text("SELECT current_database(),current_user")).one(),
                                 ("lgd_trial_shield_ci","lgd_test"))
                uids=[conn.execute(text("SELECT id FROM public.users WHERE email=:email"),
                                  {"email":email}).scalar_one() for email in emails]
                a,b=({"id":uid} for uid in uids)
                conn.execute(text("CREATE SCHEMA lgd_b73_ci"))
                conn.execute(text("SET LOCAL search_path TO lgd_b73_ci, public"))
                CoachProfile.__table__.create(bind=conn)
                profiles=[{"coach_v2":{"context":{"startedAtISO":"2026-12-01T12:00:00Z"}},
                           "alex_conversation_v1":{"messages":[{"text":"CI conversation "+str(uid)}]},
                           "alex_business_project":{"business_memory_v4":{"deliverables":{"draft":"CI draft "+str(uid)}}}}
                          for uid in uids]
                for uid,profile in zip(uids,profiles):
                    conn.execute(text("""INSERT INTO coach_profiles(user_id,profile_json,created_at,updated_at)
                                         VALUES (:uid,:profile,now(),now())"""),
                                 {"uid":uid,"profile":json.dumps(profile)})
                with patch.object(assets,"_client",return_value=(fake,"ci-only")), patch.dict(
                        os.environ,{"LGD_SIO_V2_APPLY_MODE":"off"}):
                    def call(fn,user,**kwargs):
                        with Session(bind=conn,join_transaction_mode="create_savepoint",
                                     expire_on_commit=False) as db:
                            return fn(db=db,user=user,**kwargs)
                    def deny(fn,user,code,**kwargs):
                        count=len(fake.calls)
                        with self.assertRaises(HTTPException) as ctx:
                            call(fn,user,**kwargs)
                        self.assertEqual(ctx.exception.status_code,code)
                        self.assertEqual(len(fake.calls),count)
                    def snapshot():
                        return (
                            conn.execute(text("SELECT to_jsonb(p) FROM coach_profiles p ORDER BY user_id")).scalars().all(),
                            conn.execute(text("SELECT to_jsonb(a) FROM business_assets a ORDER BY id")).scalars().all(),
                            conn.execute(text("SELECT to_jsonb(m) FROM business_document_memory m ORDER BY asset_id")).scalars().all(),
                            dict(fake.objects))
                    from uuid import UUID
                    ids=[]
                    payloads=[b"Business document A",b"Business document B"]
                    for user,payload in zip((a,b),payloads):
                        result=call(assets.upload_asset,user,file=UploadFile(
                            filename="document.txt",file=io.BytesIO(payload)))
                        aid=UUID(result["id"])
                        ids.append(aid)
                        self.assertEqual(result["state"],"ready")
                        self.assertEqual(call(assets.download_asset,user,asset_id=aid).body,payload)
                        extracted=json.loads(call(assets.extract_asset,user,asset_id=aid).body)
                        self.assertFalse(extracted["memory_hit"])
                        self.assertEqual(extracted["text"],payload.decode())
                    before=snapshot()
                    for user,own,other in ((a,ids[0],ids[1]),(b,ids[1],ids[0])):
                        self.assertEqual([x["id"] for x in call(assets.list_assets,user)["items"]],[str(own)])
                        for fn in (assets.download_asset,assets.extract_asset,assets.delete_asset):
                            deny(fn,user,404,asset_id=other)
                    self.assertEqual(snapshot(),before)
                    # Verify the real generation policy before and after the state changes.
                    with Session(bind=conn,join_transaction_mode="create_savepoint") as db:
                        for uid in uids:
                            self.assertTrue(require_generation_access(db,uid)["allowed"])
                    conn.execute(text("UPDATE public.pending_access SET ends_at=(now() AT TIME ZONE 'UTC')-interval '1 hour' WHERE email=:email"),
                                 {"email":emails[0]})
                    with Session(bind=conn,join_transaction_mode="create_savepoint") as db:
                        set_base_plan(db,user_id=uids[1],base_plan="canceled",source="ci_b73")
                        db.commit()
                    with Session(bind=conn,join_transaction_mode="create_savepoint") as db:
                        for uid,reason in zip(uids,("TRIAL_EXPIRED","SUBSCRIPTION_INACTIVE")):
                            with self.assertRaises(HTTPException) as ctx:
                                require_generation_access(db,uid)
                            self.assertEqual(ctx.exception.status_code,402)
                            self.assertEqual(ctx.exception.detail["code"],reason)
                    for user,aid,payload in zip((a,b),ids,payloads):
                        response=call(assets.download_asset,user,asset_id=aid)
                        self.assertEqual(response.body,payload)
                        self.assertEqual(response.headers["cache-control"],"private, no-store")
                        extracted=json.loads(call(assets.extract_asset,user,asset_id=aid).body)
                        self.assertTrue(extracted["memory_hit"])
                        self.assertEqual(extracted["text"],payload.decode())
                    self.assertEqual(snapshot(),before)
                    # Fail closed on corrupted object; do not mutate saved metadata.
                    key=assets.asset_key(uids[0],ids[0])
                    fake.objects[key]=b"corrupt"
                    with self.assertRaises(HTTPException) as ctx:
                        call(assets.download_asset,a,asset_id=ids[0])
                    self.assertEqual(ctx.exception.status_code,503)
                    fake.objects[key]=payloads[0]
                    self.assertEqual(snapshot(),before)
                    # Explicit owner deletion is distinct from subscription expiry.
                    self.assertTrue(call(assets.delete_asset,b,asset_id=ids[1])["ok"])
                    self.assertEqual(call(assets.download_asset,a,asset_id=ids[0]).body,payloads[0])
                    self.assertEqual(conn.execute(text("SELECT count(*) FROM business_document_memory")).scalar_one(),1)
            finally:
                outer.rollback()
        with engine.connect() as conn:
            self.assertIsNone(conn.execute(text("SELECT to_regnamespace('lgd_b73_ci')")).scalar_one())


class B73CoachMemoryTests(unittest.TestCase):
    def test_scoped_archive_acquis_drafts_and_entitlement_transitions(self):
        import asyncio
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from sqlalchemy.orm import Session
        from routes import coach_ia as coach, coach_profile as profile_routes, library
        from models.coach_profile_model import CoachProfile
        from models.library_item_model import LibraryItem
        from schemas.coach_profile_schema import CoachProfileReplaceIn
        from services.alex_conversation_service import AlexConversationArchive, append_exchange, consolidated_acquis
        from services.ai_generation_access import require_generation_access
        from services.user_entitlements import set_base_plan

        emails=("ci-b73-memory-a@example.invalid","ci-b73-memory-b@example.invalid")
        for email,token,plan in zip(emails,("ci-b73-memory-a","ci-b73-memory-b"),("trial","pro")):
            seed(email,token,plan)
            with patch.dict(os.environ,{"LGD_SIO_V2_APPLY_MODE":"off"}):
                self.assertEqual(submit(token).status_code,200)
        with engine.connect() as conn, TemporaryDirectory(prefix="lgd-b73-ci-") as tmp:
            outer=conn.begin()
            try:
                self.assertEqual(conn.execute(text("SELECT current_database(),current_user")).one(),
                                 ("lgd_trial_shield_ci","lgd_test"))
                uids=[conn.execute(text("SELECT id FROM public.users WHERE email=:email"),
                                  {"email":email}).scalar_one() for email in emails]
                conn.execute(text("CREATE SCHEMA lgd_b73_memory_ci"))
                conn.execute(text("SET LOCAL search_path TO lgd_b73_memory_ci, public"))
                for table in (CoachProfile.__table__,AlexConversationArchive.__table__,LibraryItem.__table__):
                    table.create(bind=conn)
                with patch.dict(os.environ,{"LGD_SIO_V2_APPLY_MODE":"off"}), patch.object(
                    library,"UPLOADS_DIR",Path(tmp)), patch.object(
                    library,"_abs_path_from_file_url",side_effect=lambda url:Path(tmp)/Path(url).name):
                    def run(fn,**kwargs):
                        with Session(bind=conn,join_transaction_mode="create_savepoint",
                                     expire_on_commit=False) as db:
                            return fn(db=db,**kwargs)
                    def save(uid,data):
                        with Session(bind=conn,join_transaction_mode="create_savepoint",
                                     expire_on_commit=False) as db:
                            return asyncio.run(library.save_draft(payload={"kind":"lgd_formaction_v1",
                                "title":"CI draft","data":data},db=db,current_user={"id":uid}))
                    def archive(uid,q="",before=None,limit=50):
                        return run(coach.get_my_conversation_archive,current_user={"id":uid},
                                   q=q,before=before,limit=limit)
                    def snapshot():
                        return tuple(conn.execute(text("SELECT to_jsonb(t) FROM "+table+" t ORDER BY id")).scalars().all()
                                     for table in ("coach_profiles","alex_conversation_archive","library_items"))
                    drafts=[]
                    for index,uid in enumerate(uids):
                        tag=("Alpha","Bravo")[index]
                        scope="2026-12-0"+str(index+1)+"T12:00:00Z"
                        offer="CI offer "+tag
                        initial={"coach_v2":{"context":{"startedAtISO":scope,"offerDescription":offer}},
                                 "alex_business_project":{"offerDescription":offer,
                                    "business_memory_v4":{"deliverables":{},"decisions":{},"revision":0}}}
                        run(profile_routes.replace_my_profile,user={"id":uid},
                            payload=CoachProfileReplaceIn(profile=initial))
                        identity={"_conversation_project_scope":scope,"offerDescription":offer}
                        run(append_exchange,user_id=uid,message="Préparer le sommaire "+tag,
                            answer="Sommaire initial "+tag,project_changed=True,active_project=identity)
                        run(append_exchange,user_id=uid,message="Le sommaire me convient.",
                            answer="Décision enregistrée "+tag,active_project=identity)
                        run(append_exchange,user_id=uid,message="Je choisis le canal "+tag,
                            answer="Canal noté "+tag,active_project=identity,memory_candidates=[
                                {"kind":"decisions","status":"decided","title":"Canal "+tag,
                                 "content":"Canal "+tag,"evidence":"Je choisis le canal "+tag}])
                        for n in range(11):
                            run(append_exchange,user_id=uid,message="Question "+tag+" "+str(n),
                                answer="Réponse "+tag+" "+str(n),active_project=identity)
                        user={"id":uid}
                        current=run(coach.get_my_conversation,current_user=user)["messages"]
                        self.assertEqual(len(current),20)
                        self.assertNotIn("Sommaire initial "+tag,[m["content"] for m in current])
                        all_messages=archive(uid)["messages"]
                        self.assertEqual(len(all_messages),28)
                        self.assertIn("Sommaire initial "+tag,[m["content"] for m in all_messages])
                        self.assertEqual(len({m["id"] for m in all_messages}),28)
                        first=archive(uid,limit=7)
                        second=archive(uid,before=first["next_cursor"],limit=50)
                        self.assertEqual(len(first["messages"])+len(second["messages"]),28)
                        self.assertFalse({m["id"] for m in first["messages"]}&{m["id"] for m in second["messages"]})
                        self.assertEqual(len(archive(uid,q="sommaire initial "+tag)["messages"]),1)
                        self.assertEqual(archive(uid,q="Sommaire initial "+("Bravo","Alpha")[index])["messages"],[])
                        before=run(profile_routes.get_my_profile,user=user).profile
                        project=before["alex_business_project"]
                        view=consolidated_acquis(project,scope,before["alex_conversation_v1"])
                        self.assertTrue(any("accepted" in x["observed_statuses"] for x in view["items"]))
                        self.assertTrue(any(x["kind"]=="decisions" for x in view["items"]))
                        self.assertEqual(consolidated_acquis(project,"different-scope")["items"],[])
                        # Legacy full snapshot missing the V4 section must preserve it.
                        after=run(profile_routes.replace_my_profile,user=user,payload=CoachProfileReplaceIn(
                            profile={"coach_v2":before["coach_v2"],"alex_business_project":{"offerDescription":offer}})).profile
                        for key in ("alex_conversation_v1","alex_business_project"):
                            self.assertEqual(after[key],before[key])
                        data={"kind":"lgd_formaction_v1","universeId":"ci","skill":"draft","content":"Livrable "+tag}
                        item=save(uid,data)
                        self.assertEqual(save(uid,data)["id"],item["id"])
                        drafts.append((item["id"],data))
                    # Simulate disappearance of local Render files; DB JSON is authoritative.
                    for file in Path(tmp).iterdir():
                        file.unlink()
                    def check_reads():
                        for idx,uid in enumerate(uids):
                            own,data=drafts[idx]
                            other=drafts[1-idx][0]
                            self.assertEqual(json.loads(run(library.get_raw,item_id=own,current_user={"id":uid}).body),data)
                            with self.assertRaises(HTTPException) as ctx:
                                run(library.get_raw,item_id=other,current_user={"id":uid})
                            self.assertEqual(ctx.exception.status_code,404)
                            self.assertEqual(len(archive(uid)["messages"]),28)
                            project=run(profile_routes.get_my_business_project,user={"id":uid})["alex_business_project"]
                            self.assertEqual(project["offerDescription"],"CI offer "+("Alpha","Bravo")[idx])
                    check_reads()
                    before=snapshot()
                    def access(expect_allowed, reasons=None):
                        with Session(bind=conn,join_transaction_mode="create_savepoint") as db:
                            for idx,uid in enumerate(uids):
                                if expect_allowed:
                                    self.assertTrue(require_generation_access(db,uid)["allowed"])
                                else:
                                    with self.assertRaises(HTTPException) as ctx:
                                        require_generation_access(db,uid)
                                    self.assertEqual(ctx.exception.status_code,402)
                                    self.assertEqual(ctx.exception.detail["code"],reasons[idx])
                    access(True)
                    conn.execute(text("UPDATE public.pending_access SET ends_at=(now() AT TIME ZONE 'UTC')-interval '1 hour' WHERE email=:email"),
                                 {"email":emails[0]})
                    def plan(uid,value):
                        with Session(bind=conn,join_transaction_mode="create_savepoint") as db:
                            set_base_plan(db,user_id=uid,base_plan=value,source="ci_b73_memory")
                            db.commit()
                    plan(uids[1],"canceled")
                    access(False,("TRIAL_EXPIRED","SUBSCRIPTION_INACTIVE"))
                    check_reads()
                    self.assertEqual(snapshot(),before)
                    # Simulated entitlement reactivation, not a provider payment.
                    for uid in uids:
                        plan(uid,"pro")
                    access(True)
                    check_reads()
                    self.assertEqual(snapshot(),before)
            finally:
                outer.rollback()
        with engine.connect() as conn:
            self.assertIsNone(conn.execute(text("SELECT to_regnamespace('lgd_b73_memory_ci')")).scalar_one())


class B73MemoryWriteSafetyTests(unittest.TestCase):
    def test_concurrent_profile_updates_and_history_contract(self):
        import json
        from sqlalchemy.orm import Session
        from models.coach_profile_model import CoachProfile
        from models.content_history_model import ContentHistory
        from services.coach_profile_service import write_profile_patch, write_profile_replace, patch_business_project, read_profile
        from services.alex_conversation_service import AlexConversationArchive, append_exchange
        from routes.content_history import list_history

        emails=("ci-b73bis-a@example.invalid","ci-b73bis-b@example.invalid")
        for email,token in zip(emails,("ci-b73bis-a","ci-b73bis-b")):
            seed(email,token)
            with patch.dict(os.environ,{"LGD_SIO_V2_APPLY_MODE":"off"}):
                self.assertEqual(submit(token).status_code,200)
        with engine.begin() as conn:
            self.assertEqual(conn.execute(text("SELECT current_database(),current_user")).one(),
                             ("lgd_trial_shield_ci","lgd_test"))
            uids=[conn.execute(text("SELECT id FROM public.users WHERE email=:email"),
                               {"email":email}).scalar_one() for email in emails]
            conn.execute(text("CREATE SCHEMA lgd_b73bis_ci"))
            conn.execute(text("SET LOCAL search_path TO lgd_b73bis_ci, public"))
            for table in (CoachProfile.__table__,AlexConversationArchive.__table__,ContentHistory.__table__):
                table.create(bind=conn)
        def run(fn,*args,**kwargs):
            with engine.connect() as conn:
                # The connection owns the schema setting. A rollback on exit
                # prevents a test search path from leaking through the pool.
                conn.execute(text("SET search_path TO lgd_b73bis_ci, public"))
                with Session(bind=conn,join_transaction_mode="create_savepoint",expire_on_commit=False) as db:
                    result=fn(db,*args,**kwargs)
                    db.commit()
                conn.commit()
                conn.execute(text("RESET search_path"))
                conn.commit()
                return result
        try:
            uid,other=uids
            scope="2026-12-01T12:00:00Z"
            initial={"coach_v2":{"context":{"startedAtISO":scope,"offerDescription":"CI offer"}},
                     "alex_business_project":{"offerDescription":"CI offer","business_memory_v4":{}}}
            run(write_profile_replace,uid,initial)
            identity={"_conversation_project_scope":scope,"offerDescription":"CI offer"}
            run(append_exchange,uid,"Préparer le sommaire","Sommaire CI",project_changed=True,active_project=identity)
            run(append_exchange,uid,"Le sommaire me convient.","Noté",active_project=identity)
            stale=run(read_profile,uid)
            original=stale["alex_business_project"]["business_memory_v4"]
            self.assertTrue(original["deliverables"])
            run(write_profile_patch,uid,{"alex_conversation_v1":None,"alex_business_project":{"business_memory_v4":None}})
            run(write_profile_replace,uid,{"coach_v2":stale["coach_v2"],
                   "alex_conversation_v1":{"messages":[]},"alex_business_project":{"business_memory_v4":{}}})
            after=run(read_profile,uid)
            self.assertEqual(after["alex_business_project"]["business_memory_v4"],original)
            self.assertEqual(after["alex_conversation_v1"],stale["alex_conversation_v1"])
            barrier=Barrier(2)
            def mission():
                barrier.wait(timeout=10)
                run(patch_business_project,uid,{"business_memory_v4":{"mission_results":{
                    "mission_ci":{"source":"user_feedback","status":"in_progress","title":"CI"}}}})
            def exchange():
                barrier.wait(timeout=10)
                run(append_exchange,uid,"Question CI","Réponse CI",active_project=identity)
            with ThreadPoolExecutor(max_workers=2) as pool:
                a=pool.submit(mission)
                b=pool.submit(exchange)
                a.result(timeout=30)
                b.result(timeout=30)
            final=run(read_profile,uid)
            memory=final["alex_business_project"]["business_memory_v4"]
            self.assertEqual(memory["deliverables"],original["deliverables"])
            self.assertEqual(memory["mission_results"]["mission_ci"]["title"],"CI")
            self.assertEqual(final["alex_conversation_v1"]["messages"][-1]["content"],"Réponse CI")
            run(patch_business_project,uid,{"business_memory_v4":{"revision":0,"deliverables":None,
                "mission_results":{"mission_ci":{"source":"user_feedback","status":"declared_completed","title":"overwrite"}}}})
            again=run(read_profile,uid)["alex_business_project"]["business_memory_v4"]
            self.assertEqual(again["mission_results"],memory["mission_results"])
            self.assertEqual(again["deliverables"],memory["deliverables"])
            self.assertGreater(again["revision"],memory["revision"])
            self.assertEqual(run(read_profile,other),{})
            def seed_history(db):
                for owner,action,payload in ((uid,"post",'{"prompt":"CI"}'),(uid,"legacy","raw text"),
                                             (uid,"empty",None),(other,"private",'{"hidden":true}')):
                    db.add(ContentHistory(user_id=owner,action=action,payload=payload))
            run(seed_history)
            def history(db,owner):
                return [r.model_dump() for r in list_history(db=db,user={"id":owner})]
            rows={r["content_type"]:r["payload"] for r in run(history,uid)}
            self.assertEqual(rows,{"post":{"prompt":"CI"},"legacy":{"raw":"raw text"},"empty":{}})
            self.assertEqual(len(run(history,other)),1)
        finally:
            with engine.begin() as conn:
                conn.execute(text("DROP TABLE lgd_b73bis_ci.content_history"))
                conn.execute(text("DROP TABLE lgd_b73bis_ci.alex_conversation_archive"))
                conn.execute(text("DROP TABLE lgd_b73bis_ci.coach_profiles"))
                conn.execute(text("DROP SCHEMA lgd_b73bis_ci"))


class B73C2StorageIntegrationTests(unittest.TestCase):
    def test_committed_lifecycle_with_scoped_provider(self):
        from scripts.preprod.r2_business_integration import exercise
        sys.path.insert(0,str(ROOT / 'tests'))
        from test_r2_business_scope import MemoryProvider
        provider=MemoryProvider()
        exercise(engine,provider.factory)
        self.assertEqual(provider.objects,{})
        self.assertGreater(provider.clients,10)


class B73C2HostedHttpTests(unittest.TestCase):
    def test_http_identity_lifecycle_and_isolation(self):
        import io,json
        from uuid import uuid4
        from fastapi.testclient import TestClient
        import preprod_business as runtime
        import preprod_business_schema as bs
        from preprod_business_assets import MAX_REQUEST
        from services.auth_service import create_access_token
        from routes import business_assets as assets
        from preprod_r2_runtime import BUCKET
        from services.user_entitlements import set_base_plan

        class Storage:
            def __init__(self):
                self.objects={}
                self.calls=0
            def put_object(self,*,Bucket,Key,Body,ContentType):
                assert Bucket==BUCKET and Key not in self.objects
                self.calls+=1
                self.objects[Key]=Body
            def get_object(self,*,Bucket,Key):
                assert Bucket==BUCKET
                self.calls+=1
                return {"Body":io.BytesIO(self.objects[Key])}
            def delete_object(self,*,Bucket,Key):
                assert Bucket==BUCKET
                self.calls+=1
                self.objects.pop(Key,None)
        provider=Storage()
        raw=engine.raw_connection()
        try:
            self.assertEqual(bs.install(raw.driver_connection,("lgd_trial_shield_ci","lgd_test")),"installed")
        finally:
            raw.close()
        uids=[]
        emails=["lgd-r2-"+uuid4().hex+"@example.invalid" for _ in range(2)]+["non-synthetic-"+uuid4().hex+"@example.invalid"]
        try:
            with engine.begin() as conn:
                for email in emails:
                    uid=conn.execute(text("INSERT INTO public.users(email,full_name) VALUES (:email,'Synthetic TEST') RETURNING id"),dict(email=email)).scalar_one()
                    uids.append(uid)
                    conn.execute(text("INSERT INTO public.user_plan_state(user_id,base_plan) VALUES (:uid,'pro')"),dict(uid=uid))
                    profile={"coach_v2":{"context":{"startedAtISO":"2026-12-13T00:00:00Z"}}}
                    conn.execute(text("INSERT INTO lgd_preprod_business.coach_profiles(user_id,profile_json,created_at,updated_at) VALUES (:uid,:p,now(),now())"),dict(uid=uid,p=json.dumps(profile)))
            headers=[{"X-LGD-Preprod-Key":"test-key","Authorization":"Bearer "+create_access_token({"sub":str(uid),"user_id":uid,"email":email})} for uid,email in zip(uids,emails)]
            def app():
                return runtime.build_api("test-key",lambda:None,storage=provider,storage_engine=engine)
            ids=[]
            with patch.dict(os.environ,{"LGD_PREPROD_RUNTIME":"business-v1","LGD_PREPROD_B5":"off","LGD_PREPROD_B6":"off"}):
                with TestClient(runtime.build_api("test-key",lambda:None)) as off:
                    self.assertEqual(off.get("/business-assets",headers=headers[0]).status_code,404)
                with TestClient(app()) as client:
                    self.assertEqual(client.get("/health").json()["business_storage"],"ready")
                    self.assertEqual(client.get("/business-assets").status_code,401)
                    self.assertEqual(client.get("/business-assets",headers={"X-LGD-Preprod-Key":"test-key"}).status_code,401)
                    self.assertEqual(client.get("/business-assets",headers=headers[2]).status_code,403)
                    self.assertEqual(client.get("/business-assets",headers=headers[0]|{"Origin":"https://example.invalid"}).status_code,403)
                    self.assertEqual(client.post("/business-assets",headers=headers[0]|{"content-length":str(MAX_REQUEST+1)},content=b"x").status_code,413)
                    self.assertEqual(provider.calls,0)
                    for i in range(2):
                        res=client.post("/business-assets",headers=headers[i],files={"file":("test.txt",("synthetic-"+str(i)).encode(),"text/plain")})
                        self.assertEqual(res.status_code,201,res.text)
                        ids.append(res.json()["id"])
                        res=client.post("/business-assets/"+ids[i]+"/extract",headers=headers[i])
                        self.assertEqual(res.status_code,200,res.text)
                        self.assertFalse(res.json()["memory_hit"])
                    for i in range(2):
                        own="/business-assets/"+ids[i]
                        other="/business-assets/"+ids[1-i]
                        before=provider.calls
                        self.assertEqual(client.get(other+"/download",headers=headers[i]).status_code,404)
                        self.assertEqual(client.post(other+"/extract",headers=headers[i]).status_code,404)
                        self.assertEqual(client.delete(other,headers=headers[i]).status_code,404)
                        self.assertEqual(provider.calls,before)
                        self.assertEqual([x["id"] for x in client.get("/business-assets",headers=headers[i]).json()["items"]],[ids[i]])
                        self.assertEqual(client.get(own+"/download",headers=headers[i]).content,("synthetic-"+str(i)).encode())
                    with SessionLocal() as db:
                        set_base_plan(db,user_id=uids[0],base_plan="canceled",source="ci_http")
                        db.commit()
                engine.dispose()
                with TestClient(app()) as fresh:
                    self.assertEqual(fresh.get("/business-assets/"+ids[0]+"/download",headers=headers[0]).content,b"synthetic-0")
                    self.assertTrue(fresh.post("/business-assets/"+ids[0]+"/extract",headers=headers[0]).json()["memory_hit"])
                    with SessionLocal() as db:
                        set_base_plan(db,user_id=uids[0],base_plan="pro",source="ci_http")
                        db.commit()
                    self.assertEqual(fresh.get("/business-assets/"+ids[0]+"/download",headers=headers[0]).content,b"synthetic-0")
                    for i in range(2):
                        self.assertEqual(fresh.delete("/business-assets/"+ids[i],headers=headers[i]).status_code,200)
                    self.assertEqual(provider.objects,{})
                with engine.connect() as conn:
                    self.assertEqual(conn.execute(text("SELECT count(*) FROM lgd_preprod_business.business_assets")).scalar_one(),0)
                    self.assertEqual(conn.execute(text("SELECT count(*) FROM lgd_preprod_business.business_document_memory")).scalar_one(),0)
                    self.assertEqual(conn.execute(text("SELECT current_schema()")).scalar_one(),"public")
            print("LGD C2C2 HTTP: key+JWT isolation lifecycle extraction verified",flush=True)
        finally:
            with engine.begin() as conn:
                conn.execute(text("DROP TABLE lgd_preprod_business.business_document_memory"))
                conn.execute(text("DROP TABLE lgd_preprod_business.business_assets"))
                conn.execute(text("DROP TABLE lgd_preprod_business.coach_profiles"))
                conn.execute(text("DROP TABLE lgd_preprod_business.schema_manifest"))
                conn.execute(text("DROP SCHEMA lgd_preprod_business"))
                for uid in uids:
                    conn.execute(text("DELETE FROM public.user_plan_state WHERE user_id=:uid"),dict(uid=uid))
                    conn.execute(text("DELETE FROM public.users WHERE id=:uid"),dict(uid=uid))


class B73C3DOperatorTests(unittest.TestCase):
    def test_operator_and_http_probe(self):
        import io
        from uuid import uuid4
        from fastapi.testclient import TestClient
        import preprod_business as runtime
        import preprod_business_schema as bs
        import preprod_b73c3d as diag
        from preprod_r2_runtime import BUCKET,ConditionalConflict
        from scripts.preprod import b73c3d_http_probe as probe
        class Storage:
            def __init__(self): self.objects={}
            def put_object(self,*,Bucket,Key,Body,ContentType):
                assert Bucket==BUCKET
                if Key in self.objects: raise ConditionalConflict()
                self.objects[Key]=Body
            def get_object(self,*,Bucket,Key):
                assert Bucket==BUCKET
                return {"Body":io.BytesIO(self.objects[Key])}
            def delete_object(self,*,Bucket,Key):
                assert Bucket==BUCKET
                del self.objects[Key]
        provider=Storage()
        run=uuid4()
        raw=engine.raw_connection()
        try:
            bs.install(raw.driver_connection,("lgd_trial_shield_ci","lgd_test"))
        finally:
            raw.close()
        def app():
            instance=runtime.build_api("test-key",lambda:None,storage=provider,storage_engine=engine)
            diag.install(instance,provider,engine,"test-admin",hosted=False)
            return instance
        class LocalApi:
            def __init__(self,client): self.client=client
            def request(self,method,path,*,token=None,data=None,content_type=None,operator=False,access=True):
                headers={}
                if access: headers["X-LGD-Preprod-Key"]="test-key"
                if operator: headers["X-LGD-Admin-Key"]="test-admin"
                if token: headers["Authorization"]="Bearer "+token
                if content_type: headers["Content-Type"]=content_type
                res=self.client.request(method,path,headers=headers,content=data)
                return res.status_code,res.content
        notes=[]
        try:
            with patch.dict(os.environ,{"LGD_PREPROD_RUNTIME":"business-v1","LGD_PREPROD_B5":"off","LGD_PREPROD_B6":"off"}):
                with TestClient(app()) as client:
                    api=LocalApi(client)
                    self.assertEqual(api.request("POST",probe.ROOT+str(run)+"/create",operator=True,access=False,data=b"")[0],401)
                    probe.run_d(api,run,notes.append)
                    self.assertEqual(len(provider.objects),2)
                    self.assertEqual(api.request("POST",probe.ROOT+str(run)+"/cleanup",operator=True,data=b"")[0],409)
                    self.assertEqual(api.request("POST",probe.ROOT+str(uuid4())+"/create",operator=True,data=b"")[0],409)
                engine.dispose()
                with TestClient(app()) as fresh:
                    probe.run_e(LocalApi(fresh),run,notes.append)
                    self.assertEqual(provider.objects,{})
                self.assertTrue(any("B73C3D HTTP SUCCESS" in x for x in notes))
                self.assertTrue(any("B73C3E CLEANUP SUCCESS" in x for x in notes))
                with engine.connect() as c:
                    self.assertEqual(c.execute(text("SELECT count(*) FROM public.user_plan_state WHERE source=:s"),dict(s=diag.marker(run))).scalar_one(),0)
                print("LGD B73C3D CI: operator / HTTP probe / expiry / cleanup verified",flush=True)
        finally:
            with engine.begin() as c:
                c.execute(text("DELETE FROM lgd_preprod_business.business_document_memory"))
                c.execute(text("DELETE FROM lgd_preprod_business.business_assets"))
                c.execute(text("DROP TABLE lgd_preprod_business.business_document_memory"))
                c.execute(text("DROP TABLE lgd_preprod_business.business_assets"))
                c.execute(text("DROP TABLE lgd_preprod_business.coach_profiles"))
                c.execute(text("DROP TABLE lgd_preprod_business.schema_manifest"))
                c.execute(text("DROP SCHEMA lgd_preprod_business"))
                for label in ("A","B"):
                    email=diag.email_for(run,label)
                    c.execute(text("DELETE FROM public.pending_access WHERE email=:e AND source_event=:s"),dict(e=email,s=diag.marker(run)))
                    c.execute(text("DELETE FROM public.user_plan_state WHERE source=:s"),dict(s=diag.marker(run)))
                    c.execute(text("DELETE FROM public.users WHERE email=:e"),dict(e=email))


class B73C2HostedSchemaTests(unittest.TestCase):
    def test_additive_schema_replay_and_core_manifest(self):
        import preprod_business_schema as business_schema
        from preprod_schema import SchemaRejected, verify_schema
        target=("lgd_trial_shield_ci","lgd_test")
        raw=engine.raw_connection()
        conn=raw.driver_connection
        installed=False
        try:
            with self.assertRaises(SchemaRejected):
                business_schema.install(conn,("production","postgres"))
            self.assertEqual(business_schema.install(conn,target),"installed")
            installed=True
            self.assertEqual(business_schema.install(conn,target),"verified")
            business_schema.verify(conn,target)
            conn.rollback()
            # Refuse unexpected columns, without repairing or replacing anything.
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE lgd_preprod_business.business_assets ADD COLUMN unexpected TEXT")
            with self.assertRaises(SchemaRejected):
                business_schema.verify(conn,target)
            conn.rollback()
            business_schema.verify(conn,target)
            conn.rollback()
            verify_schema(conn,target)
            conn.rollback()
        finally:
            conn.rollback()
            if installed:
                with conn.cursor() as cur:
                    cur.execute("DROP TABLE lgd_preprod_business.business_document_memory")
                    cur.execute("DROP TABLE lgd_preprod_business.business_assets")
                    cur.execute("DROP TABLE lgd_preprod_business.coach_profiles")
                    cur.execute("DROP TABLE lgd_preprod_business.schema_manifest")
                    cur.execute("DROP SCHEMA lgd_preprod_business")
                conn.commit()
            raw.close()



class B73D4AlexMemoryTests(unittest.TestCase):
    def test_isolation_concurrency_lifecycle_and_read_only(self):
        import json
        from uuid import uuid4
        from fastapi.testclient import TestClient
        import preprod_business as runtime
        import preprod_business_schema as bs
        import preprod_alex_schema as alex_schema
        from preprod_alex_core import Refused, revision
        from preprod_alex_memory import archive_persisted, append_acquisition
        from services.auth_service import create_access_token
        from services.ai_quota_service import _default_limit_for_plan

        target=("lgd_trial_shield_ci","lgd_test")
        identities=[]
        business_installed=alex_installed=False
        raw=engine.raw_connection()
        try:
            self.assertEqual(bs.install(raw.driver_connection,target),"installed")
            business_installed=True
            with self.assertRaises(SchemaRejected):
                alex_schema.install(raw.driver_connection,("production","postgres"))
            self.assertEqual(alex_schema.install(raw.driver_connection,target),"installed")
            alex_installed=True
            self.assertEqual(alex_schema.install(raw.driver_connection,target),"verified")
        finally:
            raw.close()
        try:
            run=uuid4().hex
            with engine.begin() as conn:
                for i,plan in enumerate(("azur","pro")):
                    email="lgd-r2-"+uuid4().hex+"@example.invalid"
                    uid=conn.execute(text("INSERT INTO public.users(email,full_name,is_admin,is_active) VALUES (:email,'D4 CI',FALSE,TRUE) RETURNING id"),dict(email=email)).scalar_one()
                    user=dict(id=uid,email=email,is_active=True,is_admin=False)
                    identities.append(user)
                    conn.execute(text("INSERT INTO public.user_plan_state(user_id,base_plan,source) VALUES (:uid,:plan,:source)"),dict(uid=uid,plan=plan,source="d4-ci:"+run))
                    conn.execute(text("INSERT INTO public.ia_quota(user_id,feature,plan,tokens_used,credits,reset_at) VALUES (:uid,'global',:plan,0,:credits,now()+interval '30 days')"),dict(uid=uid,plan=plan,credits=_default_limit_for_plan(plan)))
                    scope="project-"+str(i)
                    profile={"coach_v2":{"context":{"startedAtISO":scope}},
                        "alex_business_project":{"business_memory_v4":{"revision":0,"deliverables":{"existing":{"scope":scope,"text":"owner-"+str(i)}}}},
                        "alex_conversation_v1":{"messages":[{"id":"message-"+str(j),"role":"user","content":"owner-"+str(i)+"-"+str(j),"created_at":"2026-12-14T00:00:00Z"} for j in range(20)]}}
                    payload=json.dumps(profile)
                    conn.execute(text("INSERT INTO lgd_preprod_business.coach_profiles(user_id,profile_json,created_at,updated_at) VALUES (:uid,:p,now(),now())"),dict(uid=uid,p=payload))
                    self.assertEqual(archive_persisted(conn,user,revision(payload)),20)
                    self.assertEqual(archive_persisted(conn,user,revision(payload)),20)
                    if i==0:
                        conn.execute(text("INSERT INTO public.pending_access(email,full_name,status,access_type,plan,starts_at,ends_at,source_event) VALUES (:email,'D4 CI','trial_active','trial','azur',timezone('UTC',now())-interval '1 minute',timezone('UTC',now())+interval '7 days',:source)"),dict(email=email,source="d4-ci:"+run))
            a,b=identities
            headers=[{"X-LGD-Preprod-Key":"test-key","Authorization":"Bearer "+create_access_token({"sub":str(u["id"]),"user_id":u["id"],"email":u["email"]})} for u in identities]
            def app():
                return runtime.build_api("test-key",lambda:None,memory_engine=engine)
            with patch.dict(os.environ,{"LGD_PREPROD_RUNTIME":"business-v1","LGD_SIO_V2_APPLY_MODE":"off","LGD_PREPROD_B5":"off","LGD_PREPROD_B6":"off"}):
                with TestClient(runtime.build_api("test-key",lambda:None)) as off:
                    self.assertEqual(off.get("/coach/memory-v4",headers=headers[0]).status_code,404)
                with TestClient(app()) as client:
                    path="/coach/memory-v4"
                    arc="/coach/conversation/archive"
                    self.assertEqual(client.get(path).status_code,401)
                    self.assertEqual(client.get(path,headers={"X-LGD-Preprod-Key":"test-key"}).status_code,401)
                    self.assertEqual(client.post(path,headers=headers[0],json={}).status_code,405)
                    self.assertEqual(client.get(path+"?user_id="+str(b["id"]),headers=headers[0]).status_code,400)
                    snapshots=[]
                    for i,user in enumerate(identities):
                        res=client.get(path,headers=headers[i])
                        self.assertEqual(res.status_code,200)
                        self.assertEqual(res.headers["cache-control"],"private, no-store")
                        snap=res.json()
                        self.assertEqual(snap["user_id"],user["id"])
                        self.assertEqual(snap["memory"]["deliverables"]["existing"]["text"],"owner-"+str(i))
                        page=client.get(arc,headers=headers[i]).json()
                        self.assertEqual(len(page["items"]),15)
                        self.assertTrue(all(x["content"].startswith("owner-"+str(i)+"-") for x in page["items"]))
                        rest=client.get(arc+"/before/"+page["next_before"],headers=headers[i]).json()
                        self.assertEqual(len(rest["items"]),5)
                        self.assertIsNone(rest["next_before"])
                        snapshots.append(snap)
                    gate=Barrier(2)
                    def writer(name):
                        gate.wait(timeout=10)
                        try:
                            with engine.begin() as conn:
                                append_acquisition(conn,a,snapshots[0]["revision"],"project-0","deliverables",name,{"scope":"project-0","text":name})
                            return "saved"
                        except Refused:
                            return "refused"
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        outcomes=list(pool.map(writer,["first","second"]))
                    self.assertCountEqual(outcomes,["saved","refused"])
                    saved=client.get(path,headers=headers[0]).json()
                    self.assertEqual(saved["memory"]["revision"],1)
                    self.assertEqual(len(saved["memory"]["deliverables"]),2)
                    self.assertEqual(client.get(path,headers=headers[1]).json(),snapshots[1])
                    before_archive=client.get(arc,headers=headers[0]).json()
                    self.assertGreater(client.get("/ai-quota/status",headers=headers[0]).json()["available"],0)
                    with engine.begin() as conn:
                        conn.execute(text("UPDATE public.pending_access SET ends_at=timezone('UTC',now())-interval '1 second' WHERE email=:email"),dict(email=a["email"]))
                    expired=client.get("/ai-quota/status",headers=headers[0]).json()
                    self.assertEqual(expired["access_reason"],"trial_expired")
                    self.assertEqual(expired["available"],0)
                    self.assertEqual(client.get(path,headers=headers[0]).json(),saved)
                    self.assertEqual(client.get(arc,headers=headers[0]).json(),before_archive)
                    with engine.begin() as conn:
                        conn.execute(text("UPDATE public.user_plan_state SET base_plan='pro' WHERE user_id=:uid"),dict(uid=a["id"]))
                        conn.execute(text("UPDATE public.ia_quota SET plan='pro',credits=:credits WHERE user_id=:uid"),dict(uid=a["id"],credits=_default_limit_for_plan("pro")))
                    self.assertGreater(client.get("/ai-quota/status",headers=headers[0]).json()["available"],0)
                with TestClient(app()) as fresh:
                    self.assertEqual(fresh.get(path,headers=headers[0]).json(),saved)
                    self.assertEqual(fresh.get(arc,headers=headers[0]).json(),before_archive)
                    self.assertEqual(fresh.get(path,headers=headers[1]).json(),snapshots[1])
                # Invalid stored JSON must fail closed, not be replaced by an empty object.
                with engine.begin() as conn:
                    conn.execute(text("UPDATE lgd_preprod_business.coach_profiles SET profile_json='{' WHERE user_id=:uid"),dict(uid=b["id"]))
                with TestClient(app()) as fresh:
                    self.assertEqual(fresh.get(path,headers=headers[1]).status_code,409)
                with engine.connect() as conn:
                    self.assertEqual(conn.execute(text("SELECT profile_json FROM lgd_preprod_business.coach_profiles WHERE user_id=:uid"),dict(uid=b["id"])).scalar_one(),"{")
        finally:
            # Only disposable CI, after the script's exact target check and schema manifests.
            with engine.begin() as conn:
                for user in identities:
                    params=dict(uid=user["id"],email=user["email"])
                    if alex_installed:
                        conn.execute(text("DELETE FROM lgd_preprod_alex.conversation_archive WHERE user_id=:uid"),params)
                    conn.execute(text("DELETE FROM public.pending_access WHERE email=:email"),params)
                    conn.execute(text("DELETE FROM public.ia_quota WHERE user_id=:uid"),params)
                    conn.execute(text("DELETE FROM public.user_plan_state WHERE user_id=:uid"),params)
                    conn.execute(text("DELETE FROM public.users WHERE id=:uid AND email=:email"),params)
                if alex_installed:
                    conn.execute(text("DROP TABLE lgd_preprod_alex.conversation_archive"))
                    conn.execute(text("DROP TABLE lgd_preprod_alex.schema_manifest"))
                    conn.execute(text("DROP SCHEMA lgd_preprod_alex"))
                if business_installed:
                    conn.execute(text("DROP TABLE lgd_preprod_business.business_document_memory"))
                    conn.execute(text("DROP TABLE lgd_preprod_business.business_assets"))
                    conn.execute(text("DROP TABLE lgd_preprod_business.coach_profiles"))
                    conn.execute(text("DROP TABLE lgd_preprod_business.schema_manifest"))
                    conn.execute(text("DROP SCHEMA lgd_preprod_business"))



class BillingBridgeEndToEndTests(unittest.TestCase):
    setUp=BillingPostgresTests.setUp
    account=BillingPostgresTests.account
    usage=BillingPostgresTests.usage
    def test_b8_signed_http_to_verified_cycle(self):
        import json
        import hashlib
        import hmac
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from routes.systemeio_secure_webhooks import router
        from scripts.preprod.commercial_cycle import run_verified_cycle
        from services.systemeio_signed_event_service import EVENTS
        uid=self.account("pro")
        price={"id":3309684,"type":"subscription","amount":6700,"currency":"EUR",
               "recurringOptions":{"trialPeriod":0,"interval":"month","intervalCount":1,"limitOfPayments":None}}
        customer={"id":self.facts["customer_id"],"email":self.email.lower()}
        sale={"customer":customer,"funnelStep":{"id":22927242},"order":{"id":self.facts["order_id"]},
              "orderItem":{"id":self.facts["order_item_id"]},"pricePlan":price}
        pid=self.baseid+99
        payment={"customer":customer,"subscriptionId":self.subid,
                 "items":[{"orderId":self.facts["order_id"],"orderItemId":self.facts["order_item_id"],"pricePlan":price}],
                 "payment":{"id":pid,"amount":{"total":6700,"currency":"EUR"},"paidAt":self.start.isoformat()}}
        env={"LGD_BILLING_BRIDGE_MODE":"capture-v1","LGD_SIO_V2_MODE":"capture",
             "LGD_SIO_V2_PLAN_IDS":'{"3309682":"essentiel","3309684":"pro","3309687":"ultime"}',
             "LGD_SIO_V2_SALE_STEP_ID":"22927242",
             **{"LGD_SIO_V2_SECRET_"+k.upper():str(i)*40 for i,k in enumerate(EVENTS,1)}}
        app=FastAPI()
        app.include_router(router)
        before=self.usage(uid)
        with patch.dict(os.environ,env), TestClient(app) as client:
            def send(kind,body,valid=True):
                canonical=json.dumps(body,ensure_ascii=True,separators=(",",":")).replace("/",chr(92)+"/")
                sig=hmac.new(env["LGD_SIO_V2_SECRET_"+kind.upper()].encode(),canonical.encode(),hashlib.sha256).hexdigest()
                return client.post("/webhooks/systemeio/v2/"+kind,json=body,headers={
                    "x-webhook-signature":sig if valid else "0"*64,"x-webhook-event":EVENTS[kind],
                    "x-webhook-schema-version":"1","x-webhook-message-id":"b8-"+kind+"-"+str(pid)})
            self.assertEqual(send("payment",payment,False).status_code,401)
            self.assertEqual(send("sale",sale).json()["status"],"captured")
            self.assertEqual(send("payment",payment).json()["status"],"captured")
            self.assertEqual(send("payment",payment).json()["status"],"duplicate")
            self.assertEqual(self.usage(uid),before)
            with SessionLocal() as db:
                eid=db.execute(text("SELECT id FROM public.lgd_sio_signed_events WHERE payment_id=:pid"),{"pid":pid}).scalar_one()
            job=dict(kind="payment",event_id=eid,email=self.email.lower(),period_start=self.start,
                     period_end=self.end,reconciliation_ref="ci-b8-synthetic-verified")
            self.assertEqual(run_verified_cycle(SessionLocal,[job])["jobs"],["baseline"])
            self.assertEqual(self.usage(uid),before)
            self.assertEqual(run_verified_cycle(SessionLocal,[job])["jobs"],["duplicate"])
            self.assertEqual(self.usage(uid),before)


if __name__ == "__main__":
    setup_schema()
    unittest.main(verbosity=2)
