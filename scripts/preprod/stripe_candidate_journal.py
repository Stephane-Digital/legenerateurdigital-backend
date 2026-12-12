"""B7.1 BIS.4: PostgreSQL CI-only candidate journal, never grants rights."""
from dataclasses import asdict
import hashlib
import json
import os

from sqlalchemy import text
from sqlalchemy.engine import make_url

from scripts.preprod.stripe_reconciliation_candidate import Candidate

SCHEMA = "lgd_bis4_ci"


def guard(conn):
    url = make_url(os.environ.get("DATABASE_URL", ""))
    actual = conn.engine.url
    for u in (url,actual):
        if (os.getenv("APP_ENV") != "test" or os.getenv("LGD_PREPROD_ISOLATED") != "1"
                or u.host != "127.0.0.1" or u.port != 5432
                or u.database != "lgd_trial_shield_ci" or u.username != "lgd_test"):
            raise RuntimeError("Isolated CI database required")
    name,role,session,version = conn.execute(text(
        "SELECT current_database(),current_user,session_user,current_setting('server_version_num')"
    )).one()
    if (name,role,session) != ("lgd_trial_shield_ci","lgd_test","lgd_test") or not 180000 <= int(version) < 190000:
        raise RuntimeError("CI database identity rejected")


def create_journal(conn):
    guard(conn)
    conn.execute(text("CREATE SCHEMA lgd_bis4_ci"))
    conn.execute(text("""
        CREATE TABLE lgd_bis4_ci.candidates (
            digest text PRIMARY KEY, sio_account text NOT NULL,
            sio_payment bigint NOT NULL, sio_subscription bigint NOT NULL, sio_item bigint NOT NULL,
            stripe_account text NOT NULL, charge text NOT NULL, intent text NOT NULL,
            invoice text NOT NULL, invoice_payment text NOT NULL, subscription text NOT NULL,
            item text NOT NULL, start_at bigint NOT NULL, end_at bigint NOT NULL,
            CHECK(end_at > start_at),
            UNIQUE(sio_account,sio_payment), UNIQUE(stripe_account,charge),
            UNIQUE(stripe_account,intent), UNIQUE(stripe_account,invoice),
            UNIQUE(stripe_account,invoice_payment),
            UNIQUE(sio_account,sio_subscription,start_at),
            UNIQUE(stripe_account,subscription,start_at)
        )
    """))


def drop_journal(conn):
    guard(conn)
    conn.execute(text("DROP TABLE lgd_bis4_ci.candidates"))
    conn.execute(text("DROP SCHEMA lgd_bis4_ci"))


def stage(conn, candidate):
    """Serialize candidate checks in caller's transaction; no quota writes.

    A row means a candidate was staged, not that any payment was applied.
    CI table lock is deliberately simple; do not copy this into live runtime.
    """
    guard(conn)
    if not isinstance(candidate,Candidate) or candidate.sio_account != "sio_fixture":
        raise ValueError("Synthetic candidate required")
    params = asdict(candidate)
    digest = hashlib.sha256(json.dumps(params,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    params.update(digest=digest,start_at=candidate.start,end_at=candidate.end)
    conn.execute(text("LOCK TABLE lgd_bis4_ci.candidates IN SHARE ROW EXCLUSIVE MODE"))
    if conn.execute(text("SELECT EXISTS(SELECT 1 FROM lgd_bis4_ci.candidates WHERE digest=:digest)"),params).scalar_one():
        return "duplicate"
    conflict = conn.execute(text("""
        SELECT EXISTS(SELECT 1 FROM lgd_bis4_ci.candidates
        WHERE ((sio_account=:sio_account AND sio_subscription=:sio_subscription)
             OR (stripe_account=:stripe_account AND subscription=:subscription))
          AND (sio_account<>:sio_account OR sio_subscription<>:sio_subscription
               OR sio_item<>:sio_item OR stripe_account<>:stripe_account
               OR subscription<>:subscription OR item<>:item
               OR (start_at<:end_at AND end_at>:start_at)))
    """),params).scalar_one()
    if conflict:
        return "review"
    inserted = conn.execute(text("""
        INSERT INTO lgd_bis4_ci.candidates
          (digest,sio_account,sio_payment,sio_subscription,sio_item,stripe_account,
           charge,intent,invoice,invoice_payment,subscription,item,start_at,end_at)
        VALUES (:digest,:sio_account,:sio_payment,:sio_subscription,:sio_item,:stripe_account,
                :charge,:intent,:invoice,:invoice_payment,:subscription,:item,:start_at,:end_at)
        ON CONFLICT DO NOTHING RETURNING digest
    """),params).scalar_one_or_none()
    return "staged" if inserted else "review"
