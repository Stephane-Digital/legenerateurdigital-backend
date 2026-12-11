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

MIGRATIONS = [
    "2026_12_11_trial_shield.sql",
    "2026_12_11_trial_shield_a4.sql",
    "2026_12_11_trial_shield_a6.sql",
    "2026_12_11_trial_shield_a7.sql",
    "2026_12_11_trial_shield_a8.sql",
    "2026_12_11_systemeio_signed_events_a9_3.sql",
    "2026_12_11_systemeio_billing_a9_3_bis.sql",
]


def setup_schema():
    # Refuse nonempty database instead of dropping or replacing any table.
    with engine.connect() as conn:
        actual = conn.execute(text("SELECT current_database(), current_user")).one()
        if tuple(actual) != ("lgd_trial_shield_ci", "lgd_test"):
            raise RuntimeError("Unexpected database identity")
        if conn.execute(text("SELECT COUNT(*) FROM pg_tables WHERE schemaname='public'")).scalar_one():
            raise RuntimeError("Expected empty disposable database")
    for filename in MIGRATIONS:
        # Files contain their own BEGIN/COMMIT and are intentionally not auto-run in application.
        raw = engine.raw_connection()
        try:
            with raw.cursor() as cur:
                cur.execute((ROOT / "migrations" / "sql" / filename).read_text(encoding="utf-8"))
            raw.commit()
        finally:
            raw.close()
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE users (
                id SERIAL PRIMARY KEY, email TEXT UNIQUE NOT NULL, full_name TEXT,
                hashed_password TEXT, is_admin BOOLEAN DEFAULT FALSE, is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP
            );
            CREATE TABLE ia_quota (
                id SERIAL PRIMARY KEY, user_id INTEGER REFERENCES users(id),
                feature TEXT NOT NULL, plan TEXT, tokens_used INTEGER NOT NULL DEFAULT 0,
                credits INTEGER NOT NULL DEFAULT 0, reset_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE(user_id,feature)
            );
            CREATE TABLE pending_access (
                id SERIAL PRIMARY KEY, email TEXT UNIQUE NOT NULL, full_name TEXT,
                status TEXT NOT NULL, access_type TEXT NOT NULL, plan TEXT,
                starts_at TIMESTAMP, ends_at TIMESTAMP, updated_at TIMESTAMP DEFAULT NOW()
            );
            CREATE TABLE activation_tokens (
                id SERIAL PRIMARY KEY, email TEXT NOT NULL, token TEXT UNIQUE NOT NULL,
                access_type TEXT NOT NULL, plan TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
                used BOOLEAN DEFAULT FALSE, used_at TIMESTAMPTZ, created_at TIMESTAMPTZ DEFAULT NOW()
            );
        """))
    with SessionLocal() as db:
        ensure_table(db)
        db.commit()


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


if __name__ == "__main__":
    setup_schema()
    unittest.main(verbosity=2)
