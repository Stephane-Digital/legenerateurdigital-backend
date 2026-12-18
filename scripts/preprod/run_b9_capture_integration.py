"""Destructive provisioning ONLY of a fresh local disposable PostgreSQL 18 CI DB.

Never run with Render credentials or production environment. Does not connect
to Stripe/Systeme.io, does not install the LGD business schema, and does not
modify existing databases. Needs the postgres:18 local CI service.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
import os
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import psycopg2
from fastapi.testclient import TestClient

from billing_cert_test.app import build_app, PREFIX
from billing_cert_test.config import CI_DB, CI_ROLE, load_config, ci_server_address
from billing_cert_test.intake import authenticate, parse, Reject
from billing_cert_test.journal import Journal, open_connection, assert_identity
from test_billing_cert_test import fixture_env, body, signed, PASSWORD

ADMIN = "b9_ci_owner"
ADMIN_PASSWORD = "fixture-ci-owner-password-no-live-secret"


def provision():
    if (os.getenv("APP_ENV") != "test" or os.getenv("LGD_B9_CI_DISPOSABLE") != "1"
            or any(v and k.startswith(("RENDER_", "DATABASE_", "PG", "STRIPE_", "SYSTEMEIO_"))
                   for k, v in os.environ.items())):
        raise RuntimeError("Explicit local disposable CI environment required.")
    conn = psycopg2.connect(host="127.0.0.1", port=5432, dbname=CI_DB, user=ADMIN,
                            password=ADMIN_PASSWORD, sslmode="disable", connect_timeout=5)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(),current_user,session_user,"
                        "current_setting('server_version_num')::integer,host(inet_server_addr()),inet_server_port()")
            db, role, session, version, host, port = cur.fetchone()
            if (db, role, session, port) != (CI_DB, ADMIN, ADMIN, 5432) \
                    or not 180000 <= version < 190000 or not ci_server_address(host):
                raise RuntimeError("Wrong disposable PostgreSQL identity.")
            cur.execute("""SELECT count(*) FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname NOT IN ('pg_catalog','information_schema')
                AND left(n.nspname,3)<>'pg_' AND c.relkind IN ('r','p','v','m','S','f')""")
            if cur.fetchone()[0] != 0:
                raise RuntimeError("Refusing nonempty CI database.")
            cur.execute("SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname=%s)", (CI_ROLE,))
            if cur.fetchone()[0]:
                raise RuntimeError("Refusing existing CI capture role.")
            cur.execute("CREATE ROLE lgd_billing_cert_ci LOGIN NOINHERIT NOSUPERUSER "
                        "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %s", (PASSWORD,))
            cur.execute((ROOT / "billing_cert_test/provision.sql").read_text())
    finally:
        conn.close()


class RealCapture(unittest.TestCase):
    def test_isolated_http_transactional_capture(self):
        cfg = load_config(fixture_env(ci=True), ci=True)
        journal = Journal(cfg)
        journal.health()
        client = TestClient(build_app(cfg, journal))

        def post(kind, value=None, message=None):
            raw, headers = signed(cfg, kind, value, message=message)
            return client.post(PREFIX + "/" + kind, content=raw, headers=headers)

        def rows():
            conn = open_connection(cfg)
            try:
                with conn:
                    assert_identity(conn, cfg)
                    with conn.cursor() as cur:
                        cur.execute("SELECT kind, payment_id FROM lgd_b9_capture.receipts ORDER BY kind,payment_id")
                        return cur.fetchall()
            finally:
                conn.close()

        self.assertEqual(rows(), [])
        self.assertEqual(post("payment").status_code, 409)
        self.assertEqual(rows(), [])
        self.assertEqual(post("sale").json()["status"], "captured")
        self.assertEqual(post("sale", message="retry-sale").json()["status"], "duplicate")
        # Independent concurrent requests, one payment row and no second capture.
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda i: post("payment", message="parallel"+str(i)).json()["status"],
                                     range(4)))
        self.assertEqual(outcomes.count("captured"), 1)
        self.assertEqual(outcomes.count("duplicate"), 3)
        self.assertEqual(rows(), [("payment", 900011), ("sale", None)])

        # Force an error AFTER a valid append, before commit; verify rollback.
        raw, headers = signed(cfg, "payment", body("payment", 900012), message="rollback-payment")
        data, msg, digest = authenticate(cfg.scope, "payment", raw, headers)
        receipt = parse(cfg.scope, "payment", data, msg, digest)
        conn = open_connection(cfg)
        try:
            with self.assertRaises(psycopg2.Error):
                with conn:
                    assert_identity(conn, cfg)
                    with conn.cursor() as cur:
                        values = asdict(receipt)
                        cols = tuple(values)
                        query = "INSERT INTO lgd_b9_capture.receipts (" + ",".join(cols) + ") VALUES (" \
                                + ",".join(["%s"]*len(cols)) + ")"
                        cur.execute(query, tuple(values.values()))
                        cur.execute("SELECT 1/0")
            self.assertEqual(rows(), [("payment", 900011), ("sale", None)])
            # Application role cannot UPDATE, DELETE, TRUNCATE, create schema,
            # or create tables even in its own schema.
            for sql in ("UPDATE lgd_b9_capture.receipts SET amount_total=100",
                        "DELETE FROM lgd_b9_capture.receipts",
                        "TRUNCATE lgd_b9_capture.receipts",
                        "CREATE TABLE lgd_b9_capture.forbidden (id int)",
                        "CREATE TABLE public.forbidden (id int)",
                        "CREATE SCHEMA forbidden",
                        "CREATE TEMP TABLE forbidden (id int)"):
                with self.subTest(sql=sql):
                    with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                        with conn:
                            with conn.cursor() as cur:
                                cur.execute(sql)
        finally:
            conn.close()
        self.assertEqual(post("payment", body("payment", 900012), "rollback-payment").json()["status"], "captured")
        self.assertEqual(post("cancel").json()["status"], "captured")
        self.assertEqual(post("payment", body("payment", 900013), "late").status_code, 409)
        self.assertEqual(rows(), [("cancel", None), ("payment", 900011), ("payment", 900012), ("sale", None)])
        # Another run or conflicting subscription cannot reuse this DB.
        with self.assertRaises(Reject) as rejected:
            journal.record(replace(receipt, run_id="a"*32))
        self.assertEqual(rejected.exception.status, 409)
        self.assertEqual(len(rows()), 4)
        print("B9.2: HTTP HMAC, append-only PostgreSQL, replay, concurrency, rollback verified.")


if __name__ == "__main__":
    provision()
    unittest.main()
