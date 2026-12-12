"""B.4 preproduction only. No raw address is returned, persisted or logged here."""
from contextlib import contextmanager
from hashlib import sha256
import hmac
import ipaddress
import os
import secrets
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from preprod_b2 import CaseFailure, require, _guard
from services.trial_ip_service import trusted_client_ip
from services.trial_risk_engine import assess, Risk
from services.trial_shield_service import pseudonym
from services import trial_decision_service as decisions, turnstile_service as turnstile

# Public-shaped constants used only as local classifier inputs. Never contacted.
SAMPLE = "1.1.1.1"
OTHER = "8.8.8.8"


def _public(value):
    if not isinstance(value, str) or "%" in value or len(value)>45:
        return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if not addr.is_global or addr.is_reserved or addr.is_multicast or getattr(addr,"is_site_local",False):
        return None
    return addr.compressed


def diagnostic(request):
    """Metadata for a key-authenticated operator. Never feeds authorization."""
    peer = _public(getattr(request.client,"host",None))
    raw = request.headers.getlist("x-forwarded-for")
    parts = raw[0].split(",") if len(raw)==1 and len(raw[0])<=512 else []
    chain = [_public(item.strip()) for item in parts] if len(parts)<=8 else []
    cf = request.headers.getlist("cf-connecting-ip")
    edge = _public(cf[0]) if len(cf)==1 else None
    # Optional independent operator check. No forwarding header is accepted as proof.
    expected = request.headers.get("x-lgd-b4-digest","")
    nonce = request.headers.get("x-lgd-b4-nonce","")
    def matches(addr):
        if not addr or len(nonce)!=32 or len(expected)!=64 or not expected.isascii():
            return None
        return hmac.compare_digest(sha256((nonce+"|"+addr).encode()).hexdigest(),expected)
    return dict(ip_mode="off", trust="unverified", peer_public=bool(peer),
                forwarded_present=bool(raw), forwarded_count=len(chain),
                forwarded_all_public=bool(chain) and all(chain),
                edge_public=bool(edge), peer_matches=matches(peer),
                forwarded_matches=[matches(item) for item in chain],edge_matches=matches(edge))


def shared_policy(**signals):
    """Experimental only: keep mailbox limits and review; measure IP pressure separately."""
    baseline = assess(**signals)
    if baseline.decision != "rate_limited" or not any(
            x in baseline.reasons for x in ("ip_limit_10m","ip_limit_24h")):
        return baseline
    mailbox = assess(**dict(signals,ip_10m=None,ip_24h=None))
    return Risk(mailbox.score,mailbox.decision,
                tuple(dict.fromkeys(baseline.reasons+mailbox.reasons+("shared_ip_signal",))),
                mailbox.retry_after)


def _ip_checks():
    def read(host):
        return trusted_client_ip(SimpleNamespace(client=SimpleNamespace(host=host),
            headers={"x-forwarded-for":SAMPLE,"cf-connecting-ip":SAMPLE}))
    require(read(SAMPLE) is None,"default off")
    with patch.dict(os.environ,{"LGD_TRIAL_SHIELD_IP_MODE":"verified_client"}):
        for host in (None,"","127.0.0.1","10.1.1.1","100.64.0.1","169.254.1.1","::1",
                     "fe80::1%eth0","fec0::1","::ffff:192.168.1.1","224.0.0.1","invalid"):
            require(read(host) is None,"ambiguous address")
        require(read(SAMPLE)==read("::ffff:1.1.1.1")==SAMPLE,"mapped address")
        require(read("2606:4700:4700:0000:0000:0000:0000:1111")=="2606:4700:4700::1111","IPv6")


def _expected_host(db, good, receipts):
    token = "b3-"+secrets.token_hex(24)
    reply = SimpleNamespace(status_code=200,json=lambda:good)
    with patch.object(turnstile.requests,"post",return_value=reply) as post:
        turnstile.verify_and_reserve(db,token)
        receipts.append(sha256(token.encode()).hexdigest())
        require(post.call_args.args==(turnstile.SITEVERIFY,) and
                set(post.call_args.kwargs["data"])=={"secret","response"} and
                not post.call_args.kwargs["allow_redirects"], "provider contract")


def _provider_checks(db, receipts):
    # Cover responses not provided by Cloudflare's synthetic success credentials.
    from preprod_bootstrap import FRONT
    from urllib.parse import urlsplit
    host = urlsplit(FRONT).hostname
    require(host and host.endswith(".vercel.app"), "preview hostname")
    good = {"success":True,"hostname":host,"action":turnstile.ACTION}
    with patch.dict(os.environ, {"LGD_TRIAL_TURNSTILE_HOSTNAMES":host}):
        _expected_host(db, good, receipts)
    good = dict(good, hostname="b3.invalid")
    for result,code in ((dict(good,hostname="unrelated.invalid"),400),
                        (dict(good,action="wrong"),400),
                        ({"success":True,"hostname":"example.com"},400),
                        ({"success":False,"error-codes":["internal-error"]},503),
                        ({"success":False,"error-codes":["timeout-or-duplicate"]},400),
                        (None,503)):
        reply = SimpleNamespace(status_code=200,json=lambda:result)
        with patch.object(turnstile.requests,"post",return_value=reply):
            try:
                turnstile.verify_and_reserve(db,"b3-"+secrets.token_hex(24))
            except HTTPException as exc:
                require(exc.status_code==code,"provider error")
            else:
                raise CaseFailure("unexpected proof accepted")
    token = "b3-"+secrets.token_hex(24)
    turnstile.verify_and_reserve(db,token)
    try:
        turnstile.verify_and_reserve(db,token)
    except HTTPException as exc:
        require(exc.status_code==400,"duplicate proof")
    else:
        raise CaseFailure("receipt replay")
    require(len(receipts)==3,"receipt count")


