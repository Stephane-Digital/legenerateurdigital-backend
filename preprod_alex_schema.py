"""Additive D.4 schema, independently versioned; only explicit TEST maintenance."""
import hashlib
import preprod_schema as core
import preprod_business_schema as business

NAME = "lgd_preprod_alex"
VERSION = "b73d4_v1"
DDL = (
    "CREATE SCHEMA lgd_preprod_alex",
    "REVOKE ALL ON SCHEMA lgd_preprod_alex FROM PUBLIC",
    """CREATE TABLE lgd_preprod_alex.conversation_archive (
        seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        message_id VARCHAR(80) NOT NULL,
        role VARCHAR(16) NOT NULL CHECK(role IN ('user','assistant')),
        content TEXT NOT NULL CHECK(length(content) BETWEEN 1 AND 40000),
        created_at VARCHAR(40) NOT NULL,
        UNIQUE(user_id,message_id))""",
    "CREATE INDEX alex_archive_owner_seq ON lgd_preprod_alex.conversation_archive(user_id,seq DESC)",
    "CREATE TABLE lgd_preprod_alex.schema_manifest (version TEXT PRIMARY KEY,digest TEXT NOT NULL)",
    "REVOKE ALL ON ALL TABLES IN SCHEMA lgd_preprod_alex FROM PUBLIC",
    "REVOKE ALL ON ALL SEQUENCES IN SCHEMA lgd_preprod_alex FROM PUBLIC",
)
DIGEST = hashlib.sha256("\n".join(DDL).encode()).hexdigest()

def _verify(cur):
    cur.execute("SELECT pg_get_userbyid(nspowner)=current_user FROM pg_namespace WHERE nspname=%s",(NAME,))
    if cur.fetchone() != (True,):
        raise core.SchemaRejected("TEST Alex schema owner mismatch")
    cur.execute("""SELECT c.relname,c.relkind,pg_get_userbyid(c.relowner)=current_user
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s""",(NAME,))
    rows = cur.fetchall()
    if ({n for n,k,_ in rows if k=="r"} != {"conversation_archive","schema_manifest"}
            or any(k not in {"r","i","S"} or not owned for _,k,owned in rows)):
        raise core.SchemaRejected("TEST Alex inventory mismatch")
    cur.execute("SELECT table_name,column_name FROM information_schema.columns WHERE table_schema=%s",(NAME,))
    found = {}
    for table,col in cur.fetchall():
        found.setdefault(table,set()).add(col)
    if found != {"conversation_archive":{"seq","user_id","message_id","role","content","created_at"},
                 "schema_manifest":{"version","digest"}}:
        raise core.SchemaRejected("TEST Alex columns mismatch")
    cur.execute("SELECT version,digest FROM lgd_preprod_alex.schema_manifest")
    if cur.fetchall() != [(VERSION,DIGEST)]:
        raise core.SchemaRejected("TEST Alex manifest mismatch")

def verify(conn,expected):
    business.verify(conn,expected)
    with conn.cursor() as cur:
        _verify(cur)

def install(conn,expected):
    if expected not in core.TARGETS or conn.autocommit:
        raise core.SchemaRejected("TEST Alex target refused")
    try:
        business.verify(conn,expected)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL search_path TO pg_catalog, public")
            cur.execute("SET LOCAL lock_timeout='10s'")
            cur.execute("SET LOCAL statement_timeout='30s'")
            cur.execute("SELECT pg_advisory_xact_lock(81096,4)")
            cur.execute("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=%s)",(NAME,))
            if cur.fetchone()[0]:
                _verify(cur)
                result = "verified"
            else:
                for sql in DDL:
                    cur.execute(sql)
                cur.execute("INSERT INTO lgd_preprod_alex.schema_manifest VALUES (%s,%s)",(VERSION,DIGEST))
                _verify(cur)
                result = "installed"
        business.verify(conn,expected)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise core.SchemaRejected("TEST Alex schema install refused") from None

def hosted(config,*,apply=False):
    import psycopg2
    import preprod_bootstrap as boot
    boot.verify_database(config)
    conn = None
    try:
        conn = psycopg2.connect(host=config.host,port=5432,dbname=boot.DB,user=boot.ROLE,
            password=config.password,sslmode="require",connect_timeout=5,
            options="-c statement_timeout=60000" if apply else "-c statement_timeout=5000 -c default_transaction_read_only=on")
        if not conn.info.ssl_in_use:
            raise core.SchemaRejected("TEST SSL required")
        conn.set_session(readonly=not apply,autocommit=False)
        if apply:
            print("LGD TEST ALEX SCHEMA "+install(conn,(boot.DB,boot.ROLE)).upper(),flush=True)
        else:
            verify(conn,(boot.DB,boot.ROLE))
            conn.rollback()
    except Exception:
        raise boot.PreprodRejected("TEST Alex schema unavailable") from None
    finally:
        if conn is not None:
            conn.close()
