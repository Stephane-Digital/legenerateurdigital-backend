"""B.5: isolated synthetic activation on the Render TEST origin only."""
from dataclasses import dataclass, field
from hashlib import sha256
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

HOST = "lgd-trial-shield-backend-test.onrender.com"
ORIGIN = "https://" + HOST
PROVIDER = "challenges.cloudflare.com"
COOKIE = "__Host-lgd-b5"
MODE = "live-rollback-v1"
_gate = threading.local()


def permits(event, args):
    # The only exception to the TEST egress guard is one synchronous call
    # in the current thread. Neither address nor destination is caller supplied.
    if event == "socket.getaddrinfo":
        return getattr(_gate,"dns",False) and args[:2] == (PROVIDER,443)
    if event == "socket.connect":
        return (getattr(_gate,"sock",None) is args[0] and
                getattr(_gate,"target",None) == args[1] and args[0] is not None)
    return False


def _connect(address, timeout, source_address=None):
    if address != (PROVIDER,443) or source_address is not None:
        raise PermissionError("B5 destination refused")
    _gate.dns = True
    try:
        candidates = socket.getaddrinfo(PROVIDER,443,type=socket.SOCK_STREAM)
    finally:
        _gate.dns = False
    for family, kind, proto, _, target in candidates[:4]:
        addr = ipaddress.ip_address(target[0])
        if (family not in (socket.AF_INET,socket.AF_INET6) or target[1]!=443
                or not addr.is_global or addr.is_reserved or addr.is_multicast):
            continue
        sock = socket.socket(family,kind,proto)
        sock.settimeout(timeout)
        _gate.sock, _gate.target = sock, target
        try:
            sock.connect(target)
            return sock
        except OSError:
            sock.close()
        finally:
            _gate.sock = _gate.target = None
    raise OSError("Siteverify unreachable")


@dataclass(frozen=True)
class Widget:
    site: str
    secret: str = field(repr=False)
    challenge: str = field(repr=False)
    hostname: str = HOST

    def validate(self, token):
        connection = None
        try:
            connection = http.client.HTTPSConnection(PROVIDER,443,timeout=4,
                                                       context=ssl.create_default_context())
            connection._create_connection = _connect
            connection.request("POST","/turnstile/v0/siteverify",
                body=urlencode({"secret":self.secret,"response":token}),
                headers={"Content-Type":"application/x-www-form-urlencoded","Accept":"application/json"})
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError()
            raw = response.read(16385)
            if len(raw)>16384:
                raise ValueError()
            result = json.loads(raw)
            if not isinstance(result,dict):
                raise ValueError()
        except (OSError,ValueError,http.client.HTTPException):
            raise HTTPException(503,"Siteverify unavailable") from None
        finally:
            if connection is not None:
                connection.close()
        if result.get("success") is True and result.get("cdata") != self.challenge:
            raise HTTPException(400,"Challenge mismatch")
        return result


def configuration(runtime, *, b6=False):
    expected = ("off","vercel-rollback-v1") if b6 else (MODE,"off")
    if ((os.getenv("LGD_PREPROD_B5","off"),os.getenv("LGD_PREPROD_B6","off"))!=expected or os.getenv("APP_ENV")!="preproduction"
            or os.getenv("RENDER_EXTERNAL_HOSTNAME")!=HOST
            or any(os.getenv("LGD_PREPROD_"+key,"off")!="off" for key in ("B2","B3","B4"))):
        raise ValueError("B5 isolation")
    site = os.getenv("LGD_PREPROD_B5_SITE_KEY","")
    secret = os.getenv("LGD_PREPROD_B5_SECRET_KEY","")
    if (not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}",site)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{24,256}",secret)
            or site == secret or site in runtime.keys or secret in runtime.keys
            or "0000000000000000" in site or "0000000000000000" in secret):
        raise ValueError("Dedicated B5 credentials required")
    return site,secret


