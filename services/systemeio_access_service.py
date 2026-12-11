"""Internal verified-access provisioning and recovery; no public issuance endpoint."""
from datetime import datetime, timedelta, timezone
import hashlib
import os
import secrets

from fastapi import HTTPException
from sqlalchemy import text

from services import systemeio_billing_service as billing
from services.systemeio_signed_event_service import _identity, _email, _plan_map, PRICES, lock_order_item


def enabled():
    return os.getenv("LGD_SIO_V2_APPLY_MODE","off") == "internal"


def _require():
    if not enabled():
        raise HTTPException(503,detail="Attribution commerciale désactivée.")


def lock_activation(db,email):
    db.execute(text("SELECT pg_advisory_xact_lock(81095, hashtext(:key))"),{"key":_identity(email)})


def _now(db):
    return db.execute(text("SELECT clock_timestamp()")).scalar_one()


def _pending(db,email):
    return db.execute(text("SELECT * FROM pending_access WHERE email=:email FOR UPDATE"),{"email":email}).mappings().one_or_none()


def _existing(db,email):
    return db.execute(text("SELECT id FROM users WHERE lower(email)=:email LIMIT 2"),{"email":email}).scalars().all()


def _utc(value):
    if isinstance(value,datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return billing._utc(value)


def _cancel_exists(db,item):
    return db.execute(text("""
        SELECT EXISTS(SELECT 1 FROM public.lgd_sio_signed_events
            WHERE kind='cancel' AND order_item_id=:item)
    """),{"item":item}).scalar_one()


def _reservation(db,email):
    return db.execute(text("""
        SELECT * FROM public.lgd_sio_pending_grants WHERE email_key=:key
    """),{"key":_identity(email)}).mappings().one_or_none()


def check_managed_pending(db,email,access_type):
    if not enabled() or access_type!="paid":
        return None
    row=_reservation(db,email)
    if not row or row["activated_user_id"] is not None:
        billing._review()
    lock_order_item(db,row["order_item_id"])
    if _cancel_exists(db,row["order_item_id"]) or not row["period_start"] <= _now(db) < row["period_end"]:
        billing._review()
    return row


def finalize_paid_activation(db,reservation,user_id):
    # The account and initial quota were created in this same transaction.
    result=billing.apply_payment(db,event_id=reservation["event_id"],user_id=user_id,
        period_start=reservation["period_start"],period_end=reservation["period_end"],
        reconciliation_ref=reservation["reconciliation_ref"])
    if result!="baseline":
        billing._review()
    changed=db.execute(text("""
        UPDATE public.lgd_sio_pending_grants SET activated_user_id=:uid
        WHERE email_key=:key AND activated_user_id IS NULL
    """),{"uid":user_id,"key":reservation["email_key"]})
    if changed.rowcount!=1:
        billing._review()


def _queue_token(db,email,kind,plan,end,*,recover=False,convert_trial=False):
    now=_now(db)
    expiry=min(now+timedelta(hours=48),end)
    if expiry<=now+timedelta(minutes=5):
        billing._review()
    token=secrets.token_urlsafe(32)
    digest=hashlib.sha256(token.encode()).hexdigest()
    rows=db.execute(text("""
        SELECT id,used,access_type,plan FROM activation_tokens
        WHERE email=:email ORDER BY id DESC FOR UPDATE
    """),{"email":email}).mappings().all()
    if recover or convert_trial:
        # Keep the SAME activation id: sticky Trial Shield review is preserved
        # on trial recovery. Paid conversion requires a verified payment.
        candidates=[r for r in rows if r["used"] is False and
                    ((r["access_type"]=="trial" and r["plan"] in {"trial","azur"}) if convert_trial
                     else (r["access_type"]==kind and r["plan"]==plan))]
        if len(candidates)!=1:
            billing._review()
        tid=candidates[0]["id"]
        recent=db.execute(text("""
            SELECT EXISTS(SELECT 1 FROM public.lgd_activation_outbox
             WHERE token_id=:id AND created_at>clock_timestamp()-INTERVAL '1 hour')
        """),{"id":tid}).scalar_one()
        if recent and not convert_trial:
            raise HTTPException(429,detail="Un lien a déjà été préparé récemment.")
        db.execute(text("""
            UPDATE activation_tokens SET token=:token,expires_at=:expiry,access_type=:kind,plan=:plan
            WHERE id=:id AND used=FALSE
        """),{"token":token,"expiry":expiry,"id":tid,"kind":kind,"plan":plan})
        db.execute(text("""
            UPDATE public.lgd_activation_outbox SET status='obsolete',finished_at=clock_timestamp()
            WHERE token_id=:id AND status='queued'
        """),{"id":tid})
    else:
        if rows:
            billing._review()
        tid=db.execute(text("""
            INSERT INTO activation_tokens(email,token,access_type,plan,expires_at,used)
            VALUES (:email,:token,:kind,:plan,:expiry,FALSE) RETURNING id
        """),{"email":email,"token":token,"kind":kind,"plan":plan,"expiry":expiry}).scalar_one()
    db.execute(text("""
        INSERT INTO public.lgd_activation_outbox(token_id,token_digest) VALUES (:id,:digest)
    """),{"id":tid,"digest":digest})
    return "queued"


def provision_trial(db,*,event_id,email,verified_optin_at,reconciliation_ref):
    """Only a signed scoped trial receipt plus independently verified opt-in date."""
    _require()
    billing._ref(reconciliation_ref)
    email=_email(email)
    lock_activation(db,email)
    receipt=billing._receipt(db,event_id,"trial")
    if receipt["subject_key"]!=_identity(email):
        billing._review()
    start=billing._utc(verified_optin_at)
    end=start+timedelta(days=7)
    if not start<=_now(db)<end or start>receipt["captured_at"]:
        billing._review()
    if _existing(db,email) or _pending(db,email):
        return "already_requested"
    db.execute(text("""
        INSERT INTO pending_access(email,status,access_type,plan,starts_at,ends_at,updated_at)
        VALUES (:email,'trial_pending','trial','trial',:start,:end,NOW())
    """),{"email":email,"start":start.replace(tzinfo=None),"end":end.replace(tzinfo=None)})
    return _queue_token(db,email,"trial","trial",end)


def provision_paid(db,*,event_id,email,period_start,period_end,reconciliation_ref):
    """Reconcile verified payment; existing account -> billing, new -> pending."""
    _require()
    ref=billing._ref(reconciliation_ref)
    email=_email(email)
    lock_activation(db,email)
    payment=billing._receipt(db,event_id,"payment")
    lock_order_item(db,payment["order_item_id"])
    if payment["subject_key"]!=_identity(email):
        billing._review()
    users=_existing(db,email)
    if len(users)>1:
        billing._review()
    if users:
        return billing.apply_payment(db,event_id=event_id,user_id=users[0],
                   period_start=period_start,period_end=period_end,reconciliation_ref=ref)
    sale=db.execute(text("""
        SELECT * FROM public.lgd_sio_signed_events WHERE kind='sale' AND order_item_id=:item
    """),{"item":payment["order_item_id"]}).mappings().one_or_none()
    if (not sale or not billing._same(payment,sale,billing._FACTS)
            or _plan_map().get(payment["price_plan_id"])!=payment["plan"]
            or payment["amount_total"]!=PRICES.get(payment["plan"])
            or _cancel_exists(db,payment["order_item_id"])):
        billing._review()
    start,end=billing.validate_window(period_start,period_end,payment["paid_at"],_now(db))
    prior=_reservation(db,email)
    if prior:
        if (prior["event_id"],prior["period_start"],prior["period_end"])==(event_id,start,end):
            return "duplicate"
        billing._review()
    pending=_pending(db,email)
    convert_trial=bool(pending and pending["access_type"]=="trial"
                       and pending["status"] in {"trial_pending","trial_expired"})
    if pending and not convert_trial:
        # Legacy paid or otherwise inconsistent invitations require review.
        billing._review()
    if db.execute(text("""
        SELECT EXISTS(SELECT 1 FROM public.lgd_sio_subscription_bindings
          WHERE subscription_id=:sub OR order_item_id=:item)
    """),{"sub":payment["subscription_id"],"item":payment["order_item_id"]}).scalar_one():
        billing._review()
    db.execute(text("""
        INSERT INTO public.lgd_sio_pending_grants(email_key,event_id,subscription_id,order_item_id,
            period_start,period_end,reconciliation_ref)
        VALUES (:key,:eid,:sub,:item,:start,:end,:ref)
    """),{"key":_identity(email),"eid":event_id,"sub":payment["subscription_id"],
          "item":payment["order_item_id"],"start":start,"end":end,"ref":ref})
    params={"email":email,"plan":payment["plan"],"start":start.replace(tzinfo=None),"end":end.replace(tzinfo=None)}
    if convert_trial:
        changed=db.execute(text("""
            UPDATE pending_access SET status='paid_pending',access_type='paid',plan=:plan,
                starts_at=:start,ends_at=:end,updated_at=NOW()
            WHERE email=:email AND access_type='trial' AND status IN ('trial_pending','trial_expired')
        """),params)
        if changed.rowcount!=1:
            billing._review()
    else:
        db.execute(text("""
            INSERT INTO pending_access(email,status,access_type,plan,starts_at,ends_at,updated_at)
            VALUES (:email,'paid_pending','paid',:plan,:start,:end,NOW())
        """),params)
    return _queue_token(db,email,"paid",payment["plan"],end,convert_trial=convert_trial)


def recover_link(db,*,email):
    """Internal support action; no new account/period or returned bearer token."""
    _require()
    email=_email(email)
    lock_activation(db,email)
    if _existing(db,email):
        return "existing_account"
    pending=_pending(db,email)
    if not pending or pending["status"] not in {"trial_pending","paid_pending"}:
        billing._review()
    kind=pending["access_type"]
    if kind not in {"trial","paid"} or pending["status"]!=kind+"_pending":
        billing._review()
    if kind=="paid":
        reservation=check_managed_pending(db,email,kind)
        end=reservation["period_end"]
    else:
        start,end=_utc(pending["starts_at"]),_utc(pending["ends_at"])
        if not start<=_now(db)<end or end-start>timedelta(days=7):
            billing._review()
    return _queue_token(db,email,kind,pending["plan"],end,recover=True)
