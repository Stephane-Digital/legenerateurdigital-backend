"""One opt-in, rollback-only decision suite before ASGI startup. Never a route."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import secrets
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

import preprod_schema
from preprod_b2 import CaseFailure, require, _guard
from routes import auth_activation as activation, admin_trial_shield as admin
from services import trial_email_service as domains, turnstile_service as turnstile
from services.trial_decision_service import evaluate_trial_activation
from services.trial_shield_service import pseudonym

CASES = ("first", "repeat", "legitimate", "revoked", "expired", "confirmed",
         "prior_wins", "throttle", "proof", "independent")
REVIEW = {"legitimate", "revoked", "expired", "confirmed", "prior_wins", "throttle"}


@contextmanager
def _isolated():
    # Only called at startup, before the application can accept requests.
    allowed, disposable = domains._load_lists()
    secret = secrets.token_hex(32)
    receipts = []
    def post(url, *, data, timeout, allow_redirects):
        require(url == turnstile.SITEVERIFY and data["secret"] == secret
                and not allow_redirects, "provider boundary")
        token = data["response"]
        require(token.startswith("b3-"), "unexpected input")
        receipts.append(sha256(token.encode()).hexdigest())
        return SimpleNamespace(status_code=200, json=lambda: {
            "success": token != "b3-invalid", "action": turnstile.ACTION,
            "hostname": "b3.invalid"})
    env = {"LGD_TRIAL_SHIELD_MODE":"enforce", "LGD_TRIAL_TURNSTILE_MODE":"required",
           "LGD_TRIAL_TURNSTILE_SITE_KEY":"b3-only",
           "LGD_TRIAL_TURNSTILE_SECRET_KEY":secret,
           "LGD_TRIAL_TURNSTILE_HOSTNAMES":"b3.invalid"}
    # Do not patch the shared requests library or weaken any access dependency.
    with patch.object(turnstile, "requests", SimpleNamespace(
            post=post, RequestException=turnstile.requests.RequestException)), \
         patch.object(domains, "_load_lists", return_value=(allowed, disposable | {"review.invalid"})), \
         patch.dict(os.environ, env):
        yield receipts


def _issue(db, email, used=False):
    token = secrets.token_hex(32)
    aid = db.execute(text("""
        INSERT INTO public.activation_tokens(email,token,access_type,plan,expires_at,used)
        VALUES (:email,:token,'trial','azur',now()+interval '1 hour',:used) RETURNING id
    """), dict(email=email,token=token,used=used)).scalar_one()
    return token, aid


def _attempt(db, email, token, expected, proof=None, *, activated=False):
    payload = activation.ConsumeTokenPayload(email=email,token=token,
        password=secrets.token_urlsafe(32),
        turnstile_token="b3-"+secrets.token_hex(32) if proof is None else proof)
    try:
        response = activation.consume_token(payload, db=db)
    except HTTPException as exc:
        require(exc.status_code == expected == 400, "unexpected rejection")
    else:
        require(response.status_code == expected, "response")
        if expected != 200:
            require("set-cookie" not in response.headers and b"access_token" not in response.body,
                    "refusal credentials")
        if expected == 429:
            require(response.headers.get("retry-after") == "600", "retry")
    # Denied attempts may retain receipts and decisions only. Never consume a link.
    state = db.execute(text("""
        SELECT p.status,t.used,
          (SELECT count(*) FROM public.users WHERE email=:email),
          (SELECT count(*) FROM public.users u JOIN public.ia_quota q ON q.user_id=u.id
            WHERE u.email=:email AND q.feature='global' AND q.credits=150000)
        FROM public.pending_access p JOIN public.activation_tokens t ON t.email=p.email
        WHERE p.email=:email AND t.token=:token
    """), dict(email=email,token=token)).one()
    active = activated or expected == 200
    require(tuple(state) == (("trial_active",True,1,1) if active else
                             ("trial_pending",False,0,0)), "activation state")


def _decision(db, key, expected):
    row = db.execute(text("""
        SELECT id,mode,recommended_decision,applied_decision,review_event_id
        FROM public.trial_shield_checks WHERE activation_key=:key ORDER BY id DESC LIMIT 1
    """), {"key":key}).one()
    require(tuple(row)[1:4] == ("enforce",expected,expected), "decision")
    return row[0], row[4]


def _review(db, actor, check, action):
    reasons = {"allow":"legitimate_user","deny":"confirmed_abuse","revoke":"administrative_correction"}
    payload = admin.ReviewAction(action=action,reason=reasons[action])
    return admin.review(check,payload,Response(),admin_id=actor,db=db)["id"]


def _case(db, case, email, actor, secret):
    now = datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(seconds=5)
    db.execute(text("""
        INSERT INTO public.pending_access
        (email,full_name,status,access_type,plan,starts_at,ends_at,source_event)
        VALUES (:email,'B3','trial_pending','trial','azur',:start,:end,'lgd_b3')
    """), dict(email=email,start=now,end=now+timedelta(days=7)))
    token, aid = _issue(db,email)
    key = pseudonym(secret,"activation",str(aid))
    db.commit()  # Release the session savepoint only.

    def prior():
        _, previous = _issue(db,email,True)
        verdict = evaluate_trial_activation(db,email=email,activation_id=previous)
        require(verdict.applied=="allow" and verdict.check_id is not None, "prior grant")
        db.commit()

    if case in ("first","independent"):
        _attempt(db,email,token,200)
        _decision(db,key,"allow")
        _attempt(db,email,token,400,activated=True)
    elif case=="proof":
        _attempt(db,email,token,400,"")
        _attempt(db,email,token,400,"b3-invalid")
        require(not db.execute(text("SELECT count(*) FROM public.trial_shield_checks WHERE activation_key=:k"),
                               dict(k=key)).scalar_one(), "premature decision")
    elif case=="repeat":
        prior()
        _attempt(db,email,token,403)
        check,_ = _decision(db,key,"deny")
        try:
            _review(db,actor,check,"allow")
        except HTTPException as exc:
            require(exc.status_code==404, "not reviewable")
        else:
            raise CaseFailure("overrode previous trial")
        _attempt(db,email,token,403)
    elif case=="throttle":
        for _ in range(3):
            link,_ = _issue(db,email)
            db.commit()
            _attempt(db,email,link,403)
        _attempt(db,email,token,429)
    else:
        proof = "b3-"+secrets.token_hex(32)
        _attempt(db,email,token,403,proof)
        check,_ = _decision(db,key,"review")
        event = _review(db,actor,check,"deny" if case=="confirmed" else "allow")
        if case=="legitimate":
            _attempt(db,email,token,400,proof)
            _attempt(db,email,token,200)
            require(_decision(db,key,"allow")[1]==event, "missing exception audit")
            return
        if case=="revoked":
            _review(db,actor,check,"revoke")
        if case=="expired":
            db.execute(text("""
                UPDATE public.trial_shield_review_events
                SET created_at=now()-interval '25 hours', expires_at=now()-interval '1 hour'
                WHERE id=:eid AND check_id=:cid
            """),dict(eid=event,cid=check))
            db.commit()
        if case=="prior_wins":
            # Simulate another grant while a manual approval is outstanding.
            # A different activation for this mailbox must first pass its own review.
            # Keep the first review outside the 10-minute throttle window.
            db.execute(text("""
                UPDATE public.trial_shield_checks SET created_at=now()-interval '11 minutes'
                WHERE id=:id AND activation_key=:key
            """), dict(id=check,key=key))
            _, other = _issue(db,email,True)
            review = evaluate_trial_activation(db,email=email,activation_id=other)
            require(review.applied=="review","second review")
            _review(db,actor,review.check_id,"allow")
            require(evaluate_trial_activation(db,email=email,activation_id=other).applied=="allow",
                    "competing grant")
            db.commit()
        _attempt(db,email,token,403)
        if case=="prior_wins":
            _decision(db,key,"deny")
        else:
            sticky = evaluate_trial_activation(db,email=email,activation_id=aid)
            require(sticky.check_id==check and sticky.applied==(
                "deny" if case=="confirmed" else "review"), "review outcome")


def run_cases(engine, runtime):
    target = _guard(engine,runtime,campaign="B3")
    provider = turnstile.requests
    classifier = domains._load_lists
    tag = secrets.token_hex(16)
    secret = os.environ["LGD_TRIAL_SHIELD_HMAC_SECRET"].encode()
    emails = {c:f"b3-{tag}-{c}@"+("review.invalid" if c in REVIEW else "example.invalid")
              for c in CASES}
    actor_email = f"b3-{tag}-reviewer@example.invalid"
    addresses = list(emails.values())+[actor_email]
    keys = [pseudonym(secret,"mailbox",e) for e in emails.values()]
    phase = "schema"
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                raw = conn.connection.driver_connection
                require(not raw.autocommit and (runtime is None or raw.info.ssl_in_use), "transaction")
                for statement in ("SET LOCAL TIME ZONE 'UTC'", "SET LOCAL search_path TO public, pg_catalog",
                                  "SET LOCAL lock_timeout='2s'", "SET LOCAL statement_timeout='10s'"):
                    conn.exec_driver_sql(statement)
                preprod_schema.verify_schema(raw,target)
                require(conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(81095,45202)").scalar_one(),"busy")
                with Session(bind=conn,join_transaction_mode="create_savepoint",
                             autoflush=False,expire_on_commit=False) as db, _isolated() as receipts:
                    actor = db.execute(text("""
                        INSERT INTO public.users(email,is_admin,is_active)
                        VALUES (:email,TRUE,FALSE) RETURNING id
                    """),dict(email=actor_email)).scalar_one()
                    db.commit()
                    for phase,email in emails.items():
                        _case(db,phase,email,actor,secret)
                        require(outer.is_active,"outer transaction")
                    phase = "inventory"
                    ids = db.execute(text("SELECT id FROM public.users WHERE email=ANY(:emails)"),
                                     dict(emails=addresses)).scalars().all()
                    require(len(ids)==4 and actor in ids,"unexpected accounts")
                    db.commit()
                require(outer.is_active,"transaction")
            finally:
                outer.rollback()
            phase = "rollback"
            require(turnstile.requests is provider and domains._load_lists is classifier
                    and os.getenv("LGD_TRIAL_SHIELD_MODE")=="observe" and not turnstile.required_for_trial(),
                    "restoration")
            residue = conn.execute(text("""
                SELECT EXISTS(SELECT 1 FROM public.users WHERE email=ANY(:emails))
                    OR EXISTS(SELECT 1 FROM public.pending_access WHERE email=ANY(:emails))
                    OR EXISTS(SELECT 1 FROM public.activation_tokens WHERE email=ANY(:emails))
                    OR EXISTS(SELECT 1 FROM public.ia_quota WHERE user_id=ANY(:ids))
                    OR EXISTS(SELECT 1 FROM public.user_plan_state WHERE user_id=ANY(:ids))
                    OR EXISTS(SELECT 1 FROM public.trial_shield_checks WHERE mailbox_key=ANY(:keys))
                    OR EXISTS(SELECT 1 FROM public.trial_shield_review_events WHERE admin_user_id=:actor)
                    OR EXISTS(SELECT 1 FROM public.trial_shield_turnstile_receipts WHERE token_key=ANY(:receipts))
            """),dict(emails=addresses,ids=ids,keys=keys,actor=actor,receipts=receipts)).scalar_one()
            require(not residue,"residue")
    except Exception as exc:
        print("LGD B3 FAILED",phase,type(exc).__name__,flush=True)
        raise CaseFailure("B3 rejected") from None
    print("LGD B3 ENFORCE 10/10 | ROLLBACK VERIFIED | OBSERVE RESTORED",flush=True)
