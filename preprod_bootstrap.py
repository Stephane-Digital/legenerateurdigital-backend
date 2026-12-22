"""Read-only Render bootstrap. Intentionally independent from main/database/settings."""
from dataclasses import dataclass, field
import os
import re
from urllib.parse import urlsplit, unquote, parse_qsl

import psycopg2
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import preprod_schema

SERVICE = "lgd-trial-shield-backend-test"
BRANCH = "test/ter-4-2-a-trial-expiration"
CAPTURE_BRANCH = "test/final-prod-3-native-capture"
REPO = "stephane-digital/legenerateurdigital-backend"
DB = "lgd_trial_shield_test"
ROLE = "lgd_test_user"
FRONT = "https://legenerateurdigital-fron-git-121100-stephanes-projects-4f681166.vercel.app"
HOST_PATTERN = re.compile(r"dpg-[a-z0-9]+-a")
# These are not needed in this minimal container. Refuse even a mistakenly
# inherited nonempty credential. The container also contains no provider code.
BLOCKED_PREFIXES = ("OPENAI_", "RESEND_", "SYSTEMEIO_", "SYSTEME_", "LGD_SIO_",
                    "TWILIO_", "LGD_TRIAL_", "SUPABASE_", "AWS_", "S3_", "R2_",
                    "META_", "FACEBOOK_", "INSTAGRAM_", "PINTEREST_",
                    "SECRET_KEY", "JWT_SECRET", "ADMIN_API_KEY", "LGD_ADMIN_KEY")


class PreprodRejected(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    host: str
    password: str = field(repr=False)


def load_config(env=None):
    e = os.environ if env is None else env
    required = {"APP_ENV": "preproduction", "LGD_PREPROD_BOOTSTRAP": "1",
                "RENDER_SERVICE_NAME": SERVICE,
                "LGD_PREPROD_FRONTEND_ORIGIN": FRONT}
    if any(e.get(k) != v for k,v in required.items()):
        raise PreprodRejected("Bootstrap environment identity rejected.")
    if e.get("RENDER_GIT_BRANCH") not in (BRANCH,CAPTURE_BRANCH):
        raise PreprodRejected("Bootstrap TEST branch rejected.")
    if e.get("RENDER_GIT_REPO_SLUG","").lower() != REPO:
        raise PreprodRejected("Bootstrap repository rejected.")
    if any(v and k.startswith(BLOCKED_PREFIXES) for k,v in e.items()):
        raise PreprodRejected("External or business credentials are not allowed in bootstrap.")
    if any(e.get(k) for k in ("PGHOSTADDR","PGSERVICE","PGSERVICEFILE","PGOPTIONS")):
        raise PreprodRejected("Unexpected PostgreSQL environment override.")
    host = e.get("LGD_PREPROD_DB_HOST","")
    if not HOST_PATTERN.fullmatch(host):
        raise PreprodRejected("Expected internal Render PostgreSQL hostname.")
    try:
        url = urlsplit(e.get("DATABASE_URL",""))
        query = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        if (url.scheme not in {"postgres","postgresql","postgresql+psycopg2"}
                or url.hostname != host or url.port not in (None,5432)
                or unquote(url.username or "") != ROLE
                or unquote(url.path) != "/"+DB or url.fragment
                or query not in ([],[("sslmode","require")])
                or not url.password):
            raise ValueError("Invalid DSN")
        password = unquote(url.password)
        if not password or any(ord(c)<32 for c in password):
            raise ValueError("Invalid password")
        return Config(host,password)
    except (ValueError,TypeError):
        raise PreprodRejected("Database URL rejected; expected exact TEST host/database/user.") from None


def verify_database(config):
    # Reconstruct the connection from validated fields; never pass arbitrary
    # DSN options, environment service names or untrusted connection arguments.
    conn = None
    try:
        conn = psycopg2.connect(host=config.host,port=5432,dbname=DB,user=ROLE,
                                password=config.password,sslmode="require",
                                connect_timeout=5,application_name="lgd-preprod-bootstrap",
                                options="-c statement_timeout=5000 -c default_transaction_read_only=on")
        conn.set_session(readonly=True,autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user, current_setting('server_version_num'), current_setting('transaction_read_only')")
            name,role,version,readonly=cur.fetchone()
        if name!=DB or role!=ROLE or not 180000<=int(version)<190000 or readonly!="on":
            raise ValueError("Database identity mismatch")
    except Exception:
        # Never output the DSN, role credentials, host, or provider error details.
        raise PreprodRejected("TEST database identity/read-only verification failed.") from None
    finally:
        if conn is not None:
            conn.close()


def initialize_schema(config):
    conn=None
    try:
        conn=psycopg2.connect(host=config.host,port=5432,dbname=DB,user=ROLE,
            password=config.password,sslmode="require",connect_timeout=5,
            application_name="lgd-preprod-schema",options="-c statement_timeout=60000")
        conn.set_session(readonly=False,autocommit=False)
        result=preprod_schema.apply_schema(conn,(DB,ROLE))
        print("LGD PREPROD SCHEMA "+result.upper(),flush=True)
    except Exception:
        raise PreprodRejected("TEST schema initialization refused or failed.") from None
    finally:
        if conn is not None:
            conn.close()


def create_app():
    config=load_config()
    verify_database(config)
    init=os.getenv("LGD_PREPROD_SCHEMA_INIT","off")
    if init not in {"off","apply-v1"}:
        raise PreprodRejected("Unknown schema initialization mode.")
    if init=="apply-v1":
        initialize_schema(config)
    app=FastAPI(title="LGD preproduction bootstrap",docs_url=None,redoc_url=None,openapi_url=None)
    app.add_middleware(CORSMiddleware,allow_origins=[FRONT],allow_credentials=False,
                       allow_methods=["GET"],allow_headers=[])
    @app.get("/health")
    def health():
        try:
            verify_database(config)
        except PreprodRejected:
            return JSONResponse(status_code=503,content={"status":"unavailable","environment":"test"},
                                headers={"Cache-Control":"no-store"})
        if init=="apply-v1":
            conn=None
            try:
                conn=psycopg2.connect(host=config.host,port=5432,dbname=DB,user=ROLE,
                    password=config.password,sslmode="require",connect_timeout=5,
                    options="-c statement_timeout=5000 -c default_transaction_read_only=on")
                conn.set_session(readonly=True,autocommit=True)
                preprod_schema.verify_schema(conn,(DB,ROLE))
            except Exception:
                return JSONResponse(status_code=503,content={"status":"unavailable","environment":"test"},
                                    headers={"Cache-Control":"no-store"})
            finally:
                if conn is not None:
                    conn.close()
            return JSONResponse(content={"status":"ok","environment":"test","database":"verified",
                "mode":"schema_bootstrap","schema":preprod_schema.VERSION,
                "business_routes":False},headers={"Cache-Control":"no-store"})
        return JSONResponse(content={"status":"ok","environment":"test","database":"verified",
                                     "mode":"read_only_bootstrap","business_routes":False},
                            headers={"Cache-Control":"no-store"})
    return app
