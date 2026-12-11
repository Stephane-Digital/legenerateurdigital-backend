"""A.9.3 BIS: internal reconciled billing processor, no public caller.

A trusted future reconciliation worker must provide authoritative billing windows
and account identity. Signed receipts alone do not prove an eligible period.
Caller owns the transaction: commit once on success, roll back on every error.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import re

from fastapi import HTTPException
from sqlalchemy import text

from services import ai_quota_service as quota
from services.systemeio_signed_event_service import PRICES, _identity, _plan_map, lock_order_item
from services.user_entitlements import get_plan_state, set_base_plan, clear_plan_override, get_effective_plan


def _review():
    raise HTTPException(409, detail="Rapprochement commercial nécessaire.")


def _require_enabled():
    if os.getenv("LGD_SIO_V2_APPLY_MODE", "off") != "internal":
        raise HTTPException(503, detail="Moteur commercial désactivé.")


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        _review()
    return value.astimezone(timezone.utc)


def validate_window(start, end, paid_at, now):
    start, end, paid_at, now = map(_utc, (start, end, paid_at, now))
    # Do not derive billing periods from paidAt; reconcile the actual monthly
    # period outside this service. Conservative bounds accommodate DST.
    if not (timedelta(days=27) <= end-start <= timedelta(days=32)
            and start <= paid_at <= now < end):
        _review()
    return start, end


def _ref(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,100}", value):
        _review()
    return value


def _receipt(db, event_id, kind):
    row = db.execute(text("""
        SELECT * FROM public.lgd_sio_signed_events WHERE id=:id AND kind=:kind
    """), {"id":event_id,"kind":kind}).mappings().one_or_none()
    if not row:
        _review()
    return row


_FACTS = ("subject_key","customer_id","order_id","order_item_id","price_plan_id","plan")
_BINDING = _FACTS + ("subscription_id",)


def _same(a,b,fields):
    return all(a[k] == b[k] for k in fields)


def _user_lock(db,user_id):
    # Same canonical quota lock order as AI consumption (global, then plan).
    db.execute(text("SELECT pg_advisory_xact_lock(81094, hashtext(:uid))"), {"uid":str(user_id)})
    row = db.execute(text("SELECT email FROM users WHERE id=:uid"), {"uid":user_id}).scalar_one_or_none()
    if not row:
        _review()
    global_row = db.query(quota.QuotaModel).filter(
        quota.QuotaModel.user_id == user_id, quota.QuotaModel.feature == "global"
    ).populate_existing().with_for_update().one_or_none()
    if global_row is None:
        _review()
    return row.strip().lower(), global_row


def _binding(db,user_id):
    return db.execute(text("""
        SELECT * FROM public.lgd_sio_subscription_bindings WHERE user_id=:uid FOR UPDATE
    """), {"uid":user_id}).mappings().one_or_none()


def _sync_quota(db,user_id,global_row,plan,*,reset_monthly,period_end):
    # No commit, preserve current-day usage and historical daily buckets.
    if plan == "canceled":
        clear_plan_override(db,user_id=user_id)
    set_base_plan(db,user_id=user_id,base_plan=plan,source="sio_verified_billing")
    effective,_ = get_effective_plan(db,user_id=user_id,base_plan=plan)
    if plan == "canceled":
        effective = "canceled"
    limit = quota._default_limit_for_plan(effective)
    for row in (global_row, quota.get_or_create_quota(db,user_id,"coach")):
        quota._set_plan(row,effective)
        quota._set_limit(row,limit)
        if reset_monthly:
            quota._set_used(row,0)
        quota._set_remaining(row,max(0,limit-quota._get_used(row)))
        quota._set_reset_at(row,period_end)
        db.add(row)
    quota._get_daily_quota(db,user_id,plan=effective,monthly_limit=limit)
    db.flush()


def apply_payment(db, *, event_id:int, user_id:int, period_start:datetime,
                  period_end:datetime, reconciliation_ref:str) -> str:
    """Apply one signed payment to one independently verified monthly window.

    Existing LGD accounts only. No account creation, email, or public endpoint.
    Explicitly reject conflicting subscriptions/plan changes pending review.
    """
    _require_enabled()
    ref = _ref(reconciliation_ref)
    payment = _receipt(db,event_id,"payment")
    lock_order_item(db,payment["order_item_id"])
    email, global_row = _user_lock(db,user_id)
    if payment["subject_key"] != _identity(email):
        _review()
    if _plan_map().get(payment["price_plan_id"]) != payment["plan"] or payment["amount_total"] != PRICES.get(payment["plan"]):
        _review()
    sale = db.execute(text("""
        SELECT * FROM public.lgd_sio_signed_events
        WHERE kind='sale' AND order_item_id=:item
    """), {"item":payment["order_item_id"]}).mappings().one_or_none()
    if not sale or not _same(payment,sale,_FACTS):
        _review()
    start,end = _utc(period_start),_utc(period_end)
    prior = db.execute(text("""
        SELECT * FROM public.lgd_sio_applied_payments WHERE payment_id=:pid
    """), {"pid":payment["payment_id"]}).mappings().one_or_none()
    if prior:
        if (prior["event_id"],prior["user_id"],prior["period_start"],prior["period_end"]) != (event_id,user_id,start,end):
            _review()
        return "duplicate"
    # Tombstone is signed capture, not arrival-order inference. A cancellation
    # arriving before a payment/sale prevents a new grant for that order item.
    canceled = db.execute(text("""
        SELECT EXISTS(SELECT 1 FROM public.lgd_sio_signed_events WHERE kind='cancel' AND order_item_id=:item)
    """), {"item":payment["order_item_id"]}).scalar_one()
    if canceled:
        _review()
    now = db.execute(text("SELECT clock_timestamp()")).scalar_one()
    start,end = validate_window(start,end,payment["paid_at"],now)
    binding = _binding(db,user_id)
    state = get_plan_state(db,user_id=user_id,base_plan=quota._get_plan(global_row))
    plan = payment["plan"]
    if binding:
        if (binding["status"] != "active" or not _same(binding,payment,_BINDING)
                or start != binding["period_end"] or payment["paid_at"] <= binding["last_paid_at"]
                or state["base_plan"] != plan):
            _review()
        outcome = "renewal"
    else:
        if state["base_plan"] == "azur":
            outcome = "initial"
        elif state["base_plan"] == plan:
            # First imported paid period cannot mint a fresh quota.
            outcome = "baseline"
        else:
            _review()
        # Prevent reassignment of an already bound remote subscription/item.
        if db.execute(text("""
            SELECT EXISTS(SELECT 1 FROM public.lgd_sio_subscription_bindings
              WHERE subscription_id=:sub OR order_item_id=:item)
        """), {"sub":payment["subscription_id"],"item":payment["order_item_id"]}).scalar_one():
            _review()
    params = {k:payment[k] for k in _BINDING}
    params.update(uid=user_id,start=start,end=end,paid_at=payment["paid_at"])
    if binding:
        db.execute(text("""
            UPDATE public.lgd_sio_subscription_bindings
            SET period_start=:start,period_end=:end,last_paid_at=:paid_at,updated_at=clock_timestamp()
            WHERE user_id=:uid
        """), params)
    else:
        db.execute(text("""
            INSERT INTO public.lgd_sio_subscription_bindings
              (user_id,subscription_id,order_item_id,customer_id,order_id,price_plan_id,
               subject_key,plan,status,period_start,period_end,last_paid_at)
            VALUES (:uid,:subscription_id,:order_item_id,:customer_id,:order_id,:price_plan_id,
                    :subject_key,:plan,'active',:start,:end,:paid_at)
        """), params)
    db.execute(text("""
        INSERT INTO public.lgd_sio_applied_payments
          (payment_id,event_id,user_id,subscription_id,period_start,period_end,paid_at,plan,outcome,reconciliation_ref)
        VALUES (:pid,:eid,:uid,:subscription_id,:start,:end,:paid_at,:plan,:outcome,:ref)
    """),dict(params,pid=payment["payment_id"],eid=event_id,outcome=outcome,ref=ref))
    _sync_quota(db,user_id,global_row,plan,reset_monthly=outcome!="baseline",period_end=end)
    return outcome


def apply_cancellation(db, *, event_id:int, user_id:int, effective_at:datetime,
                       reconciliation_ref:str) -> str:
    """Conservative end-of-period cancellation; early cancellation needs review."""
    _require_enabled()
    ref = _ref(reconciliation_ref)
    event = _receipt(db,event_id,"cancel")
    lock_order_item(db,event["order_item_id"])
    email, global_row = _user_lock(db,user_id)
    binding = _binding(db,user_id)
    if not binding or event["subject_key"] != _identity(email) or not _same(binding,event,_FACTS):
        _review()
    effective = _utc(effective_at)
    prior = db.execute(text("""
        SELECT * FROM public.lgd_sio_applied_cancellations WHERE event_id=:eid
    """), {"eid":event_id}).mappings().one_or_none()
    if prior:
        if prior["user_id"] != user_id or prior["effective_at"] != effective:
            _review()
        return "duplicate"
    now = db.execute(text("SELECT clock_timestamp()")).scalar_one()
    if binding["status"] != "active" or not binding["period_end"] <= effective <= now:
        _review()
    db.execute(text("""
        UPDATE public.lgd_sio_subscription_bindings
        SET status='canceled',cancellation_event_id=:eid,updated_at=clock_timestamp()
        WHERE user_id=:uid
    """), {"eid":event_id,"uid":user_id})
    db.execute(text("""
        INSERT INTO public.lgd_sio_applied_cancellations(event_id,user_id,effective_at,reconciliation_ref)
        VALUES (:eid,:uid,:effective,:ref)
    """), {"eid":event_id,"uid":user_id,"effective":effective,"ref":ref})
    _sync_quota(db,user_id,global_row,"canceled",reset_monthly=False,period_end=binding["period_end"])
    return "canceled"
