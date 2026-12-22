"""Durable SIO native lifecycle. Every change belongs to caller's transaction.
No commits, provider calls, email delivery or raw payload storage here.
"""
from datetime import datetime, timezone
from fastapi import HTTPException
from sqlalchemy import text
from services import commercial_event_ledger as ledger
from services.commercial_event_guard import Command
from services.native_commercial_contract import Notice, parse, next_cycle, STEP


def _status(status,reason=None):
    value={"status":status}
    if reason:value["reason"]=reason
    return value,None


def _same(row, facts):
    return all(row[k]==v for k,v in facts.items())


def _conflict():
    raise HTTPException(409,detail="Identité commerciale contradictoire.")


def _lock_order(db, item_id):
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
               {"key":"lgd:native:order:"+str(item_id)})


def _order(db, item):
    return db.execute(text("SELECT * FROM public.lgd_sio_native_orders WHERE item_id=:item FOR UPDATE"),
                      {"item":item}).mappings().one_or_none()


def _remember_order(db,n):
    facts=n.order_facts
    db.execute(text("""
      INSERT INTO public.lgd_sio_native_orders(item_id,order_id,customer_id,contact_id,subject_key,processor,
             price_id,plan,amount,order_created_at,item_created_at,sale_seen,state)
      VALUES (:item_id,:order_id,:customer_id,:contact_id,:subject_key,:processor,
             :price_id,:plan,:amount,:order_created_at,:item_created_at,:sale_seen,:state)
      ON CONFLICT(item_id) DO NOTHING
    """),{**facts,"sale_seen":n.kind=="sale","state":"canceled" if n.kind=="cancel" else "waiting"})
    previous=_order(db,n.item_id)
    if not _same(previous,facts):_conflict()
    return previous


def _payment(db,n):
    facts=n.payment_facts
    db.execute(text("""
      INSERT INTO public.lgd_sio_native_payments(payment_id,item_id,order_id,customer_id,contact_id,subject_key,processor,
            price_id,plan,amount,subscription_id,tax,total,paid_at)
      VALUES (:payment_id,:item_id,:order_id,:customer_id,:contact_id,:subject_key,:processor,
             :price_id,:plan,:amount,:subscription_id,:tax,:total,:paid_at)
      ON CONFLICT(payment_id) DO NOTHING
    """),facts)
    row=db.execute(text("SELECT * FROM public.lgd_sio_native_payments WHERE payment_id=:payment FOR UPDATE"),
                   {"payment":n.payment_id}).mappings().one()
    if not _same(row,facts):_conflict()
    return row


def _set_payment(db,payment,state):
    db.execute(text("UPDATE public.lgd_sio_native_payments SET state=:state WHERE payment_id=:id"),
               {"state":state,"id":payment["payment_id"]})


def _review(db,payment,reason):
    _set_payment(db,payment,"review")
    return _status("review",reason)


def _command(kind,email,order,occurred):
    return Command(kind,email,order["plan"],"item:"+str(order["item_id"]),occurred,STEP)


