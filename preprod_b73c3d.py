"""B73C3D: opt-in, operator-only, bounded synthetic hosted HTTP diagnostic."""
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from uuid import UUID
from fastapi import HTTPException, Request
from sqlalchemy import text
from preprod_r2_runtime import BUCKET, HOST, ConditionalConflict

FLAG="LGD_PREPROD_B73C3D"
MODE="hosted-diagnostic-v1"
PREFIX="lgd_b73c3d:"
PATH="/_test/b73c3d/{run_id}/{action}"


def enabled(env,storage):
    import preprod_bootstrap as boot
    mode=env.get(FLAG,"off")
    if mode=="off":
        return False
    if (mode!=MODE or storage is None or env.get("APP_ENV")!="preproduction"
        or env.get("RENDER_SERVICE_NAME")!=boot.SERVICE
        or env.get("RENDER_GIT_BRANCH")!=boot.BRANCH
        or env.get("RENDER_EXTERNAL_HOSTNAME")!=HOST
        or env.get("LGD_PREPROD_BUSINESS_SCHEMA_INIT","off")!="off"
        or any(env.get("LGD_PREPROD_"+k,"off")!="off" for k in ("B2","B3","B4","B5","B6"))):
        raise boot.PreprodRejected("TEST hosted diagnostic refused")
    return True


def email_for(run,label):
    return "lgd-r2-"+hashlib.sha256((run.hex+":"+label).encode()).hexdigest()[:32]+"@example.invalid"


def marker(run):
    return PREFIX+run.hex


def payload_for(run,label):
    return ("LGD B73C3D synthetic "+label+" "+run.hex).encode()


def refuse(code=409):
    raise HTTPException(code,"TEST diagnostic refused")


def pair(c,run):
    result=[]
    for label in ("A","B"):
        row=c.execute(text("""SELECT u.id,u.email,p.base_plan FROM public.users u
          JOIN public.user_plan_state p ON p.user_id=u.id
          WHERE u.email=:email AND p.source=:source AND u.full_name=:name
            AND u.is_active AND NOT u.is_admin FOR UPDATE OF u,p"""),
          dict(email=email_for(run,label),source=marker(run),name="LGD B73C3D "+label)).mappings().one_or_none()
        if row is None:
            refuse(404)
        result.append(dict(row))
    return result


def credentials(c,rows):
    from services.auth_service import hash_password
    result=[]
    for row in rows:
        password=secrets.token_urlsafe(32)
        c.execute(text("UPDATE public.users SET hashed_password=:pw WHERE id=:uid"),
                  dict(pw=hash_password(password),uid=row["id"]))
        result.append({"email":row["email"],"password":password})
    return {"accounts":result}


