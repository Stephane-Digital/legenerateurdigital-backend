"""C2 C.1: explicit additive TEST Business schema, never an automatic migration."""
import hashlib
import preprod_schema as core

NAME="lgd_preprod_business"
VERSION="b73c2c_v1"
DDL=(
    "CREATE SCHEMA lgd_preprod_business",
    "REVOKE ALL ON SCHEMA lgd_preprod_business FROM PUBLIC",
    """CREATE TABLE lgd_preprod_business.coach_profiles (
      id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
      profile_json TEXT NOT NULL, intent VARCHAR(50), level VARCHAR(50), time_per_day INTEGER,
      created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP NOT NULL,
      CONSTRAINT uq_coach_profiles_user_id UNIQUE(user_id))""",
    "CREATE INDEX ix_coach_profiles_user_id ON lgd_preprod_business.coach_profiles(user_id)",
    """CREATE TABLE lgd_preprod_business.business_assets (
      id UUID PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
      project_scope TEXT NOT NULL, filename TEXT NOT NULL,
      size_bytes BIGINT NOT NULL CHECK(size_bytes>0), sha256 TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('pending','ready','deleting')),
      created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE INDEX ix_business_assets_owner ON lgd_preprod_business.business_assets(user_id,created_at)",
    """CREATE TABLE lgd_preprod_business.business_document_memory (
      asset_id UUID PRIMARY KEY REFERENCES lgd_preprod_business.business_assets(id) ON DELETE CASCADE,
      source_sha256 TEXT NOT NULL, extractor_version INTEGER NOT NULL,
      result JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    """CREATE TABLE lgd_preprod_business.schema_manifest (
      version TEXT PRIMARY KEY, digest TEXT NOT NULL)""",
    "REVOKE ALL ON ALL TABLES IN SCHEMA lgd_preprod_business FROM PUBLIC",
    "REVOKE ALL ON ALL SEQUENCES IN SCHEMA lgd_preprod_business FROM PUBLIC",
)
DIGEST=hashlib.sha256("\n".join(DDL).encode()).hexdigest()
COLUMNS={
    "coach_profiles":{"id","user_id","profile_json","intent","level","time_per_day","created_at","updated_at"},
    "business_assets":{"id","user_id","project_scope","filename","size_bytes","sha256","state","created_at"},
    "business_document_memory":{"asset_id","source_sha256","extractor_version","result","created_at"},
    "schema_manifest":{"version","digest"},
}


def _exists(cur):
    cur.execute("SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=%s)",(NAME,))
    return cur.fetchone()[0]


def _verify(cur):
    cur.execute("""SELECT pg_get_userbyid(nspowner)=current_user FROM pg_namespace WHERE nspname=%s""",(NAME,))
    if cur.fetchone() != (True,):
        raise core.SchemaRejected("TEST Business schema owner mismatch")
    cur.execute("""SELECT c.relname,c.relkind,pg_get_userbyid(c.relowner)=current_user
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s""",(NAME,))
    relations=cur.fetchall()
    if ({n for n,k,_ in relations if k=="r"} != set(COLUMNS)
            or any(k not in {"r","i","S"} or not owned for _,k,owned in relations)):
        raise core.SchemaRejected("TEST Business schema inventory mismatch")
    cur.execute("SELECT table_name,column_name FROM information_schema.columns WHERE table_schema=%s",(NAME,))
    found={}
    for table,col in cur.fetchall():
        found.setdefault(table,set()).add(col)
    if found != COLUMNS:
        raise core.SchemaRejected("TEST Business columns mismatch")
    cur.execute("SELECT version,digest FROM lgd_preprod_business.schema_manifest")
    if cur.fetchall() != [(VERSION,DIGEST)]:
        raise core.SchemaRejected("TEST Business manifest mismatch")


def verify(conn,expected):
    core.verify_schema(conn,expected)
    with conn.cursor() as cur:
        _verify(cur)


def install(conn,expected):
    """Explicit invocation on an isolated connection; owns one transaction."""
    if expected not in core.TARGETS or conn.autocommit:
        raise core.SchemaRejected("TEST Business migration target refused")
    try:
        core.verify_schema(conn,expected)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL search_path TO pg_catalog, public")
            cur.execute("SET LOCAL lock_timeout='10s'")
            cur.execute("SET LOCAL statement_timeout='30s'")
            cur.execute("SELECT pg_advisory_xact_lock(81096,2)")
            if _exists(cur):
                _verify(cur)
                result="verified"
            else:
                for sql in DDL:
                    cur.execute(sql)
                cur.execute("INSERT INTO lgd_preprod_business.schema_manifest(version,digest) VALUES (%s,%s)",(VERSION,DIGEST))
                _verify(cur)
                result="installed"
        core.verify_schema(conn,expected)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise core.SchemaRejected("TEST Business schema install refused") from None


def hosted_schema(config,*,apply=False):
    """Pinned Render TEST identity; explicit maintenance or read-only verify."""
    import psycopg2
    import preprod_bootstrap as boot
    boot.verify_database(config)
    conn=None
    try:
        conn=psycopg2.connect(host=config.host,port=5432,dbname=boot.DB,user=boot.ROLE,
            password=config.password,sslmode="require",connect_timeout=5,
            options="-c statement_timeout=60000" if apply else "-c statement_timeout=5000 -c default_transaction_read_only=on")
        if not conn.info.ssl_in_use:
            raise core.SchemaRejected("TEST SSL required")
        conn.set_session(readonly=not apply,autocommit=False)
        if apply:
            result=install(conn,(boot.DB,boot.ROLE))
            print("LGD TEST BUSINESS SCHEMA "+result.upper(),flush=True)
        else:
            verify(conn,(boot.DB,boot.ROLE))
            conn.rollback()
    except Exception:
        raise boot.PreprodRejected("TEST Business schema unavailable") from None
    finally:
        if conn is not None:
            conn.close()