def _apply_waiting(db, order, email, process, find_user, renew, full_name):
    # The current subject and item advisory locks are already held. Stored
    # evidence is minimized; email is supplied only by the authenticated notice.
    if not order:
        return _status("review","waiting_for_signed_sale")
    if order["state"]=="canceled":
        db.execute(text("UPDATE public.lgd_sio_native_payments SET state='review' WHERE item_id=:item AND state='waiting'"),{"item":order["item_id"]})
        return _status("ignored","canceled_order")
    if not order["sale_seen"]:
        return _status("review","waiting_for_signed_sale")
    waiting=db.execute(text("""
        SELECT * FROM public.lgd_sio_native_payments WHERE item_id=:item AND state='waiting'
        ORDER BY paid_at,payment_id FOR UPDATE
    """),{"item":order["item_id"]}).mappings().all()
    if not waiting:
        return _status("review","waiting_for_signed_payment")
    # Ignore mismatched evidence without giving it any authority over the order.
    valid=[]
    scope={k:order[k] for k in ("subject_key","customer_id","contact_id","processor","order_id","item_id","price_id","plan","amount")}
    for p in waiting:
        if not _same(p,scope) or p["paid_at"]<order["item_created_at"]:
            _set_payment(db,p,"review")
        else:valid.append(p)
    if not valid:
        return _status("review","payment_identity_mismatch")
    if order["state"] in ("canceled","review") or len(valid)!=1:
        for p in valid:_set_payment(db,p,"review")
        if order["state"]=="waiting":
            db.execute(text("UPDATE public.lgd_sio_native_orders SET state='review' WHERE item_id=:item AND state='waiting'"),{"item":order["item_id"]})
        return _status("review","terminal_or_ambiguous_order")
    payment=valid[0]
    # A pending pair can be delivered days apart; never authorize a stale first
    # payment when an operator replays a sale well after the retry window.
    from datetime import timedelta
    now=datetime.now(timezone.utc)
    if not now-timedelta(days=7)<=payment["paid_at"]<=now+timedelta(minutes=5):
        return _review(db,payment,"stale_pending_payment")
    cmd=_command("sale",email,order,payment["paid_at"])
    if cmd.subject_key!=order["subject_key"]:_conflict()
    if order["state"]=="waiting":
        # SID unique on order table prevents one subscription authorizing two
        # orders, including races on distinct subjects. No fallback on conflict.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
                   {"key":"lgd:native:subscription:"+str(payment["subscription_id"])})
        other=db.execute(text("SELECT item_id FROM public.lgd_sio_native_orders WHERE subscription_id=:sid"),
                         {"sid":payment["subscription_id"]}).scalar_one_or_none()
        if other is not None and other!=order["item_id"]:
            return _review(db,payment,"subscription_already_bound")
        if not ledger.claim(db,cmd):
            return _review(db,payment,"existing_commercial_receipt")
        result,package=process(db=db,command=cmd,full_name=full_name)
        ledger.finish(db,cmd,result["status"])
        if result["status"] not in ("paid_pending","success_existing_user"):
            db.execute(text("UPDATE public.lgd_sio_native_orders SET state='review' WHERE item_id=:item AND state='waiting'"),{"item":order["item_id"]})
            return _review(db,payment,"commercial_binding_review")
        db.execute(text("""
            UPDATE public.lgd_sio_native_orders SET state='active',subscription_id=:sid,
              first_payment_id=:pid,first_paid_at=:paid,last_paid_at=:paid WHERE item_id=:item
        """),{"sid":payment["subscription_id"],"pid":payment["payment_id"],"paid":payment["paid_at"],"item":order["item_id"]})
        _set_payment(db,payment,"initial_applied")
        return result,package
    if order["state"]!="active" or order["subscription_id"]!=payment["subscription_id"]:
        return _review(db,payment,"subscription_mismatch")
    binding=ledger.binding(db,cmd)
    if not binding or binding["state"]!="active" or binding["business_key"]!=cmd.business_key or binding["plan"]!=cmd.plan:
        return _review(db,payment,"inactive_or_replaced_binding")
    cycle=next_cycle(order["first_paid_at"],order["last_paid_at"],payment["paid_at"],order["cycle_index"])
    if cycle is None:
        return _review(db,payment,"noncontiguous_or_early_cycle")
    user=find_user(db,email)
    if user is None:
        return _review(db,payment,"activation_not_completed")
    # Callback locks the canonical quota row and refuses any inconsistent
    # entitlement. No catch-up credit, no daily reset and no side effects on
    # other accounts, even for a payment failure after the transaction starts.
    usage=renew(db,int(user),cmd.plan)
    db.execute(text("UPDATE public.lgd_sio_native_payments SET prior_global_used=:global_used,prior_coach_used=:coach_used WHERE payment_id=:pid"),
               {**usage,"pid":payment["payment_id"]})
    db.execute(text("""
        UPDATE public.lgd_sio_native_orders SET last_paid_at=:paid,cycle_index=:cycle WHERE item_id=:item
    """),{"paid":payment["paid_at"],"cycle":cycle,"item":order["item_id"]})
    _set_payment(db,payment,"renewal_applied")
    return {"status":"renewal_applied","plan":cmd.plan},None


def handle(db, verified, *, env, process, find_user, renew, full_name=None):
    n=parse(verified,env)
    if not isinstance(n,Notice):return n,None
    ledger.lock_subject(db,n.email)
    _lock_order(db,n.item_id)
    if n.kind=="payment":
        p=_payment(db,n)
        if p["state"]!="waiting":return _status("ignored","duplicate_payment")
        order=_order(db,n.item_id)
        if order is not None and not _same(order,n.scope_facts):
            return _review(db,p,"payment_identity_mismatch")
        return _apply_waiting(db,order,n.email,process,find_user,renew,full_name)
    order=_remember_order(db,n)
    if n.kind=="sale":
        if order["state"]=="canceled":return _status("ignored","canceled_order")
        if not order["sale_seen"]:
            db.execute(text("UPDATE public.lgd_sio_native_orders SET sale_seen=TRUE WHERE item_id=:item"),{"item":n.item_id})
            order=_order(db,n.item_id)
        return _apply_waiting(db,order,n.email,process,find_user,renew,full_name)
    # Authenticated SALE_CANCELED (not request/tag) has no signed effective
    # timestamp in v1. The terminal order is recorded at reception; we never
    # use the unsigned event timestamp or a user-supplied time to cancel.
    db.execute(text("UPDATE public.lgd_sio_native_orders SET state='canceled' WHERE item_id=:item"),{"item":n.item_id})
    db.execute(text("UPDATE public.lgd_sio_native_payments SET state='review' WHERE item_id=:item AND state='waiting'"),{"item":n.item_id})
    if order["state"]!="active":return _status("ignored","cancellation_recorded_no_active_order")
    command=_command("cancel",n.email,order,datetime.now(timezone.utc))
    binding=ledger.binding(db,command)
    if not binding or binding["state"]!="active" or binding["business_key"]!=command.business_key or binding["plan"]!=command.plan:
        return _status("review","inactive_or_replaced_binding")
    if not ledger.claim(db,command):return _status("ignored","duplicate_cancel")
    result,package=process(db=db,command=command,full_name=full_name)
    ledger.finish(db,command,result["status"])
    if result["status"]!="canceled":
        # Roll back both the tombstone and receipt, rather than silently
        # recording cancellation while an authoritative binding is still active.
        _conflict()
    return result,package