def install(app,storage,engine,admin_key,*,hosted=True):
    # The caller is the validated TEST startup. CI invokes this with a disposable DB.
    import preprod_bootstrap as boot
    expected=(boot.DB,boot.ROLE) if hosted else ("lgd_trial_shield_ci","lgd_test")
    if (engine.url.database,engine.url.username)!=expected:
        raise boot.PreprodRejected("Diagnostic database refused")
    if hosted and (not boot.HOST_PATTERN.fullmatch(engine.url.host or "")
                   or engine.url.query.get("sslmode")!="require"):
        raise boot.PreprodRejected("Diagnostic database transport refused")
    if not hosted and (engine.url.host!="127.0.0.1" or engine.url.port!=5432):
        raise boot.PreprodRejected("Diagnostic CI database refused")

    @app.post(PATH)
    def control(run_id:UUID,action:str,request:Request):
        if (not hmac.compare_digest(request.headers.get("x-lgd-admin-key","").encode(),admin_key.encode())
            or request.url.query or (hosted and request.headers.get("host")!=HOST)):
            refuse(403)
        if run_id.version!=4 or action not in {"create","resume","expire","reactivate","conflict","cleanup"}:
            refuse(400)
        run=run_id
        from services.ai_quota_service import _default_limit_for_plan
        from services.business_storage import asset_key
        with engine.begin() as c:
            c.execute(text("SET LOCAL lock_timeout='3s'"))
            c.execute(text("SELECT pg_advisory_xact_lock(81096,3)"))
            if action=="create":
                if c.execute(text("SELECT EXISTS(SELECT 1 FROM public.user_plan_state WHERE source LIKE :prefix)"),
                             dict(prefix=PREFIX+"%")).scalar_one():
                    refuse()
                rows=[]
                for label,plan in (("A","azur"),("B","pro")):
                    email=email_for(run,label)
                    uid=c.execute(text("""INSERT INTO public.users(email,full_name,is_admin,is_active)
                         VALUES (:email,:name,FALSE,TRUE) RETURNING id"""),
                         dict(email=email,name="LGD B73C3D "+label)).scalar_one()
                    c.execute(text("INSERT INTO public.user_plan_state(user_id,base_plan,source) VALUES (:uid,:plan,:source)"),
                              dict(uid=uid,plan=plan,source=marker(run)))
                    c.execute(text("""INSERT INTO public.ia_quota(user_id,feature,plan,tokens_used,credits,reset_at)
                         VALUES (:uid,'global',:plan,0,:credits,now()+interval '30 days')"""),
                         dict(uid=uid,plan=plan,credits=_default_limit_for_plan(plan)))
                    scope=datetime.now(timezone.utc).isoformat()
                    c.execute(text("""INSERT INTO lgd_preprod_business.coach_profiles(user_id,profile_json,created_at,updated_at)
                         VALUES (:uid,:profile,now(),now())"""),dict(uid=uid,profile=json.dumps(
                         {"coach_v2":{"context":{"startedAtISO":scope}}})))
                    if label=="A":
                        c.execute(text("""INSERT INTO public.pending_access
                            (email,full_name,status,access_type,plan,starts_at,ends_at,source_event)
                            VALUES (:email,'LGD B73C3D A','trial_active','trial','azur',
                              timezone('UTC',now())-interval '1 minute',timezone('UTC',now())+interval '7 days',:source)"""),
                            dict(email=email,source=marker(run)))
                    rows.append({"id":uid,"email":email})
                return credentials(c,rows)
            rows=pair(c,run)
            a,b=rows
            if action=="resume":
                return credentials(c,rows)
            if action=="expire":
                if a["base_plan"]!="azur":
                    refuse()
                changed=c.execute(text("""UPDATE public.pending_access
                    SET ends_at=timezone('UTC',now())-interval '1 second'
                    WHERE email=:email AND source_event=:source AND access_type='trial'
                    AND status='trial_active' AND ends_at>timezone('UTC',now())"""),
                    dict(email=a["email"],source=marker(run))).rowcount
                if changed!=1:
                    refuse()
                return {"expired":True}
            if action=="reactivate":
                expired=c.execute(text("""SELECT EXISTS(SELECT 1 FROM public.pending_access
                    WHERE email=:email AND source_event=:source AND ends_at<=timezone('UTC',now()))"""),
                    dict(email=a["email"],source=marker(run))).scalar_one()
                if not expired or a["base_plan"]!="azur":
                    refuse()
                c.execute(text("UPDATE public.user_plan_state SET base_plan='pro',updated_at=now() WHERE user_id=:uid AND source=:source"),
                          dict(uid=a["id"],source=marker(run)))
                c.execute(text("""UPDATE public.ia_quota SET plan='pro',credits=:credits
                        WHERE user_id=:uid AND feature='global'"""),
                        dict(uid=a["id"],credits=_default_limit_for_plan("pro")))
                return {"reactivated":True}
            if action=="conflict":
                original=payload_for(run,"A")
                digest=hashlib.sha256(original).hexdigest()
                row=c.execute(text("""SELECT id FROM lgd_preprod_business.business_assets
                    WHERE user_id=:uid AND filename='b73c3d-A.txt' AND sha256=:digest
                    AND state='ready' AND size_bytes=:size FOR UPDATE"""),
                    dict(uid=a["id"],digest=digest,size=len(original))).scalar_one_or_none()
                if row is None:
                    refuse()
                key=asset_key(a["id"],row)
                def read():
                    with storage.get_object(Bucket=BUCKET,Key=key)["Body"] as body:
                        return body.read()
                if read()!=original:
                    refuse()
                try:
                    storage.put_object(Bucket=BUCKET,Key=key,Body=b"LGD synthetic overwrite attempt",
                                       ContentType="application/octet-stream")
                except ConditionalConflict:
                    if read()!=original:
                        refuse()
                    return {"provider_status":412,"original_unchanged":True}
                # Do not silently restore or remove evidence if conditional write fails.
                refuse()
            # Cleanup only after both real HTTP deletes; refuse pending/deleting assets.
            for row in rows:
                uid=row["id"]
                if c.execute(text("SELECT EXISTS(SELECT 1 FROM lgd_preprod_business.business_assets WHERE user_id=:uid)"),
                             dict(uid=uid)).scalar_one():
                    refuse()
                c.execute(text("DELETE FROM public.pending_access WHERE email=:email AND source_event=:source"),
                          dict(email=row["email"],source=marker(run)))
                c.execute(text("DELETE FROM public.ia_quota WHERE user_id=:uid"),dict(uid=uid))
                c.execute(text("DELETE FROM public.user_plan_state WHERE user_id=:uid AND source=:source"),
                          dict(uid=uid,source=marker(run)))
                c.execute(text("DELETE FROM public.users WHERE id=:uid AND email=:email AND NOT is_admin"),
                          dict(uid=uid,email=row["email"]))
            return {"cleanup":True}
