"""Restricted preproduction API, not the production application.
Only synthetic accounts and the already installed core schema.
"""
from dataclasses import dataclass, field
import hashlib
import hmac
import os
import re
import sys
from fastapi import FastAPI, APIRouter, Request, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
import psycopg2
import preprod_bootstrap as boot
import preprod_schema as schema

ORIGIN = boot.FRONT
BACKEND = "https://lgd-trial-shield-backend-test.onrender.com"
KEYS = ("LGD_PREPROD_ACCESS_KEY","LGD_PREPROD_JWT_SECRET",
        "LGD_PREPROD_ADMIN_KEY","LGD_PREPROD_HMAC_SECRET")
ALLOWED = {
    ("POST","/auth/register"), ("POST","/auth/login"), ("POST","/auth/logout"),
    ("GET","/auth/me"), ("GET","/auth/subscription"),
    ("GET","/auth/activate-token"), ("POST","/auth/activate-token"),
    ("POST","/auth/consume-token"), ("GET","/ai-quota/status"),
    ("GET","/admin/trial-shield/access"), ("GET","/admin/trial-shield/checks"),
    ("POST","/admin/trial-shield/checks/{check_id}/review"),
}
BLOCK_EXTRA = ("SMTP_", "MAIL_", "STRIPE_", "PAYPAL_", "OAUTH_", "CLOUDFLARE_",
               "GOOGLE_", "AZURE_", "SENTRY_", "DATABASE_", "PG")
ALLOWED_EXTRA = {"DATABASE_URL"}


@dataclass(frozen=True)
class Runtime:
    db: boot.Config
    keys: tuple[str,...] = field(repr=False)


def load_runtime(env=None):
    e=os.environ if env is None else env
    db=boot.load_config(e)
    if e.get("LGD_PREPROD_RUNTIME")!="business-v1" or e.get("LGD_PREPROD_SCHEMA_INIT")!="off":
        raise boot.PreprodRejected("Explicit runtime and schema lock required.")
    if any(v and k not in ALLOWED_EXTRA and k.startswith(BLOCK_EXTRA) for k,v in e.items()):
        raise boot.PreprodRejected("Unexpected external or database environment settings.")
    if any(e.get(k) for k in ("ALGORITHM","JWT_ALGORITHM","JWT_EXPIRE_MINUTES","ACCESS_TOKEN_EXPIRE_MINUTES","BACKEND_URL","FRONTEND_URL","CORS_ORIGINS","ADMIN_EMAILS")):
        raise boot.PreprodRejected("Runtime configuration must be isolated.")
    keys=tuple(e.get(k,"") for k in KEYS)
    if len(set(keys))!=4 or any(not re.fullmatch(r"[A-Za-z0-9_-]{48,256}",k) for k in keys):
        raise boot.PreprodRejected("Four distinct TEST secrets required.")
    return Runtime(db,keys)


def verify_installed(config):
    conn=None
    try:
        boot.verify_database(config)
        conn=psycopg2.connect(host=config.host,port=5432,dbname=boot.DB,user=boot.ROLE,
            password=config.password,sslmode="require",connect_timeout=5,
            options="-c statement_timeout=5000 -c default_transaction_read_only=on")
        conn.set_session(readonly=True,autocommit=True)
        schema.verify_schema(conn,(boot.DB,boot.ROLE))
    except Exception:
        raise boot.PreprodRejected("Required TEST schema unavailable.") from None
    finally:
        if conn is not None:
            conn.close()


def reject_python_egress(event,args):
    # Defense in depth for Python HTTP clients; not a network firewall.
    # libpq uses native sockets and is separately pinned to the TEST identity.
    if event in {"socket.connect","socket.sendto","socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr"}:
        # Uvicorn resolves its numeric bind address; no external DNS needed.
        if event=="socket.getaddrinfo" and args and args[0] in ("0.0.0.0","127.0.0.1","::","::1",None):
            return
        if os.getenv("LGD_PREPROD_B5")=="live-rollback-v1" or os.getenv("LGD_PREPROD_B6")=="vercel-rollback-v1":
            from preprod_b5 import permits
            if permits(event,args):
                return
        if os.getenv("LGD_PREPROD_R2_MODE")=="business-storage-test-v1":
            from preprod_r2_runtime import permits as permits_r2
            if permits_r2(event,args):
                return
        raise PermissionError("Preproduction outbound Python network disabled")


