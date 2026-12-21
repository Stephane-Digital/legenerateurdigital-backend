"""Read-only PG18 guard for the next local certification, not a deploy script.

Run after B.9.5 A's synthetic guard fixture against the SAME disposable
local PG18 instance, inside its network namespace. The candidate code's
shadow journal stays in memory; this observer checks every fixture table
and sequence, including the native journal. No writes or credentials read
from a provider. No DB access before the fixed local profile is checked.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
PROFILE = {
    "APP_ENV": "test",
    "LGD_PREPROD_ISOLATED": "1",
    "LGD_B95_LOCAL_DISPOSABLE": "1",
    "LGD_B95D_LOCAL_DISPOSABLE": "1",
    "DATABASE_URL": "postgresql+psycopg2://lgd_test:local_ci_only@127.0.0.1:5432/lgd_trial_shield_ci",
    "PGHOST": "127.0.0.1", "PGPORT": "5432", "PGUSER": "lgd_test",
    "PGPASSWORD": "local_ci_only", "PGDATABASE": "lgd_trial_shield_ci",
    "SECRET_KEY": "local-ci-fake-jwt-secret-not-for-production",
}
DB, ROLE = "lgd_trial_shield_ci", "lgd_test"
USERS = {"b95-pro@example.invalid", "b95-trial@example.invalid", "b95-admin@example.invalid"}


def need(ok):
    if not ok:
        raise RuntimeError("Disposable B.9.5 D PostgreSQL fixture verification failed.")


def profile_ok(env):
    return (all(env.get(k) == v for k, v in PROFILE.items())
            and not any(v and k.startswith("RENDER_") for k, v in env.items())
            and not any(v and k.startswith(("STRIPE_", "SYSTEMEIO_", "SYSTEME_", "PAYPAL_", "RESEND_", "R2_"))
                        for k, v in env.items()))


def snapshot():
    need(profile_ok(os.environ))
    import psycopg2
    from psycopg2 import sql
    from preprod_schema import TABLES, MARKER, VERSION
    need(len(TABLES) == 21 and "lgd_sio_signed_events" in TABLES)
    conn = psycopg2.connect(host="127.0.0.1", port=5432, user=ROLE,
                            password="local_ci_only", dbname=DB, connect_timeout=5,
                            options="-c search_path=pg_catalog -c statement_timeout=15000 -c lock_timeout=5000 -c default_transaction_read_only=on")
    try:
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with conn.cursor() as cur:
            cur.execute("""SELECT current_database(),current_user,session_user,
                current_setting('server_version_num')::integer,
                host(inet_server_addr()),current_setting('transaction_read_only')""")
            db, user, session, version, host, ro = cur.fetchone()
            need((db,user,session,host,ro)==(DB,ROLE,ROLE,"127.0.0.1","on") and 180000<=version<190000)
            cur.execute("""SELECT table_name FROM information_schema.tables
                WHERE table_schema='public' AND table_type='BASE TABLE'""")
            need({row[0] for row in cur.fetchall()} == set(TABLES))
            cur.execute("SELECT email FROM public.users")
            rows=cur.fetchall()
            need(len(rows)==3 and {row[0] for row in rows}==USERS)
            cur.execute("SELECT count(*) FROM public.ia_quota WHERE tokens_used > 0 AND credits > 0")
            need(cur.fetchone()[0]==6)
            # Guard against vacuous snapshots, require previously seeded paid
            # binding, override, activation/pending, receipt and outbox.
            for table in ("user_entitlements","pending_access","activation_tokens",
                          "lgd_sio_subscription_bindings","lgd_sio_applied_payments",
                          "lgd_sio_signed_events","lgd_activation_outbox",MARKER):
                cur.execute(sql.SQL("SELECT count(*) FROM public.{}").format(sql.Identifier(table)))
                need(cur.fetchone()[0]>0)
            cur.execute("""SELECT c.relname,c.relkind FROM pg_class c JOIN pg_namespace n
                        ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.relname""")
            relations=tuple(cur.fetchall())
            fingerprints={"relations":relations,"pg_version":version,"expected_schema":VERSION}
            for table in sorted(TABLES):
                cur.execute(sql.SQL("""SELECT count(*)::bigint,
                    encode(sha256(convert_to(COALESCE(jsonb_agg(to_jsonb(t)
                    ORDER BY to_jsonb(t)::text)::text,'[]'),'UTF8')),'hex')
                    FROM public.{} t""").format(sql.Identifier(table)))
                fingerprints[table]=cur.fetchone()
            for name, kind in relations:
                if kind=="S":
                    cur.execute(sql.SQL("SELECT last_value,is_called FROM public.{}").format(sql.Identifier(name)))
                    fingerprints["seq:"+name]=cur.fetchone()
            return fingerprints
    finally:
        conn.close()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def main():
    if not profile_ok(os.environ):
        print("REFUSED: explicit disposable local B.9.5 D profile required",flush=True)
        return 2
    # Prefer the exact checkout used by the local pack, not a sibling module.
    sys.path.insert(0,str(ROOT))
    try:
        before=snapshot()
        print("B9.5 D: initial PG18 fingerprint "+fingerprint(before),flush=True)
        suite=unittest.defaultTestLoader.discover(str(ROOT/"tests"),pattern="test_sb3_b95_d_continuity.py")
        outcome=unittest.TextTestRunner(verbosity=2).run(suite)
        after=snapshot()
        need(outcome.wasSuccessful() and outcome.testsRun==47 and not outcome.skipped
             and not outcome.expectedFailures and not outcome.unexpectedSuccesses)
        need(before==after)
        print("B9.5 D: 21 fixture tables (20 protected + native journal), all sequences and relation inventory identical",flush=True)
        print("B9.5 D: final PG18 fingerprint identical "+fingerprint(after),flush=True)
        return 0
    except Exception:
        # Never echo connection errors, credentials, raw rows or identities.
        print("B9.5 D: PostgreSQL fixture verification FAILED",flush=True)
        return 1


if __name__=="__main__":
    sys.exit(main())
