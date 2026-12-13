"""Real Business handlers + committed disposable PostgreSQL + scoped object transport."""
import io
import json
import os
from uuid import UUID, uuid4
from unittest.mock import patch
from scripts.preprod.r2_business_scope import TEST_BUCKET, ScopedStorage


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def exercise(engine, factory, report=print):
    from fastapi import HTTPException, UploadFile
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    from routes import business_assets as assets
    from models.coach_profile_model import CoachProfile
    from services.ai_generation_access import require_generation_access
    from services.user_entitlements import set_base_plan

    url = engine.url
    require(os.getenv("LGD_PREPROD_ISOLATED") == "1"
            and url.host == "127.0.0.1" and url.database == "lgd_trial_shield_ci"
            and url.username == "lgd_test" and url.port == 5432, "Disposable database only")
    schema = "lgd_b73c2_" + uuid4().hex
    emails = ["b73c2-" + uuid4().hex + "@example.invalid" for _ in range(2)]
    storage = ScopedStorage(factory)
    uids = []
    created = False

    def identity(conn):
        row = conn.execute(text("SELECT current_database(),current_user,session_user,current_setting('server_version_num')")).one()
        require(tuple(row[:3]) == ("lgd_trial_shield_ci","lgd_test","lgd_test")
                and 180000 <= int(row[3]) < 190000, "Database identity mismatch")

    def session(fn, *, scoped=True):
        with engine.begin() as conn:
            identity(conn)
            conn.execute(text("SET LOCAL search_path TO " + (schema + ", public" if scoped else "public")))
            with Session(bind=conn, join_transaction_mode="create_savepoint",
                         expire_on_commit=False) as db:
                result = fn(db)
                db.commit()
                return result

    def call(fn, uid, **kwargs):
        return session(lambda db: fn(db=db,user={"id":uid},**kwargs))

    def deny(fn, uid, code, **kwargs):
        before = storage.calls
        try:
            call(fn,uid,**kwargs)
        except HTTPException as exc:
            require(exc.status_code == code,"Unexpected denial status")
        else:
            raise AssertionError("Expected owner denial")
        require(storage.calls == before,"Denied request contacted storage")

    def snapshot():
        def read(db):
            return tuple(db.execute(text("SELECT to_jsonb(t) FROM "+table+" t ORDER BY "+order)).scalars().all()
                         for table,order in (("coach_profiles","user_id"),
                                             ("business_assets","id"),
                                             ("business_document_memory","asset_id")))
        return session(read)

    def verify_access(allowed, codes=()):
        for index,uid in enumerate(uids):
            try:
                result = session(lambda db: require_generation_access(db,uid), scoped=False)
            except HTTPException as exc:
                require(not allowed and exc.status_code == 402 and exc.detail["code"] == codes[index],
                        "Unexpected generation denial")
            else:
                require(allowed and result["allowed"],"Unexpected generation access")

    def plan(uid,value):
        session(lambda db: set_base_plan(db,user_id=uid,base_plan=value,source="ci_b73c2"), scoped=False)

    try:
        with engine.begin() as conn:
            identity(conn)
            conn.execute(text("CREATE SCHEMA "+schema))
            conn.execute(text("SET LOCAL search_path TO "+schema+", public"))
            CoachProfile.__table__.create(bind=conn)
            for email,base in zip(emails,("azur","pro")):
                uid=conn.execute(text("INSERT INTO public.users(email,full_name) VALUES (:email,'Synthetic R2 test') RETURNING id"),
                                 {"email":email}).scalar_one()
                uids.append(uid)
                conn.execute(text("INSERT INTO public.ia_quota(user_id,feature,plan,credits) VALUES (:uid,'global',:plan,1000)"),
                             {"uid":uid,"plan":base})
                conn.execute(text("INSERT INTO public.user_plan_state(user_id,base_plan,source) VALUES (:uid,:plan,'ci_b73c2')"),
                             {"uid":uid,"plan":base})
                if base=="azur":
                    conn.execute(text("INSERT INTO public.pending_access(email,status,access_type,plan,starts_at,ends_at) VALUES (:email,'trial_active','trial','trial',(now() AT TIME ZONE 'UTC')-interval '1 day',(now() AT TIME ZONE 'UTC')+interval '1 day')"),
                                 {"email":email})
                profile={"coach_v2":{"context":{"startedAtISO":"2026-12-01T12:00:00Z"}},
                         "alex_business_project":{"business_memory_v4":{"deliverables":{"fixture":"Synthetic document"}}}}
                conn.execute(text("INSERT INTO coach_profiles(user_id,profile_json,created_at,updated_at) VALUES (:uid,:profile,now(),now())"),
                             {"uid":uid,"profile":json.dumps(profile)})
        created=True
        with patch.object(assets,"_client",return_value=(storage,TEST_BUCKET)), patch.dict(os.environ,{"LGD_SIO_V2_APPLY_MODE":"off"}):
            verify_access(True)
            ids=[]
            payloads=[b"Synthetic Business document A",b"Synthetic Business document B"]
            for uid,payload in zip(uids,payloads):
                result=call(assets.upload_asset,uid,file=UploadFile(filename="diagnostic.txt",file=io.BytesIO(payload)))
                require(result["state"]=="ready","Upload not ready")
                aid=UUID(result["id"])
                ids.append(aid)
                extracted=json.loads(call(assets.extract_asset,uid,asset_id=aid).body)
                require(not extracted["memory_hit"] and extracted["text"]==payload.decode(),"Extraction failed")
            before=snapshot()
            def reads():
                for index,uid in enumerate(uids):
                    own,other=ids[index],ids[1-index]
                    require([r["id"] for r in call(assets.list_assets,uid)["items"]]==[str(own)],"List isolation")
                    resp=call(assets.download_asset,uid,asset_id=own)
                    require(resp.body==payloads[index] and resp.headers["cache-control"]=="private, no-store","Download or integrity failed")
                    cached=json.loads(call(assets.extract_asset,uid,asset_id=own).body)
                    require(cached["memory_hit"] and cached["text"]==payloads[index].decode(),"Extracted memory changed")
                    for fn in (assets.download_asset,assets.extract_asset,assets.delete_asset):
                        deny(fn,uid,404,asset_id=other)
                require(snapshot()==before,"Persisted Business records changed")
            reads()
            report("LGD_B73C2 upload=ok postgres=committed read=ok isolation=ok")
            with engine.begin() as conn:
                identity(conn)
                conn.execute(text("UPDATE public.pending_access SET ends_at=(now() AT TIME ZONE 'UTC')-interval '1 hour' WHERE email=:email"),{"email":emails[0]})
            plan(uids[1],"canceled")
            verify_access(False,("TRIAL_EXPIRED","SUBSCRIPTION_INACTIVE"))
            reads()
            report("LGD_B73C2 expiry=ok cancellation=simulated assets=unchanged")
            for uid in uids:
                plan(uid,"pro")
            verify_access(True)
            reads()
            report("LGD_B73C2 reactivation=simulated assets=unchanged")
            require(call(assets.delete_asset,uids[1],asset_id=ids[1])["ok"],"Owner deletion failed")
            require(call(assets.download_asset,uids[0],asset_id=ids[0]).body==payloads[0],"Other asset lost")
            require(call(assets.delete_asset,uids[0],asset_id=ids[0])["ok"],"Owner deletion failed")
            require(not storage.attempted,"Diagnostic objects remain")
            report("LGD_B73C2 owner_delete=ok absence=ok")
    finally:
        try:
            storage.cleanup()
        finally:
            if created:
                with engine.begin() as conn:
                    identity(conn)
                    conn.execute(text("DROP TABLE IF EXISTS "+schema+".business_document_memory"))
                    conn.execute(text("DROP TABLE IF EXISTS "+schema+".business_assets"))
                    conn.execute(text("DROP TABLE "+schema+".coach_profiles"))
                    conn.execute(text("DROP SCHEMA "+schema))
                    for uid,email in zip(uids,emails):
                        conn.execute(text("DELETE FROM public.pending_access WHERE email=:email"),{"email":email})
                        conn.execute(text("DELETE FROM public.user_plan_state WHERE user_id=:uid"),{"uid":uid})
                        conn.execute(text("DELETE FROM public.users WHERE id=:uid AND email=:email"),{"uid":uid,"email":email})
    report("LGD_B73C2 cleanup=ok")