def configure_runtime(runtime):
    from sqlalchemy.engine import URL
    _,jwt,admin,secret=runtime.keys
    identity=hmac.new(secret.encode(),b"lgd-preprod-sio-identity-v1",hashlib.sha256).hexdigest()
    dsn=URL.create("postgresql+psycopg2",username=boot.ROLE,password=runtime.db.password,
        host=runtime.db.host,port=5432,database=boot.DB,
        query={"sslmode":"require","connect_timeout":"5","options":"-c timezone=UTC -c statement_timeout=15000"})
    os.environ.update({
        "DATABASE_URL":dsn.render_as_string(hide_password=False),
        "SECRET_KEY":jwt,"JWT_SECRET":jwt,"ALGORITHM":"HS256","ACCESS_TOKEN_EXPIRE_MINUTES":"60",
        "ADMIN_API_KEY":admin,"LGD_ADMIN_KEY":admin,"BACKEND_URL":BACKEND,"FRONTEND_URL":ORIGIN,
        "CORS_ORIGINS":ORIGIN,"OPENAI_API_KEY":"","OPENAI_TEXT_ENDPOINT":"",
        "SUPABASE_KEY":"","SUPABASE_URL":"","SYSTEMEIO_WEBHOOK_SECRET":"",
        "LGD_TRIAL_SHIELD_MODE":"observe","LGD_TRIAL_SHIELD_HMAC_SECRET":secret,
        "LGD_TRIAL_SHIELD_IP_MODE":"off","LGD_TRIAL_TURNSTILE_MODE":"off",
        "LGD_TRIAL_SMS_MODE":"off","LGD_TRIAL_SMS_ALLOW_PAID":"false",
        "LGD_SIO_V2_MODE":"off","LGD_SIO_V2_APPLY_MODE":"internal",
        "LGD_SIO_V2_IDENTITY_SECRET":identity,"LGD_SIO_ACTIVATION_MAIL_MODE":"off",
    })


def _database_guard():
    from sqlalchemy import event
    from database import engine
    @event.listens_for(engine,"connect")
    def check(conn,record):
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database(),current_user,session_user,current_setting('server_version_num')")
                name,user,session,version=cur.fetchone()
            conn.rollback()
            if (name,user,session)!=(boot.DB,boot.ROLE,boot.ROLE) or not 180000<=int(version)<190000 or not conn.info.ssl_in_use:
                raise ValueError("Wrong TEST database")
        except Exception:
            conn.close()
            raise boot.PreprodRejected("Business database connection rejected.") from None
    engine.dispose()


