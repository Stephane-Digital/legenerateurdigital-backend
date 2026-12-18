"""Append-only TEST receipts. No LGD user, entitlement, or quota access."""
from dataclasses import asdict
from .config import Config, DB, ROLE, CI_DB, CI_ROLE, Rejected, ci_server_address
from .intake import Receipt, Reject

SCHEMA = "lgd_b9_capture"
VERSION = "sb3-b9-2-v1"
LIMIT = 200
FACTS = ("customer_id", "contact_id", "order_id", "order_item_id", "price_plan_id")
IMMUTABLE = ("run_id", "kind", "business_key", *FACTS, "subscription_id",
             "payment_id", "paid_at", "amount_net", "amount_tax", "amount_total")


def same(a, b, names):
    return all(a[k] == b[k] for k in names)


def decide(rows, receipt: Receipt):
    """Pure fail-closed policy, called under a DB-wide transaction advisory lock.

    One isolated SIO purchase for the entire disposable database. Dedup both
    provider message and business IDs; no cancellation or payment without sale.
    Returns "captured" or "duplicate", otherwise 409 for manual review.
    """
    incoming = asdict(receipt)
    if any(row["run_id"] != receipt.run_id for row in rows):
        raise Reject(409)
    duplicate = False
    for row in rows:
        if row["kind"] != receipt.kind:
            continue
        if row["message_id"] == receipt.message_id and row["body_digest"] != receipt.body_digest:
            raise Reject(409)
        if (row["message_id"] == receipt.message_id
                or row["business_key"] == receipt.business_key
                or row["body_digest"] == receipt.body_digest):
            if not same(row, incoming, IMMUTABLE):
                raise Reject(409)
            duplicate = True
    if duplicate:
        return "duplicate"

    sale = next((r for r in rows if r["kind"] == "sale"), None)
    if receipt.kind == "sale":
        if sale is not None or rows:
            raise Reject(409)
    elif sale is None or not same(sale, incoming, FACTS):
        # Retry after the signed sale has arrived; do not retain foreign or
        # orphaned payment data. No implicit sale inferred from an email.
        raise Reject(409)
    if receipt.subscription_id is not None and any(
            row["subscription_id"] is not None
            and row["subscription_id"] != receipt.subscription_id for row in rows):
        raise Reject(409)
    if receipt.kind in ("payment", "failure") and any(r["kind"] == "cancel" for r in rows):
        raise Reject(409)
    if len(rows) >= LIMIT:
        raise Reject(409)
    return "captured"


def assert_identity(conn, cfg: Config):
    """Check actual connected identity BEFORE any application SQL."""
    expected = (CI_DB, CI_ROLE) if cfg.ci else (DB, ROLE)
    if (cfg.database, cfg.role) != expected:
        raise Rejected("Billing certification TEST database rejected.")
    with conn.cursor() as cur:
        cur.execute("""
            SELECT current_database(), current_user, session_user,
                   current_setting('server_version_num')::integer,
                   host(inet_server_addr()), inet_server_port(),
                   COALESCE((SELECT ssl FROM pg_catalog.pg_stat_ssl
                             WHERE pid=pg_backend_pid()), false)
        """)
        db, role, session, version, host, port, tls = cur.fetchone()
        if ((db, role, session) != (expected[0], expected[1], expected[1])
                or not 180000 <= version < 190000 or port != 5432
                or (cfg.ci and not ci_server_address(host))
                or (not cfg.ci and not tls)):
            raise Rejected("Billing certification TEST database identity rejected.")
        cur.execute("""
            SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication,
                   rolbypassrls, EXISTS (
                       SELECT 1 FROM pg_catalog.pg_auth_members
                       WHERE member = (SELECT oid FROM pg_catalog.pg_roles WHERE rolname=current_user)
                   ),
                   pg_catalog.has_database_privilege(current_user,current_database(),'CREATE'),
                   pg_catalog.has_database_privilege(current_user,current_database(),'TEMP')
            FROM pg_catalog.pg_roles WHERE rolname=current_user
        """)
        flags = cur.fetchone()
        if flags is None or any(flags):
            raise Rejected("Billing certification TEST role is too privileged.")
        # Refuse any unexpected non-system table/view/sequence in this new
        # database. In particular, a copy of the LGD business schema is invalid.
        cur.execute("""
            SELECT n.nspname, c.relname, c.relkind
              FROM pg_catalog.pg_class c
              JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname NOT IN ('pg_catalog','information_schema')
               AND left(n.nspname,3) <> 'pg_'
               AND c.relkind IN ('r','p','v','m','S','f')
        """)
        expected_relations = {(SCHEMA, "manifest", "r"), (SCHEMA, "receipts", "r")}
        if set(cur.fetchall()) != expected_relations:
            raise Rejected("Billing certification TEST schema inventory rejected.")
        cur.execute("""
            SELECT pg_catalog.has_schema_privilege(current_user,'public','CREATE'),
                   pg_catalog.has_schema_privilege(current_user,'lgd_b9_capture','CREATE'),
                   pg_catalog.has_table_privilege('lgd_b9_capture.manifest','SELECT'),
                   pg_catalog.has_table_privilege('lgd_b9_capture.manifest','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES'),
                   pg_catalog.has_table_privilege('lgd_b9_capture.receipts','SELECT'),
                   pg_catalog.has_table_privilege('lgd_b9_capture.receipts','INSERT'),
                   pg_catalog.has_table_privilege('lgd_b9_capture.receipts','UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
        """)
        if cur.fetchone() != (False, False, True, False, True, True, False):
            raise Rejected("Billing certification TEST journal privileges rejected.")
        cur.execute("""
            SELECT EXISTS (
                SELECT 1 FROM pg_catalog.pg_trigger t
                JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='lgd_b9_capture' AND NOT t.tgisinternal
            ) OR EXISTS (
                SELECT 1 FROM pg_catalog.pg_rewrite r
                JOIN pg_catalog.pg_class c ON c.oid=r.ev_class
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='lgd_b9_capture'
            )
        """)
        if cur.fetchone() != (False,):
            raise Rejected("Billing certification TEST unexpected schema executable.")
        cur.execute("SELECT version FROM lgd_b9_capture.manifest")
        if cur.fetchall() != [(VERSION,)]:
            raise Rejected("Billing certification TEST schema version rejected.")