def exercise(engine, runtime, widget, proof):
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    import preprod_schema
    from preprod_b2 import _exercise, _guard, require
    from services.turnstile_service import _test_widget
    from services.trial_shield_service import pseudonym
    target = _guard(engine,runtime,campaign="B5")
    email = "lgdb5-"+secrets.token_hex(16)+"@example.invalid"
    key = pseudonym(os.environ["LGD_TRIAL_SHIELD_HMAC_SECRET"].encode(),"mailbox",email)
    digest = sha256(proof.encode()).hexdigest()
    with engine.connect() as conn:
        outer = conn.begin()
        try:
            raw = conn.connection.driver_connection
            require(not raw.autocommit and (runtime is None or raw.info.ssl_in_use),"transaction")
            for sql in ("SET LOCAL TIME ZONE 'UTC'","SET LOCAL search_path TO public, pg_catalog",
                        "SET LOCAL lock_timeout='2s'","SET LOCAL statement_timeout='10s'"):
                conn.exec_driver_sql(sql)
            preprod_schema.verify_schema(raw,target)
            with Session(bind=conn,join_transaction_mode="create_savepoint",
                         autoflush=False,expire_on_commit=False) as db:
                ticket = _test_widget.set(widget)
                try:
                    uid = _exercise(db,"A",email,turnstile_token=proof)
                finally:
                    _test_widget.reset(ticket)
                require(db.execute(text("""
                    SELECT count(*) FROM public.trial_shield_turnstile_receipts WHERE token_key=:token
                """),dict(token=digest)).scalar_one()==1,"receipt")
                require(outer.is_active,"transaction")
        finally:
            outer.rollback()
        residue = conn.execute(text("""
            SELECT EXISTS(SELECT 1 FROM public.users WHERE email=:email)
                OR EXISTS(SELECT 1 FROM public.pending_access WHERE email=:email)
                OR EXISTS(SELECT 1 FROM public.activation_tokens WHERE email=:email)
                OR EXISTS(SELECT 1 FROM public.ia_quota WHERE user_id=:uid)
                OR EXISTS(SELECT 1 FROM public.user_plan_state WHERE user_id=:uid)
                OR EXISTS(SELECT 1 FROM public.trial_shield_checks WHERE mailbox_key=:key)
                OR EXISTS(SELECT 1 FROM public.trial_shield_turnstile_receipts WHERE token_key=:token)
        """),dict(email=email,uid=uid,key=key,token=digest)).scalar_one()
        require(not residue,"residue")


def install(app,engine,runtime):
    from preprod_b2 import _guard
    _guard(engine,runtime,campaign="B5")
    site,secret = configuration(runtime)
    sessions = {}
    busy = threading.Lock()
    html = Path(__file__).with_name("preprod_b5.html").read_text(encoding="utf-8")

    def page(challenge=""):
        nonce = secrets.token_hex(16)
        body = html.replace("__NONCE__",nonce).replace("__CHALLENGE__",challenge)
        body = body.replace("__SITE__",site if challenge else "")
        cf = " https://challenges.cloudflare.com" if challenge else ""
        policy = ("default-src 'none'; script-src 'nonce-"+nonce+"'"+cf+
                  "; style-src 'nonce-"+nonce+"'; frame-src "+(cf.strip() or "'none'")+
                  "; connect-src 'self'"+cf+"; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        return HTMLResponse(body,headers={"Content-Security-Policy":policy,"X-Content-Type-Options":"nosniff"})

    @app.get("/b5")
    async def entry():
        return page()

    @app.post("/b5/start")
    async def start(request: Request):
        supplied = request.headers.get("x-lgd-preprod-key","")
        if not hmac.compare_digest(supplied.encode(),runtime.keys[0].encode()):
            raise HTTPException(401,"Access denied")
        now = time.monotonic()
        for k in list(sessions):
            if sessions[k][0]<=now:
                del sessions[k]
        if len(sessions)>=16:
            raise HTTPException(429,"Busy")
        sid = secrets.token_hex(32)
        sessions[sid] = now+300,secrets.token_hex(24)
        response = JSONResponse({"ready":True})
        response.set_cookie(COOKIE,sid,secure=True,httponly=True,samesite="strict",path="/",max_age=300)
        return response

    @app.get("/b5/widget")
    async def widget(request: Request):
        expiry,challenge = sessions.get(request.cookies.get(COOKIE), (0,None))
        if expiry<=time.monotonic():
            raise HTTPException(401,"Session expired")
        return page(challenge)

    @app.post("/b5/verify")
    async def verify(request: Request):
        if request.headers.get("content-type","").split(";")[0]!="text/plain":
            raise HTTPException(415,"Invalid proof")
        sid = request.cookies.get(COOKIE)
        if not sid or sid not in sessions:
            raise HTTPException(401,"Session expired")
        raw = bytearray()
        async for part in request.stream():
            if len(raw)+len(part)>2048:
                raise HTTPException(400,"Invalid proof")
            raw.extend(part)
        if not raw or not raw.isascii() or not all(33<=i<=126 for i in raw):
            raise HTTPException(400,"Invalid proof")
        expiry,challenge = sessions.pop(sid,(0,None))
        if expiry<=time.monotonic():
            raise HTTPException(401,"Session expired")
        if not busy.acquire(blocking=False):
            raise HTTPException(429,"Busy")
        try:
            await run_in_threadpool(exercise,engine,runtime,Widget(site,secret,challenge),raw.decode())
        except HTTPException as exc:
            code = exc.status_code if exc.status_code in (400,403,429,503) else 503
            print("LGD B5 REJECTED",code,flush=True)
            raise HTTPException(code,"Verification rejected") from None
        except Exception as exc:
            print("LGD B5 FAILED",type(exc).__name__,flush=True)
            raise HTTPException(503,"Verification incomplete") from None
        finally:
            busy.release()
        print("LGD B5 SITEVERIFY VERIFIED | ACTIVATION VERIFIED | ROLLBACK VERIFIED",flush=True)
        response = JSONResponse({"verified":True,"rollback":True})
        response.delete_cookie(COOKIE,secure=True,httponly=True,samesite="strict",path="/")
        return response