def build_api(access_key, health_check, storage=None, storage_engine=None, memory_engine=None, native_capture=None):
    # Called only by validated Render startup or disposable CI.
    from routes import auth,auth_activation,ai_quota,admin_trial_shield
    from services.auth_service import get_current_user as bearer_user
    from database import get_db
    from sqlalchemy.orm import Session
    app=FastAPI(title="LGD TEST core",docs_url=None,redoc_url=None,openapi_url=None,
                redirect_slashes=False)
    app.dependency_overrides[auth.get_current_user]=bearer_user
    seen=set()
    selected=APIRouter()
    for router in (auth.router,auth_activation.router,ai_quota.router,admin_trial_shield.router):
        for route in router.routes:
            if not isinstance(route,APIRoute):
                continue
            pairs={(method,route.path) for method in route.methods}
            if pairs and pairs<=ALLOWED:
                selected.routes.append(route)
                seen.update(pairs)
    if seen!=ALLOWED:
        raise boot.PreprodRejected("Unexpected business route inventory.")
    app.include_router(selected)
    if native_capture is not None:
        from preprod_native_capture import install as install_capture
        install_capture(app,native_capture)
    if storage is not None:
        from preprod_business_assets import install
        if storage_engine is None:
            from database import engine as storage_engine
        install(app,storage,storage_engine)

    if memory_engine is not None:
        from preprod_alex_memory import install as install_memory
        install_memory(app,memory_engine)

    # Avoid legacy display fallback and automatic quota allocation during GET.
    @app.get("/ai-quota/")
    @app.get("/ai-quota/global")
    def display_quota(db:Session=Depends(get_db),user=Depends(bearer_user)):
        return ai_quota._get_display_quota(db, user)

    @app.get("/health")
    def health(request: Request):
        try:
            health_check()
        except Exception:
            return JSONResponse(status_code=503,content={"status":"unavailable","environment":"test"})
        result = {"status":"ok","environment":"test","database":"verified","schema":schema.VERSION,
                "mode":"business_core","business_routes":True,"external_services":"disabled"}

        if native_capture is not None:
            result["native_capture"]="capture_only"
        if storage is not None:
            result.update(external_services="r2_test_only",business_storage="ready")
        if memory_engine is not None:
            result["alex_memory"]="read_only"
        if os.getenv("LGD_PREPROD_B5")=="live-rollback-v1":
            result["external_services"]="turnstile_test_only"
            result["b5"]="ready"
        if os.getenv("LGD_PREPROD_B6")=="vercel-rollback-v1":
            result.update(external_services="turnstile_test_only",b6="ready")
        if (os.getenv("LGD_PREPROD_B4")=="rollback-v1" and
                hmac.compare_digest(request.headers.get("x-lgd-preprod-key","").encode(),access_key.encode())):
            from preprod_b4 import diagnostic
            result["b4"] = diagnostic(request)
        return result

    @app.middleware("http")
    async def require_test_access(request:Request,call_next):
        origin=request.headers.get("origin")
        public=request.method=="GET" and request.url.path=="/health"
        capture=False
        if native_capture is not None:
            from preprod_native_capture import permitted
            capture=permitted(native_capture,request.method,request.url.path,request.headers.get("host"),
                              request.url.query,origin)
        b5 = (os.getenv("LGD_PREPROD_B5")=="live-rollback-v1"
              and request.url.path in ("/b5","/b5/start","/b5/widget","/b5/verify"))
        b6 = (os.getenv("LGD_PREPROD_B6")=="vercel-rollback-v1"
              and request.url.path in ("/b6","/b6/start","/b6/step"))
        expected = ORIGIN if request.url.path=="/b6/step" else BACKEND
        if b6 and (request.headers.get("host")!=BACKEND.split("//")[1] or request.url.query
                   or (request.method!="GET" and origin!=expected) or (origin and origin!=expected)):
            response=JSONResponse(status_code=403,content={"detail":"TEST request refused"})
        elif b5 and (request.headers.get("host")!=BACKEND.split("//")[1]
                   or (request.method!="GET" and origin!=BACKEND)
                   or (origin and origin!=BACKEND) or request.url.query):
            response=JSONResponse(status_code=403,content={"detail":"TEST request refused"})
        elif not b5 and not b6 and origin and origin!=ORIGIN:
            response=JSONResponse(status_code=403,content={"detail":"TEST origin refused"})
        elif not b5 and not b6 and not public and not capture and not hmac.compare_digest(request.headers.get("x-lgd-preprod-key","").encode(),access_key.encode()):
            response=JSONResponse(status_code=401,content={"detail":"TEST access required"})
        else:
            try:
                response=await call_next(request)
            except Exception:
                response=JSONResponse(status_code=503,content={"detail":"TEST service unavailable"})
        response.headers["Cache-Control"]="private, no-store"
        response.headers["X-Robots-Tag"]="noindex, nofollow"
        response.headers["Referrer-Policy"]="no-referrer"
        return response

    app.add_middleware(CORSMiddleware,allow_origins=[ORIGIN],allow_credentials=False,
        allow_methods=["GET","POST"]+(["DELETE"] if storage is not None else []),allow_headers=["Authorization","Content-Type","X-LGD-Preprod-Key","X-LGD-Admin-Key"])
    return app


