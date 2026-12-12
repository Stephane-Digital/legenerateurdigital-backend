"""B.2: disposable cases, no public API, no durable accounts or exported secrets."""
from datetime import datetime, timezone, timedelta
import os
import secrets

import preprod_schema as schema


class CaseFailure(RuntimeError):
    pass


def require(ok, label):
    if not ok:
        raise CaseFailure(label)


CASES = {
    # plan, stored total, daily cap, global used, daily used, access reason
    "A": ("azur", 150000, 20000, 0, 0, "active"),
    "B": ("azur", 150000, 20000, 40000, 0, "trial_expired"),
    "C": ("azur", 150000, 20000, 0, 0, "active"),
    "D": ("essentiel", 2000000, 80000, 0, 0, "active"),
    "E": ("pro", 6000000, 250000, 0, 0, "active"),
    "F": ("ultime", 15000000, 500000, 0, 0, "active"),
    "G": ("canceled", 0, 0, 1500, 0, "subscription_inactive"),
    "H": ("essentiel", 2000000, 80000, 80000, 80000, "active"),
    "I": ("pro", 6000000, 250000, 6000000, 0, "active"),
}


def check_result(case, result):
    plan, total, cap, used, today, reason = CASES[case]
    if reason != "active":
        total = cap = 0
    left, daily = max(total-used, 0), max(cap-today, 0)
    expected = dict(effective_plan=plan, monthly_limit=total, daily_limit=cap,
                    monthly_used=used, daily_used=today, monthly_remaining=left,
                    daily_remaining=daily, available=min(left, daily),
                    access_reason=reason, generation_available=min(left, daily)>0,
                    subscription_inactive=reason!="active")
    require(all(result.get(k) == v for k,v in expected.items()), "balance")
    if case in ("H", "I"):
        require(result["limiting_scope"] == ("daily" if case == "H" else "monthly"), "scope")


def _trial(db, case, email, password, now, turnstile_token=None):
    from fastapi import HTTPException, Response
    from routes import auth_activation as activation
    from services.trial_decision_service import evaluate_trial_activation
    from services.trial_shield_service import pseudonym
    from sqlalchemy import text

    db.execute(text("""
        INSERT INTO public.pending_access
        (email,full_name,status,access_type,plan,starts_at,ends_at,source_event)
        VALUES (:email,'LGD B2','trial_pending','trial','azur',:start,:end,'lgd_b2')
    """), dict(email=email, start=now, end=now+timedelta(days=7)))

    def issue(token, used):
        return db.execute(text("""
            INSERT INTO public.activation_tokens(email,token,access_type,plan,expires_at,used)
            VALUES (:email,:token,'trial','azur',:expires,:used) RETURNING id
        """), dict(email=email,token=token,expires=now+timedelta(hours=1),used=used)).scalar_one()

    if case == "C":
        # Separate activation, same synthetic mailbox. No historic user is impersonated.
        prior = issue(secrets.token_hex(32), True)
        verdict = evaluate_trial_activation(db,email=email,activation_id=prior)
        require(verdict.check_id is not None and verdict.applied=="allow", "prior")
    token = secrets.token_hex(32)
    token_id = issue(token, False)
    proof = activation.ActivationTokenPayload(token=token)
    metadata = activation.activate_token(proof, Response(), db)
    require(metadata["valid"], "token")
    if turnstile_token:
        require(metadata["turnstile"]["required"] and metadata["turnstile"]["action"]=="lgd_trial_activation", "widget")
    payload = activation.ConsumeTokenPayload(token=token,email=email,password=password,turnstile_token=turnstile_token)
    require(activation.consume_token(payload, db=db).status_code == 200, "activation")
    try:
        activation.activate_token(proof, Response(), db)
    except HTTPException as exc:
        require(exc.status_code == 400, "replay")
    else:
        raise CaseFailure("replay")
    key = pseudonym(os.environ["LGD_TRIAL_SHIELD_HMAC_SECRET"].encode(),
                    "activation", str(token_id))
    row = db.execute(text("""
        SELECT mode,recommended_decision,applied_decision,prior_mailbox_grants
        FROM public.trial_shield_checks WHERE activation_key=:key
    """), {"key":key}).one()
    require(tuple(row)==("observe","deny" if case=="C" else "allow","allow",int(case=="C")), "ledger")


