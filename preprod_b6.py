"""One bounded TEST journey, one outer transaction. No production application import."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
from fastapi import HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from preprod_b2 import _guard, require, check_result
from preprod_b5 import Widget, configuration
from preprod_bootstrap import FRONT
import preprod_schema

MODE = "vercel-rollback-v1"
HOST = urlsplit(FRONT).hostname


class Journey:
    def __init__(self, engine, runtime, site, secret):
        self.engine, self.runtime = engine, runtime
        self.widget = Widget(site,secret,secrets.token_hex(24),HOST)
        self.email = "lgdb6-"+secrets.token_hex(12)+"@example.invalid"
        self.token = secrets.token_hex(32)
        self.key = secrets.token_hex(32)
        self.until = time.monotonic()+300
        self.stage = "exchange"
        self.conn = None
        self.uid = None
        self.digest = None
        self.failures = 0

    def begin(self):
        target = _guard(self.engine,self.runtime,campaign="B6")
        self.conn = self.engine.connect()
        c = self.conn
        self.tx = c.begin()
        raw = c.connection.driver_connection
        require(not raw.autocommit and (self.runtime is None or raw.info.ssl_in_use),"transaction")
        for sql in ("SET LOCAL TIME ZONE 'UTC'","SET LOCAL search_path TO public, pg_catalog",
                    "SET LOCAL lock_timeout='2s'","SET LOCAL statement_timeout='10s'",
                    "SET LOCAL idle_in_transaction_session_timeout='330s'"):
            c.exec_driver_sql(sql)
        preprod_schema.verify_schema(raw,target)
        c.execute(text("""INSERT INTO public.pending_access
            (email,full_name,status,access_type,plan,starts_at,ends_at,source_event)
            VALUES (:mail,'LGD B6','trial_pending','trial','azur',now()-interval '2 seconds',
                    now()+interval '7 days','lgd_b6')"""),dict(mail=self.email))
        c.execute(text("""INSERT INTO public.activation_tokens(email,token,access_type,plan,expires_at,used)
            VALUES (:mail,:token,'trial','azur',now()+interval '5 minutes',FALSE)"""),
            dict(mail=self.email,token=self.token))

    def close(self):
        if self.conn is None:
            return
        c,self.conn = self.conn,None
        try:
            require(self.tx.is_active,"outer")
            self.tx.rollback()
            from services.trial_shield_service import pseudonym
            mailbox = pseudonym(os.environ["LGD_TRIAL_SHIELD_HMAC_SECRET"].encode(),"mailbox",self.email)
            residue = c.execute(text("""
                SELECT EXISTS(SELECT FROM public.users WHERE email=:mail)
                OR EXISTS(SELECT FROM public.pending_access WHERE email=:mail)
                OR EXISTS(SELECT FROM public.activation_tokens WHERE email=:mail)
                OR EXISTS(SELECT FROM public.ia_quota WHERE user_id=:uid)
                OR EXISTS(SELECT FROM public.user_plan_state WHERE user_id=:uid)
                OR EXISTS(SELECT FROM public.user_entitlements WHERE user_id=:uid)
                OR EXISTS(SELECT FROM public.trial_shield_checks WHERE mailbox_key=:key)
                OR EXISTS(SELECT FROM public.trial_shield_turnstile_receipts WHERE token_key=:digest)
                OR to_regclass('pg_temp.coach_profiles') IS NOT NULL
                OR to_regclass('pg_temp.content_history') IS NOT NULL
                OR to_regclass('pg_temp.business_assets') IS NOT NULL
                OR to_regclass('pg_temp.business_document_memory') IS NOT NULL
            """),dict(mail=self.email,uid=self.uid,key=mailbox,digest=self.digest)).scalar_one()
            require(not residue,"residue")
        finally:
            c.close()

    def identity(self,db):
        from services.auth_service import get_current_user
        user = get_current_user(HTTPAuthorizationCredentials(scheme="Bearer",credentials=self.jwt),db)
        require(user["email"]==self.email and not user.get("is_admin"),"identity")
        if self.uid is not None:
            require(self.uid==user["id"],"owner")
        return user

    def assets(self,db):
        return db.execute(text("""SELECT a.id,a.user_id,a.project_scope,a.filename,a.size_bytes,
            a.sha256,a.state,a.created_at,m.source_sha256,m.extractor_version,m.result,m.created_at,profile_json,h.action,h.payload
            FROM pg_temp.business_assets a JOIN pg_temp.business_document_memory m ON m.asset_id=a.id
            JOIN pg_temp.coach_profiles p ON p.user_id=a.user_id
            JOIN pg_temp.content_history h ON h.user_id=a.user_id
            WHERE a.user_id=:uid"""),dict(uid=self.uid)).one()

    def seed_assets(self,db):
        # Session-local projection of routes/business_assets.py. No object storage access.
        db.execute(text("""CREATE TEMP TABLE business_assets(
            id UUID PRIMARY KEY,user_id BIGINT NOT NULL,project_scope TEXT NOT NULL,filename TEXT NOT NULL,
            size_bytes BIGINT NOT NULL,sha256 TEXT NOT NULL,state TEXT NOT NULL,created_at TIMESTAMPTZ DEFAULT now()
        ) ON COMMIT DROP"""))
        db.execute(text("""CREATE TEMP TABLE business_document_memory(
            asset_id UUID PRIMARY KEY REFERENCES pg_temp.business_assets(id) ON DELETE CASCADE,
            source_sha256 TEXT NOT NULL,extractor_version INTEGER NOT NULL,result JSONB NOT NULL,
            created_at TIMESTAMPTZ DEFAULT now()) ON COMMIT DROP"""))
        db.execute(text("""INSERT INTO pg_temp.business_assets
            (id,user_id,project_scope,filename,size_bytes,sha256,state)
            VALUES(gen_random_uuid(),:uid,'B6','essai.txt',5,:digest,'ready')"""),
            dict(uid=self.uid,digest=hashlib.sha256(b'essai').hexdigest()))
        db.execute(text("""INSERT INTO pg_temp.business_document_memory(asset_id,source_sha256,extractor_version,result)
            SELECT id,sha256,1,jsonb_build_object('text','essai') FROM pg_temp.business_assets"""))
        db.execute(text("CREATE TEMP TABLE coach_profiles(user_id BIGINT PRIMARY KEY,profile_json TEXT NOT NULL) ON COMMIT DROP"))
        db.execute(text("CREATE TEMP TABLE content_history(user_id BIGINT,action TEXT,payload TEXT) ON COMMIT DROP"))
        db.execute(text("INSERT INTO pg_temp.coach_profiles VALUES(:uid,:profile)"),
                   dict(uid=self.uid,profile=json.dumps({"project":"LGD B6"})))
        db.execute(text("INSERT INTO pg_temp.content_history VALUES(:uid,'draft','Document B6')"),dict(uid=self.uid))
        self.before = self.assets(db)

    def perform(self,op,data):
        from routes import auth_activation as activation, ai_quota
        from services import turnstile_service as ts
        from services.auth_service import login_user
        from services.ai_generation_access import require_generation_access
        if op == "exchange":
            self.begin()
        with Session(bind=self.conn,join_transaction_mode="create_savepoint",autoflush=False,expire_on_commit=False) as db:
            if op in ("exchange","activate"):
                marker = ts._test_widget.set(self.widget)
                try:
                    link = activation.ActivationTokenPayload(token=self.token)
                    if op=="exchange":
                        meta=activation.activate_token(link,Response(),db)
                        require(meta["valid"] and meta["turnstile"]["required"] and
                                meta["turnstile"]["action"]==ts.ACTION,"widget")
                        self.stage="activate"
                        self.key=secrets.token_hex(32)
                        return dict(email=self.email,turnstile=dict(meta["turnstile"],cdata=self.widget.challenge),
                                    session=self.key)
                    proof=data.get("proof","")
                    require(isinstance(proof,str) and 0<len(proof)<=2048,"proof")
                    payload=activation.ConsumeTokenPayload(token=self.token,email=self.email,full_name="LGD B6",
                        password=data["password"],turnstile_token=proof)
                    response=activation.consume_token(payload,db=db)
                    require(response.status_code==200,"activation")
                    self.jwt=json.loads(response.body)["access_token"]
                    self.uid=self.identity(db)["id"]
                    self.digest=hashlib.sha256(proof.encode()).hexdigest()
                    require(db.execute(text("SELECT count(*) FROM public.trial_shield_turnstile_receipts WHERE token_key=:k"),
                                       dict(k=self.digest)).scalar_one()==1,"receipt")
                    try:
                        activation.activate_token(link,Response(),db)
                    except HTTPException as exc:
                        require(exc.status_code==400,"link")
                    else:
                        raise ValueError("link replay")
                    self.jwt=None
                    self.stage="login"
                    return {"activated":True}
                finally:
                    ts._test_widget.reset(marker)
            if op=="login":
                self.jwt=login_user(db,self.email,data["password"])["access_token"]
                self.identity(db)
                self.seed_assets(db)
                db.commit()
                self.stage="dashboard"
                return {"authenticated":True}
            user=self.identity(db)
            if op=="expire":
                require(db.execute(text("""UPDATE public.pending_access SET starts_at=now()-interval '8 days',
                    ends_at=now()-interval '1 day' WHERE email=:mail AND source_event='lgd_b6'
                    AND status='trial_active' AND access_type='trial'"""),dict(mail=self.email)).rowcount==1,"window")
                db.commit()
            status=ai_quota.get_quota_status(Response(),db,user)
            if op=="dashboard":
                check_result("A",status)
                require_generation_access(db,self.uid)
                self.stage="expire"
            elif op=="expire":
                require(status["access_reason"]=="trial_expired" and status["subscription_inactive"]
                        and not status["generation_available"] and all(status[k]==0 for k in
                        ("available","monthly_remaining","daily_remaining","monthly_limit","daily_limit")),"expired")
                try:
                    require_generation_access(db,self.uid)
                except HTTPException as exc:
                    require(exc.status_code==402 and exc.detail["code"]=="TRIAL_EXPIRED","denial")
                else:
                    raise ValueError("generation")
                require(self.assets(db)==self.before,"assets")
                self.stage="complete"
            else:
                raise ValueError("stage")
            return {k:status[k] for k in ("monthly_remaining","daily_remaining","monthly_limit",
                "daily_limit","access_reason","effective_plan","available","generation_available")}


class Gate:
    def __init__(self,factory):
        self.factory=factory
        self.lock=threading.Lock()
        self.current=None
        self.timer=None

    def clear(self):
        if self.timer:
            self.timer.cancel()
        old,self.current=self.current,None
        if old:
            old.close()

    def timeout(self,journey):
        with self.lock:
            if self.current is journey:
                try:
                    self.clear()
                except Exception:
                    print("LGD B6 CLEANUP UNCONFIRMED",flush=True)

    def start(self):
        with self.lock:
            self.clear()
            j=self.current=self.factory()
            self.timer=threading.Timer(300,self.timeout,args=(j,))
            self.timer.daemon=True
            self.timer.start()
            return {"code":j.key}

    def run(self,key,op,data):
        with self.lock:
            j=self.current
            if not j or not hmac.compare_digest(j.key,key):
                raise HTTPException(401,"Session invalide ou expirée.")
            if time.monotonic()>=j.until:
                self.clear()
                raise HTTPException(401,"Session expirée.")
            if op!=j.stage and not (op=="dashboard" and j.stage=="expire"):
                raise HTTPException(409,"Étape déjà utilisée ou inaccessible.")
            try:
                result=j.perform(op,data)
                if op=="expire":
                    self.clear()
                    result.update(rollback=True,preserved=True,denied=True)
                    print("LGD B6 TURNSTILE | ACTIVATION | LOGIN | DASHBOARD | EXPIRY | TEMP ASSETS | ROLLBACK VERIFIED",flush=True)
                return result
            except HTTPException as exc:
                if op=="login" and exc.status_code==401 and j.failures<2:
                    j.failures+=1
                    raise HTTPException(401,"Mot de passe de test incorrect.") from None
                self.clear()
                print("LGD B6 REJECTED",op,exc.status_code,flush=True)
                raise HTTPException(exc.status_code,"Contrôle refusé. Relance B.6 sur Render.") from None
            except Exception as exc:
                print("LGD B6 FAILED",op,type(exc).__name__,flush=True)
                self.clear()
                raise HTTPException(503,"Contrôle incomplet. Relance B.6 sur Render.") from None


def install(app,engine,runtime):
    _guard(engine,runtime,campaign="B6")
    site,secret=configuration(runtime,b6=True)
    gate=Gate(lambda: Journey(engine,runtime,site,secret))
    template=Path(__file__).with_name("preprod_b6.html").read_text(encoding="utf-8")

    @app.get("/b6")
    async def entry():
        nonce=secrets.token_hex(16)
        return HTMLResponse(template.replace("__NONCE__",nonce).replace("__FRONT__",FRONT),
            headers={"Content-Security-Policy":f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"})

    @app.post("/b6/start")
    def start(request:Request):
        if not hmac.compare_digest(request.headers.get("x-lgd-preprod-key","").encode(),runtime.keys[0].encode()):
            raise HTTPException(401,"Access denied")
        return gate.start()

    @app.post("/b6/step")
    async def step(request:Request):
        auth=request.headers.get("authorization","")
        if not re.fullmatch(r"Bearer [0-9a-f]{64}",auth):
            raise HTTPException(401,"Session invalide.")
        raw=bytearray()
        async for part in request.stream():
            if len(raw)+len(part)>4096:
                raise HTTPException(413,"Taille incorrecte.")
            raw.extend(part)
        try:
            body=json.loads(raw)
        except (ValueError,RecursionError):
            raise HTTPException(400,"Données invalides.") from None
        if not isinstance(body,dict) or body.get("op") not in ("exchange","activate","login","dashboard","expire"):
            raise HTTPException(400,"Étape inconnue.")
        return await run_in_threadpool(gate.run,auth[7:],body["op"],body)