def create_app():
    runtime=load_runtime()
    verify_installed(runtime.db)
    try:
        from preprod_native_capture import configure as configure_capture
        native_capture=configure_capture(os.environ)
        if native_capture is not None and (
                os.getenv("LGD_PREPROD_BUSINESS_SCHEMA_INIT","off")!="off"
                or os.getenv("LGD_PREPROD_ALEX_SCHEMA_INIT","off")!="off"
                or any(os.getenv("LGD_PREPROD_"+k,"off")!="off" for k in ("B2","B3","B4"))):
            raise boot.PreprodRejected("Native capture conflicts with TEST startup maintenance")
        from preprod_r2_runtime import load_config as storage_config, TestStorage
        from preprod_business_schema import hosted_schema
        config=storage_config(os.environ)
        init=os.getenv("LGD_PREPROD_BUSINESS_SCHEMA_INIT","off")
        if init not in ("off","apply-v1"):
            raise boot.PreprodRejected("Invalid TEST Business schema mode")
        from preprod_alex_schema import hosted as alex_schema
        alex_mode=os.getenv("LGD_PREPROD_ALEX_MODE","off")
        alex_init=os.getenv("LGD_PREPROD_ALEX_SCHEMA_INIT","off")
        if alex_mode not in ("off","read-v1") or alex_init not in ("off","apply-v1"):
            raise boot.PreprodRejected("Invalid TEST Alex mode")
        if alex_init=="apply-v1":
            if alex_mode!="off" or config is not None or init!="off" or any(os.getenv("LGD_PREPROD_"+k,"off")!="off" for k in ("B2","B3","B4","B5","B6","B73C3D")):
                raise boot.PreprodRejected("TEST Alex schema requires exclusive maintenance")
            alex_schema(runtime.db,apply=True)
        if alex_mode=="read-v1":
            if init!="off":
                raise boot.PreprodRejected("Conflicting TEST schema maintenance")
            if any(os.getenv("LGD_PREPROD_"+k,"off")!="off" for k in ("B2","B3","B4","B5","B6","B73C3D")):
                raise boot.PreprodRejected("Conflicting TEST Alex diagnostics")
            alex_schema(runtime.db)
        if init=="apply-v1":
            if config is not None or any(os.getenv("LGD_PREPROD_"+k,"off")!="off" for k in ("B2","B3","B4","B5","B6")):
                raise boot.PreprodRejected("TEST Business schema requires exclusive maintenance")
            hosted_schema(runtime.db,apply=True)
        if config is not None:
            hosted_schema(runtime.db)
        storage=TestStorage(config) if config is not None else None
        from preprod_b73c3d import enabled as diagnostic_enabled
        diagnostic=diagnostic_enabled(os.environ,storage)
        if diagnostic and (alex_mode!="off" or alex_init!="off"):
            raise boot.PreprodRejected("Conflicting TEST Alex diagnostic")
        def health_check():
            verify_installed(runtime.db)
            if storage is not None:
                hosted_schema(runtime.db)
            if alex_mode=="read-v1":
                alex_schema(runtime.db)
        configure_runtime(runtime)
        sys.addaudithook(reject_python_egress)
        _database_guard()
        from services.trial_email_service import _load_lists
        _load_lists()
        from database import engine
        app=build_api(runtime.keys[0],health_check,storage=storage,memory_engine=engine if alex_mode=="read-v1" else None,native_capture=native_capture)
        if diagnostic:
            from database import engine
            from preprod_b73c3d import install
            install(app,storage,engine,runtime.keys[2])
            print("LGD B73C3D DIAGNOSTIC READY",flush=True)
        action = os.getenv("LGD_PREPROD_B2", "off")
        b3 = os.getenv("LGD_PREPROD_B3", "off")
        b4 = os.getenv("LGD_PREPROD_B4", "off")
        b5 = os.getenv("LGD_PREPROD_B5", "off")
        b6 = os.getenv("LGD_PREPROD_B6","off")
        if b6=="vercel-rollback-v1" and action==b3==b4==b5=="off":
            from database import engine
            from preprod_b6 import install
            install(app,engine,runtime)
            print("LGD B6 READY | VERCEL PENDING",flush=True)
        elif b6!="off":
            raise boot.PreprodRejected("Invalid or conflicting B6 mode")
        elif b5 == "live-rollback-v1" and action == b3 == b4 == "off":
            from database import engine
            from preprod_b5 import install
            install(app,engine,runtime)
            print("LGD B5 READY | SITEVERIFY PENDING",flush=True)
        elif b5 != "off":
            raise boot.PreprodRejected("Invalid or conflicting B5 mode")
        elif b4 == "rollback-v1" and action == b3 == "off":
            from database import engine
            from preprod_b4 import run_cases
            run_cases(engine, runtime)
        elif b4 != "off":
            raise boot.PreprodRejected("Invalid or conflicting B4 mode")
        elif b3 == "rollback-v1" and action == "off":
            from database import engine
            from preprod_b3 import run_cases
            run_cases(engine, runtime)
        elif b3 != "off":
            raise boot.PreprodRejected("Invalid or conflicting B3 mode")
        elif action == "rollback-v1":
            from database import engine
            from preprod_b2 import run_cases
            run_cases(engine, runtime)
        elif action != "off":
            raise boot.PreprodRejected("Invalid B2 mode")
    except Exception as exc:
        # Settings exceptions can include input values. Never log their text.
        raise boot.PreprodRejected("TEST business runtime refused: "+type(exc).__name__) from None
    print("LGD PREPROD BUSINESS CORE VERIFIED",flush=True)
    return app
