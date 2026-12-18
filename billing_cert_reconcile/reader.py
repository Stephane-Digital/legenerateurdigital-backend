"""Test-only selected SIO journal read, fail closed. No writer imported."""
from dataclasses import dataclass, field
import os
import re
from urllib.parse import urlsplit, unquote
from billing_cert_test.config import BLOCK_PREFIXES, BLOCK_EXACT, DENIED_PLANS
from .stripe_reader import ACCOUNT, Review, need, ident


@dataclass(frozen=True)
class Settings:
    host: str
    password: str = field(repr=False)
    stripe_key: str = field(repr=False)
    run: str
    contact: int
    plan: int
    payment: int
    charge: str
    price: str


def load(env=None):
    e = os.environ if env is None else env
    keys = {"LGD_B93_MODE","LGD_B93_RUN_ID","LGD_B93_CONTACT_ID","LGD_B93_PLAN_ID",
            "LGD_B93_PAYMENT_ID","LGD_B93_CHARGE_ID","LGD_B93_PRICE_ID","LGD_B93_DB_URL",
            "LGD_B93_DB_HOST","LGD_B93_STRIPE_KEY","LGD_B93_STRIPE_ACCOUNT"}
    need(not any(v and (k in BLOCK_EXACT or k.startswith(BLOCK_PREFIXES)
                       or k.startswith("LGD_B9_") or (k.startswith("LGD_B93_") and k not in keys))
                 for k,v in e.items()), "foreign_settings")
    need(e.get("APP_ENV") == "preproduction" and e.get("RENDER_SERVICE_NAME") == "lgd-billing-reconciliation-test"
         and e.get("RENDER_GIT_BRANCH") == "test/sb3-b9-3-reconciliation"
         and e.get("RENDER_GIT_REPO_SLUG","").lower() == "stephane-digital/legenerateurdigital-backend"
         and e.get("LGD_B93_MODE") == "inspect", "disabled")
    need(e.get("LGD_B93_STRIPE_ACCOUNT") == ACCOUNT, "account_mismatch")
    host = e.get("LGD_B93_DB_HOST","")
    need(re.fullmatch(r"dpg-[a-z0-9]{8,64}-a",host) is not None, "database_host")
    try:
        u = urlsplit(e.get("LGD_B93_DB_URL",""))
        password = unquote(u.password or "")
        need(u.scheme == "postgresql" and u.hostname == host and u.port in (None,5432)
             and u.username == "lgd_billing_cert_read" and u.path == "/lgd_billing_certification_test"
             and not u.query and not u.fragment and len(password)>=24 and not any(ord(c)<33 or ord(c)==127 for c in password), "database_url")
    except (ValueError,TypeError):
        raise Review("database_url") from None
    def number(key):
        value=e.get("LGD_B93_"+key,"")
        need(re.fullmatch(r"[1-9][0-9]{0,18}",value) is not None and int(value)<=2**63-1,"selection")
        return int(value)
    run=e.get("LGD_B93_RUN_ID","")
    contact,plan,payment=(number(k) for k in ("CONTACT_ID","PLAN_ID","PAYMENT_ID"))
    charge,price=e.get("LGD_B93_CHARGE_ID"),e.get("LGD_B93_PRICE_ID")
    need(re.fullmatch(r"[a-f0-9]{32}",run) is not None and plan not in DENIED_PLANS
         and ident(charge,"ch_") and ident(price,"price_"), "selection")
    key=e.get("LGD_B93_STRIPE_KEY","")
    need(re.fullmatch(r"rk_test_[A-Za-z0-9_]{16,256}",key) is not None, "test_restricted_key_required")
    return Settings(host,password,key,run,contact,plan,payment,charge,price)


def read_receipt(s):
    import psycopg2
    from psycopg2.extras import RealDictCursor
    conn=psycopg2.connect(host=s.host, port=5432, dbname="lgd_billing_certification_test",
                        user="lgd_billing_cert_read",password=s.password,connect_timeout=5,
                        sslmode="verify-full", sslrootcert="/etc/ssl/certs/ca-certificates.crt",
                        options="-c search_path=pg_catalog -c statement_timeout=5000 -c lock_timeout=3000 -c default_transaction_read_only=on")
    try:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT current_database(),current_user,session_user,
                current_setting('server_version_num')::integer,current_setting('transaction_read_only'),
                inet_server_port(), coalesce((SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_backend_pid()),false)""")
                db,user,session,version,ro,port,tls=cur.fetchone()
                need((db,user,session,ro,port,tls)==("lgd_billing_certification_test","lgd_billing_cert_read","lgd_billing_cert_read","on",5432,True)
                     and 180000<=version<190000,"database_identity")
                cur.execute("""SELECT rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls,rolinherit,
                EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members WHERE member=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname=current_user)),
                has_database_privilege(current_user,current_database(),'CREATE,TEMP'),
                has_schema_privilege('public','CREATE'),has_schema_privilege('lgd_b9_capture','CREATE'),
                has_table_privilege('lgd_b9_capture.manifest','SELECT'),
                has_table_privilege('lgd_b9_capture.receipts','SELECT'),
                has_table_privilege('lgd_b9_capture.manifest','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES'),
                has_table_privilege('lgd_b9_capture.receipts','INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
                FROM pg_catalog.pg_roles WHERE rolname=current_user""")
                need(cur.fetchone()==(False,)*10+(True,True,False,False),"database_privileges")
                cur.execute("""SELECT n.nspname,c.relname,c.relkind FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND left(n.nspname,3)<>'pg_' AND c.relkind IN ('r','p','v','m','S','f')""")
                need(set(cur.fetchall())=={("lgd_b9_capture","manifest","r"),("lgd_b9_capture","receipts","r")},"database_inventory")
                cur.execute("SELECT version FROM lgd_b9_capture.manifest")
                need(cur.fetchall()==[("sb3-b9-2-v1",)],"database_version")
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""SELECT kind,run_id,contact_id,price_plan_id,customer_id,order_id,order_item_id,
                            subscription_id,payment_id,paid_at,amount_net,amount_tax,amount_total
                            FROM lgd_b9_capture.receipts LIMIT 201""")
                rows=cur.fetchall()
                return selected(s,rows)
    finally:
        conn.close()


def selected(s,rows):
    need(0<len(rows)<=200 and all(r["run_id"]==s.run and r["contact_id"]==s.contact and r["price_plan_id"]==s.plan for r in rows),"receipt_scope")
    sales=[r for r in rows if r["kind"]=="sale"]
    payments=[r for r in rows if r["kind"]=="payment" and r["payment_id"]==s.payment]
    need(len(sales)==len(payments)==1 and not any(r["kind"]=="cancel" for r in rows),"receipt_selection")
    p=payments[0]
    need(all(p[key]==sales[0][key] for key in ("customer_id","order_id","order_item_id"))
         and type(p["subscription_id"]) is int and p["subscription_id"]>0
         and (p["amount_net"],p["amount_tax"],p["amount_total"])==(100,0,100)
         and p["paid_at"] is not None,"receipt_facts")
    return p