def _existing(db, case, email, password, now):
    from services.auth_service import hash_password
    from services.ai_quota_service import _today_key
    from sqlalchemy import text
    plan,total,cap,used,today,_ = CASES[case]
    uid = db.execute(text("""
        INSERT INTO public.users(email,full_name,hashed_password,is_admin,is_active)
        VALUES (:email,'LGD B2',:digest,FALSE,TRUE) RETURNING id
    """), dict(email=email,digest=hash_password(password))).scalar_one()
    db.execute(text("""
        INSERT INTO public.user_plan_state(user_id,base_plan,source)
        VALUES (:uid,:plan,'lgd_b2')
    """),dict(uid=uid,plan=plan))
    if case=="B":
        # Leave the old active label intact: the date must still block generation.
        db.execute(text("""
            INSERT INTO public.pending_access
            (email,status,access_type,plan,starts_at,ends_at,source_event)
            VALUES (:email,'trial_active','trial','azur',:start,:end,'lgd_b2')
        """),dict(email=email,start=now-timedelta(days=8),end=now-timedelta(days=1)))
    db.execute(text("""
        INSERT INTO public.ia_quota(user_id,feature,plan,tokens_used,credits)
        VALUES (:uid,'global',:plan,:used,:total),(:uid,:day,:plan,:today,:cap)
    """),dict(uid=uid,plan=plan,used=used,total=total,day="global_daily:"+_today_key(),
              today=today,cap=cap))


def _exercise(db, case, email, *, turnstile_token=None):
    from fastapi import Response
    from fastapi.security import HTTPAuthorizationCredentials
    from routes import ai_quota
    from services.auth_service import login_user, get_current_user

    password = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).replace(tzinfo=None)-timedelta(seconds=2)
    if case in ("A","C"):
        _trial(db,case,email,password,now,turnstile_token)
    else:
        _existing(db,case,email,password,now)
    jwt = login_user(db,email,password)["access_token"]
    user = get_current_user(HTTPAuthorizationCredentials(scheme="Bearer",credentials=jwt), db)
    require(user["email"]==email and not user.get("is_admin"), "identity")
    status = ai_quota.get_quota_status(Response(),db,user)
    check_result(case,status)
    for endpoint in (ai_quota.get_quota, ai_quota.get_quota_global):
        data = endpoint(db,user)
        check_result(case,data)
        require(data["remaining"]==status["monthly_remaining"] and
                data["tokens_limit"]==status["monthly_limit"], "display")
    return user["id"]


def _guard(engine, runtime, *, campaign="B2"):
    import preprod_bootstrap as boot
    env = os.environ
    require(env.get("LGD_PREPROD_RUNTIME")=="business-v1"
            and env.get("LGD_TRIAL_SHIELD_MODE")=="observe"
            and len(env.get("LGD_TRIAL_SHIELD_HMAC_SECRET",""))>=32
            and all(env.get(k,"off")=="off" for k in (
                "LGD_TRIAL_TURNSTILE_MODE","LGD_TRIAL_IP_MODE","LGD_TRIAL_SMS_MODE",
                "LGD_SIO_V2_MODE","LGD_SIO_ACTIVATION_MAIL_MODE")), "isolation")
    require(campaign in ("B2","B3","B4","B5","B6") and env.get("LGD_TRIAL_SHIELD_IP_MODE","off")=="off",
            "campaign")
    require(all(env.get("LGD_PREPROD_"+other,"off")=="off"
                for other in ("B2","B3","B4","B5","B6") if other != campaign),"campaign conflict")
    url = engine.url
    if runtime is None:
        require(env.get("APP_ENV")=="test" and env.get("LGD_PREPROD_ISOLATED")=="1"
                and url.host=="127.0.0.1" and url.port==5432, "ci")
        target = ("lgd_trial_shield_ci","lgd_test")
    else:
        require(env.get("APP_ENV")=="preproduction" and env.get("RENDER_SERVICE_NAME")==boot.SERVICE
                and env.get("RENDER_GIT_BRANCH")==boot.BRANCH
                and env.get("RENDER_GIT_REPO_SLUG","").lower()==boot.REPO
                and env.get("LGD_PREPROD_SCHEMA_INIT")=="off"
                and env.get("LGD_PREPROD_"+campaign)==("vercel-rollback-v1" if campaign=="B6" else "live-rollback-v1" if campaign=="B5" else "rollback-v1")
                and url.host==runtime.db.host==env.get("LGD_PREPROD_DB_HOST")
                and boot.HOST_PATTERN.fullmatch(url.host) and url.port==5432
                and url.query.get("sslmode")=="require", "render")
        target = (boot.DB,boot.ROLE)
    require((url.database,url.username)==target, "target")
    return target


