"""Explicitly opt-in, single-attempt email dispatch. No automatic retry on uncertainty."""
from datetime import datetime, timezone, timedelta
import hashlib
import os
from urllib.parse import urlsplit, urlencode
from sqlalchemy import text
from services.email_activation_service import send_activation_email_safely
from services import systemeio_access_service as access


def dispatch_one(session_factory):
    if not access.enabled() or os.getenv("LGD_SIO_ACTIVATION_MAIL_MODE","off")!="send":
        return "off"
    # Dedicated explicit staging origin; do not infer from untrusted request.
    origin=os.getenv("LGD_SIO_ACTIVATION_FRONTEND_ORIGIN","").rstrip("/")
    parsed=urlsplit(origin)
    if parsed.scheme!="https" or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("Invalid activation origin")
    if not os.getenv("RESEND_API_KEY","").strip():
        raise ValueError("Missing mail configuration")
    with session_factory() as db:
        with db.begin():
            job=db.execute(text("""
                SELECT id,token_id,token_digest FROM public.lgd_activation_outbox
                WHERE status='queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
            """)).mappings().one_or_none()
            if not job:
                return "empty"
            jid=job["id"]
            token=db.execute(text("""
                SELECT token,email,access_type,plan,used,expires_at FROM activation_tokens WHERE id=:id
            """),{"id":job["token_id"]}).mappings().one_or_none()
            valid=bool(token and not token["used"] and access._utc(token["expires_at"])>access._now(db)
                and hashlib.sha256(token["token"].encode()).hexdigest()==job["token_digest"])
            if not valid:
                db.execute(text("UPDATE public.lgd_activation_outbox SET status='obsolete',finished_at=clock_timestamp() WHERE id=:id"),{"id":jid})
                return "obsolete"
            db.execute(text("UPDATE public.lgd_activation_outbox SET status='sending',claimed_at=clock_timestamp() WHERE id=:id"),{"id":jid})
            payload=dict(token)
    # Check current commercial eligibility in a separate transaction. No locks
    # held across the network. A subsequent cancellation still blocks activation.
    try:
        with session_factory() as db:
            # Follow the same subject-lock order as recovery and provisioning.
            access.lock_activation(db,payload["email"])
            current=db.execute(text("""
                SELECT token,used,expires_at FROM activation_tokens WHERE id=:id
            """),{"id":job["token_id"]}).mappings().one_or_none()
            if (not current or current["used"] or current["token"]!=payload["token"]
                    or access._utc(current["expires_at"])<=access._now(db)):
                raise ValueError("Invitation superseded")
            if access._existing(db,payload["email"]):
                raise ValueError("Account already exists")
            pending=access._pending(db,payload["email"])
            if (not pending or pending["status"]!=payload["access_type"]+"_pending"
                    or pending["access_type"]!=payload["access_type"] or pending["plan"]!=payload["plan"]):
                raise ValueError("Invitation no longer eligible")
            if payload["access_type"]=="paid":
                access.check_managed_pending(db,payload["email"],"paid")
            elif not access._utc(pending["starts_at"])<=access._now(db)<access._utc(pending["ends_at"]):
                raise ValueError("Trial expired")
        remaining=access._utc(payload["expires_at"])-datetime.now(timezone.utc)
        # Existing email template communicates whole hours; do not overstate
        # validity for a link that expires within the next hour.
        if remaining<timedelta(hours=1):
            raise ValueError("Invitation expires too soon")
        hours=int(remaining.total_seconds()//3600)
        result=send_activation_email_safely(to_email=payload["email"],
            activation_url=origin+"/auth/activate?"+urlencode({"token":payload["token"]}),
            access_type=payload["access_type"],plan=payload["plan"],expires_in_hours=hours,
            idempotency_key="lgd-activation-"+str(jid)+"-"+job["token_digest"])
        status="sent" if result.get("sent") is True else "failed"
    except Exception:
        status="failed"
    with session_factory() as db:
        with db.begin():
            db.execute(text("""
                UPDATE public.lgd_activation_outbox SET status=:status,finished_at=clock_timestamp()
                WHERE id=:id AND status='sending'
            """),{"id":jid,"status":status})
    return status