def open_connection(cfg):
    # No provider SDK, no generic DATABASE_URL, no environment-driven libpq
    # options (PG* rejected at startup). Identity and TLS checked every time.
    import psycopg2
    from psycopg2 import extensions
    kwargs = dict(host=cfg.host, port=5432, dbname=cfg.database, user=cfg.role,
                  password=cfg.password, connect_timeout=5,
                  options="-c search_path=pg_catalog -c statement_timeout=5000 -c lock_timeout=3000",
                  sslmode="disable" if cfg.ci else "verify-full")
    if not cfg.ci:
        kwargs["sslrootcert"] = "/etc/ssl/certs/ca-certificates.crt"
    conn = psycopg2.connect(**kwargs)
    conn.set_isolation_level(extensions.ISOLATION_LEVEL_READ_COMMITTED)
    return conn


class Journal:
    def __init__(self, cfg):
        self.cfg = cfg

    def health(self):
        conn = open_connection(self.cfg)
        try:
            conn.set_session(readonly=True)
            with conn:
                assert_identity(conn, self.cfg)
        finally:
            conn.close()

    def record(self, receipt):
        from psycopg2.extras import RealDictCursor
        conn = open_connection(self.cfg)
        try:
            with conn:
                assert_identity(conn, self.cfg)
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    # All receipt decisions serialize on one fixed lock in a
                    # dedicated database. No DDL or mutable row operations.
                    cur.execute("SELECT pg_catalog.pg_advisory_xact_lock(81092, 1)")
                    cur.execute("SELECT * FROM lgd_b9_capture.receipts LIMIT %s", (LIMIT + 1,))
                    rows = cur.fetchall()
                    outcome = decide(rows, receipt)
                    if outcome == "captured":
                        cur.execute("""
                            INSERT INTO lgd_b9_capture.receipts (
                              run_id,kind,business_key,message_id,body_digest,customer_id,
                              contact_id,order_id,order_item_id,price_plan_id,subscription_id,
                              payment_id,paid_at,amount_net,amount_tax,amount_total
                            ) VALUES (
                              %(run_id)s,%(kind)s,%(business_key)s,%(message_id)s,%(body_digest)s,
                              %(customer_id)s,%(contact_id)s,%(order_id)s,%(order_item_id)s,
                              %(price_plan_id)s,%(subscription_id)s,%(payment_id)s,%(paid_at)s,
                              %(amount_net)s,%(amount_tax)s,%(amount_total)s
                            )
                        """, asdict(receipt))
            # Context manager has committed; never acknowledge pre-commit.
            return outcome
        finally:
            conn.close()