def run_cases(engine, runtime):
    """Caller supplies an already validated Render runtime or disposable local CI."""
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from services.trial_shield_service import pseudonym
    target = _guard(engine,runtime)
    tag = secrets.token_hex(16)
    emails = {c:f"lgdb2-{tag}-{c.lower()}@example.invalid" for c in CASES}
    secret = os.environ["LGD_TRIAL_SHIELD_HMAC_SECRET"].encode()
    mailboxes = [pseudonym(secret,"mailbox",emails[c]) for c in ("A","C")]
    ids = []
    phase = "schema"
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            try:
                raw = conn.connection.driver_connection
                require(not raw.autocommit and (runtime is None or raw.info.ssl_in_use), "transaction")
                conn.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
                conn.exec_driver_sql("SET LOCAL search_path TO public, pg_catalog")
                conn.exec_driver_sql("SET LOCAL lock_timeout='2s'")
                conn.exec_driver_sql("SET LOCAL statement_timeout='10s'")
                schema.verify_schema(raw,target)
                require(conn.exec_driver_sql("SELECT pg_try_advisory_xact_lock(81095, 45202)").scalar_one(), "busy")
                # Session.commit() inside activation can release only a savepoint.
                with Session(bind=conn, join_transaction_mode="create_savepoint",
                             autoflush=False, expire_on_commit=False) as db:
                    for case,email in emails.items():
                        phase = case
                        ids.append(_exercise(db,case,email))
                        require(outer.is_active, "transaction")
                    phase = "inventory"
                    require(len(set(ids))==len(CASES), "distinct")
                    count = db.execute(text("""
                        SELECT count(*) FROM public.users
                        WHERE id=ANY(:ids) AND email=ANY(:emails) AND NOT is_admin AND is_active
                    """),dict(ids=ids,emails=list(emails.values()))).scalar_one()
                    require(count == 9, "inventory")
                    # Release only the last savepoint, never commit the outer transaction.
                    db.commit()
                require(outer.is_active, "transaction")
            finally:
                outer.rollback()

            phase = "rollback"
            remaining = conn.execute(text("""
                SELECT EXISTS(SELECT 1 FROM public.users WHERE email=ANY(:emails))
                    OR EXISTS(SELECT 1 FROM public.activation_tokens WHERE email=ANY(:emails))
                    OR EXISTS(SELECT 1 FROM public.pending_access WHERE email=ANY(:emails))
                    OR EXISTS(SELECT 1 FROM public.ia_quota WHERE user_id=ANY(:ids))
                    OR EXISTS(SELECT 1 FROM public.user_plan_state WHERE user_id=ANY(:ids))
                    OR EXISTS(SELECT 1 FROM public.trial_shield_checks WHERE mailbox_key=ANY(:keys))
            """), dict(emails=list(emails.values()),ids=ids,keys=mailboxes)).scalar_one()
            require(not remaining, "residue")
    except Exception as exc:
        # Never surface SQL parameters, passwords, user identifiers or tokens.
        print("LGD B2 FAILED",phase,type(exc).__name__,flush=True)
        raise CaseFailure("B2 rejected") from None
    print("LGD B2 A-I VERIFIED 9/9 | ROLLBACK VERIFIED",flush=True)