def _network(db, tag, secret, addresses, keys):
    from preprod_b3 import _issue
    from sqlalchemy import text
    ipkey = pseudonym(secret,"ip",SAMPLE)
    def submit(index, ip, expected):
        email = f"b4-{tag}-{index}@example.invalid"
        addresses.append(email)
        _,aid = _issue(db,email)
        keys.append(pseudonym(secret,"activation",str(aid)))
        turnstile.verify_and_reserve(db,"b3-"+secrets.token_hex(24))
        verdict = decisions.evaluate_trial_activation(db,email=email,activation_id=aid,client_ip=ip)
        require(verdict.applied==expected,"decision")
        if expected=="rate_limited":
            require(verdict.retry_after==600,"mailbox limit")
            return
        row = db.execute(text("""
            SELECT ip_key,ip_attempts_10m,ip_attempts_24h,reason_codes,mode,applied_decision
            FROM public.trial_shield_checks WHERE id=:id AND activation_key=:key
        """),dict(id=verdict.check_id,key=keys[-1])).one()
        require(row[0]==(pseudonym(secret,"ip",ip) if ip else None)
                and tuple(row[4:])==("enforce",expected),"pseudonym")
        return row

    for index in range(31):
        row = submit(index,SAMPLE,"allow")
        require(row[1]==row[2]==index,"shared counters")
        if index>=10:
            require("shared_ip_signal" in row[3],"unrecorded pressure")
    require("ip_limit_24h" in row[3],"daily pressure")
    submit(0,OTHER,"deny")
    submit(0,None,"deny")
    submit(0,SAMPLE,"rate_limited")
    submit(31,None,"allow")
    require(submit(32,OTHER,"allow")[1]==1,"distinct network")
    require(db.execute(text("""
        SELECT count(*) FROM public.trial_shield_checks WHERE ip_key=:key
    """),dict(key=ipkey)).scalar_one()==31,"network total")


@contextmanager
def _candidate(secret):
    from preprod_b3 import _isolated
    with _isolated() as receipts, patch.dict(os.environ,{"LGD_TRIAL_SHIELD_HMAC_SECRET":secret}), \
         patch.object(decisions,"assess",shared_policy), patch.object(decisions,"POLICY_VERSION","b4-test"):
        yield receipts


def run_cases(engine,runtime):
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    import preprod_schema
    target = _guard(engine,runtime,campaign="B4")
    phase = "IP"
    addresses,keys = [],[]
    ephemeral = secrets.token_hex(32)
    before = (decisions.assess,decisions.POLICY_VERSION,turnstile.requests,
              os.getenv("LGD_TRIAL_SHIELD_HMAC_SECRET"))
    try:
        _ip_checks()
        phase = "schema"
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                raw = conn.connection.driver_connection
                require(not raw.autocommit and (runtime is None or raw.info.ssl_in_use),"transaction")
                for statement in ("SET LOCAL TIME ZONE 'UTC'","SET LOCAL search_path TO public, pg_catalog",
                                  "SET LOCAL lock_timeout='2s'","SET LOCAL statement_timeout='10s'"):
                    conn.exec_driver_sql(statement)
                preprod_schema.verify_schema(raw,target)
                require(conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(81095,45202)").scalar_one(),"busy")
                with Session(bind=conn,join_transaction_mode="create_savepoint",
                             autoflush=False,expire_on_commit=False) as db, _candidate(ephemeral) as receipts:
                    phase = "turnstile"
                    _provider_checks(db,receipts)
                    phase = "network"
                    _network(db,secrets.token_hex(16),ephemeral.encode(),addresses,keys)
                    db.commit()
                require(outer.is_active,"transaction")
            finally:
                outer.rollback()
            phase = "rollback"
            require(before==(decisions.assess,decisions.POLICY_VERSION,turnstile.requests,
                    os.getenv("LGD_TRIAL_SHIELD_HMAC_SECRET")),"restore")
            _guard(engine,runtime,campaign="B4")
            require(not conn.execute(text("""
                SELECT EXISTS(SELECT 1 FROM public.activation_tokens WHERE email=ANY(:emails))
                    OR EXISTS(SELECT 1 FROM public.trial_shield_checks WHERE activation_key=ANY(:keys))
                    OR EXISTS(SELECT 1 FROM public.trial_shield_turnstile_receipts WHERE token_key=ANY(:receipts))
            """),dict(emails=addresses,keys=keys,receipts=receipts)).scalar_one(),"residue")
    except Exception as exc:
        print("LGD B4 FAILED",phase,type(exc).__name__,flush=True)
        raise CaseFailure("B4 rejected") from None
    print("LGD B4 SHARED IP VERIFIED | TURNSTILE MOCK VERIFIED | ROLLBACK VERIFIED | IP OFF",flush=True)
