"""Atomic, versioned schema installation. No HTTP write endpoint."""
from pathlib import Path
import hashlib
import re

ROOT = Path(__file__).resolve().parent
VERSION = "a9_4_4_core_v1"
MARKER = "lgd_preprod_schema_manifest"
TARGETS = {("lgd_trial_shield_test","lgd_test_user"), ("lgd_trial_shield_ci","lgd_test")}
SOURCES = ("migrations/preprod/0001_core.sql",) + tuple(
    "migrations/sql/2026_12_11_" + name + ".sql" for name in (
        "trial_shield","trial_shield_a4","trial_shield_a6","trial_shield_a7",
        "trial_shield_a8","systemeio_signed_events_a9_3",
        "systemeio_billing_a9_3_bis","systemeio_access_a9_3_ter"))
TABLES = frozenset({
    "users","ia_quota","activation_tokens","pending_access","user_entitlements","user_plan_state",
    "trial_shield_attempts","trial_shield_decisions","trial_shield_overrides",
    "trial_shield_turnstile_receipts","trial_shield_checks","trial_shield_review_events",
    "trial_shield_sms_attempts","trial_shield_phone_grants","lgd_sio_signed_events",
    "lgd_sio_subscription_bindings","lgd_sio_applied_payments","lgd_sio_applied_cancellations",
    "lgd_sio_pending_grants","lgd_activation_outbox",MARKER,
})
REQUIRED_COLUMNS = {
    "users":{"id","email","hashed_password","is_active","is_admin","password_reset_token","password_reset_expires"},
    "activation_tokens":{"id","token","email","used","expires_at","created_at"},
    "ia_quota":{"user_id","feature","tokens_used","credits","reset_at"},
    "pending_access":{"email","status","access_type","starts_at","ends_at","source_event","webhook_payload"},
    "trial_shield_checks":{"id","review_event_id"},
    "lgd_sio_applied_payments":{"payment_id","period_start","period_end"},
    "lgd_activation_outbox":{"token_id","token_digest","status"},
}


class SchemaRejected(RuntimeError):
    pass


def manifest():
    entries=[]
    for name in SOURCES:
        raw=(ROOT/name).read_bytes()
        sql=raw.decode("utf-8")
        if name.startswith("migrations/sql/"):
            sql,n=re.subn(r"(?m)^BEGIN;[ \t]*$","",sql,count=1)
            sql,m=re.subn(r"(?m)^COMMIT;[ \t]*$","",sql,count=1)
            if n!=1 or m!=1:
                raise SchemaRejected("Unexpected migration transaction wrapper.")
        if re.search(r"(?im)^\s*(BEGIN|COMMIT|ROLLBACK|END|START\s+TRANSACTION)\s*;",sql):
            raise SchemaRejected("Unexpected transaction control in migration.")
        entries.append((name,hashlib.sha256(raw).hexdigest(),sql))
    return entries


def _identity(cur, expected):
    if expected not in TARGETS:
        raise SchemaRejected("Unapproved database target.")
    cur.execute("SELECT current_database(),current_user,session_user,current_setting('server_version_num')")
    db,role,session,version=cur.fetchone()
    if (db,role)!=expected or session!=role or not 180000<=int(version)<190000:
        raise SchemaRejected("Database identity rejected.")


def _relations(cur):
    cur.execute("""SELECT c.relname,c.relkind FROM pg_class c JOIN pg_namespace n
        ON n.oid=c.relnamespace WHERE n.nspname='public'""")
    return dict(cur.fetchall())


def _check(cur, entries):
    relations=_relations(cur)
    if {n for n,k in relations.items() if k=="r"} != TABLES:
        raise SchemaRejected("Unexpected or incomplete table inventory.")
    if any(k not in {"r","i","S"} for k in relations.values()):
        raise SchemaRejected("Unexpected relation type.")
    cur.execute("SELECT path,sha256,version FROM public.lgd_preprod_schema_manifest ORDER BY path")
    expected=sorted((name,digest,VERSION) for name,digest,_ in entries)
    # PostgreSQL locale sorting can differ from Python for punctuation.
    if sorted(cur.fetchall())!=expected:
        raise SchemaRejected("Schema manifest mismatch.")
    cur.execute("SELECT table_name,column_name FROM information_schema.columns WHERE table_schema='public'")
    actual={}
    for table,column in cur.fetchall():
        actual.setdefault(table,set()).add(column)
    if any(not cols<=actual.get(table,set()) for table,cols in REQUIRED_COLUMNS.items()):
        raise SchemaRejected("Required schema column missing.")


def apply_schema(conn, expected):
    """Owns one transaction on a fresh connection. Returns installed/verified."""
    if expected not in TARGETS:
        raise SchemaRejected("Unapproved database target.")
    entries=manifest()
    if conn.autocommit:
        raise SchemaRejected("Transactional connection required.")
    phase="identity"
    try:
        with conn.cursor() as cur:
            _identity(cur,expected)
            phase="session"
            cur.execute("SET LOCAL search_path TO public, pg_catalog")
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
            cur.execute("SET LOCAL lock_timeout='10s'")
            cur.execute("SET LOCAL statement_timeout='60s'")
            cur.execute("SELECT pg_advisory_xact_lock(81096,1)")
            phase="inventory"
            relations=_relations(cur)
            if MARKER in relations:
                _check(cur,entries)
                result="verified"
            else:
                if relations:
                    raise SchemaRejected("Refusing nonempty uninitialized schema.")
                for name,_,sql in entries:
                    phase=name
                    cur.execute(sql)
                phase="manifest"
                cur.execute("""CREATE TABLE public.lgd_preprod_schema_manifest (
                    path TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
                    version TEXT NOT NULL, installed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                cur.execute("REVOKE ALL ON public.lgd_preprod_schema_manifest FROM PUBLIC")
                cur.executemany("INSERT INTO public.lgd_preprod_schema_manifest(path,sha256,version) VALUES (%s,%s,%s)",
                    [(name,digest,VERSION) for name,digest,_ in entries])
                phase="verification"
                _check(cur,entries)
                result="installed"
        conn.commit()
        return result
    except SchemaRejected:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        # Only fixed phase, exception class and standardized SQLSTATE; no SQL or DSN.
        code=getattr(exc,"pgcode",None) or "none"
        raise SchemaRejected(f"Schema initialization rejected: {phase}; {type(exc).__name__}; SQLSTATE {code}.") from None


def verify_schema(conn,expected):
    entries=manifest()
    with conn.cursor() as cur:
        _identity(cur,expected)
        _check(cur,entries)
