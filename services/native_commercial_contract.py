"""Strict native Systeme.io authority, for the current LGD catalogue only.
All inputs to parse() have already passed commercial_event_guard.authenticate.
No database, network, secret storage or quota effects in this module.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from calendar import monthrange
from hashlib import sha256
from fastapi import HTTPException
from services.commercial_event_guard import _catalog, _positive_id, _email, _time, deny

CATALOG = {3309682:("essentiel",2900),3309684:("pro",6700),3309687:("ultime",9700)}
STEP = 22927242
FUNNEL = 6294704
KINDS = {"sale", "payment", "cancel"}


def require(ok, code=400):
    if not ok:
        deny(code)


def enabled(env):
    mode = env.get("LGD_SIO_NATIVE_COMMERCIAL_ENABLED", "0")
    require(mode in ("0","1"),503)
    return mode == "1"


def config(env, now):
    require(_catalog(env) == {k:v[0] for k,v in CATALOG.items()},503)
    require(env.get("LGD_SIO_SALE_STEP_ID") == str(STEP),503)
    keys = ["LGD_SIO_NATIVE_SECRET_"+k for k in ("SALE","PAYMENT","CANCEL","TRIAL")]
    secrets = [env.get(k, "") for k in keys]
    require(all(isinstance(v,str) and len(v.encode())>=32 for v in secrets) and len(set(secrets))==4
            and env.get("SYSTEMEIO_WEBHOOK_SECRET", "") not in secrets,503)
    try:
        cutover = _time(env.get("LGD_SIO_COMMERCIAL_NOT_BEFORE", ""))
    except HTTPException:
        deny(503)
    require(cutover <= now + timedelta(minutes=5),503)
    return cutover


def obj(value):
    require(type(value) is dict)
    return value


def number(value, expected=None):
    require(type(value) is int and 0 <= value < 2**63 and (expected is None or value==expected))
    return value


def plan(value):
    value = obj(value)
    pid = _positive_id(value.get("id"))
    if pid not in CATALOG:
        return None
    plan_name,amount = CATALOG[pid]
    recur = obj(value.get("recurringOptions"))
    require(type(value.get("amount")) is int and value["amount"]==amount
            and str(value.get("currency","")).lower()=="eur" and value.get("type")=="subscription"
            and recur.get("interval")=="month" and type(recur.get("intervalCount")) is int and recur["intervalCount"]==1
            and type(recur.get("trialPeriod")) is int and recur["trialPeriod"]==0
            and "limitOfPayments" in recur and recur["limitOfPayments"] is None)
    return pid,plan_name,amount


@dataclass(frozen=True)
class Notice:
    kind: str
    email: str
    customer_id: int
    contact_id: int
    processor: str
    order_id: int
    item_id: int
    price_id: int
    plan: str
    amount: int
    occurred_at: datetime
    order_created_at: datetime | None = None
    subscription_id: int | None = None
    payment_id: int | None = None
    tax: int | None = None
    total: int | None = None

    @property
    def subject_key(self):
        return sha256(("sio:subject:"+self.email).encode()).hexdigest()

    @property
    def scope_facts(self):
        return {k:getattr(self,k) for k in ("subject_key","customer_id","contact_id","processor","order_id","item_id","price_id","plan","amount")}

    @property
    def payment_facts(self):
        return {**self.scope_facts,"subscription_id":self.subscription_id,"payment_id":self.payment_id,
                "tax":self.tax,"total":self.total,"paid_at":self.occurred_at}

    @property
    def order_facts(self):
        return {**self.scope_facts,"order_created_at":self.order_created_at,"item_created_at":self.occurred_at}


def parse(verified, env, *, now=None):
    now = datetime.now(timezone.utc) if now is None else now
    require(verified.native and verified.kind in KINDS,401)
    cutover = config(env,now)
    b = obj(verified.body)
    k = verified.kind
    # Account-wide native subscriptions also see other tunnels/products. Filter
    # their signed scope before interpreting customer fields or line structure.
    if k in ("sale","cancel"):
        f=b.get("funnelStep")
        if type(f) is not dict or f.get("id")!=STEP:
            return {"status":"ignored","reason":"foreign_sale_scope"}
        p=b.get("pricePlan")
        if type(p) is not dict or type(p.get("id")) is not int or p["id"] not in CATALOG:
            return {"status":"ignored","reason":"foreign_catalog"}
    else:
        lines=b.get("items")
        require(type(lines) is list and len(lines)>0)
        candidates=[line for line in lines if type(line) is dict and type(line.get("pricePlan")) is dict
                    and type(line["pricePlan"].get("id")) is int and line["pricePlan"]["id"] in CATALOG]
        if not candidates:return {"status":"ignored","reason":"foreign_catalog"}
        if len(lines)!=1:return {"status":"review","reason":"ambiguous_order_items"}
    c = obj(b.get("customer"))
    processor = c.get("paymentProcessor")
    if processor == "paypal-rest":
        processor = "paypal"
    if processor not in ("stripe","paypal"):
        return {"status":"ignored","reason":"foreign_processor"}
    common = dict(kind=k,email=_email(c.get("email")),customer_id=_positive_id(c.get("id")),
                  contact_id=_positive_id(c.get("contactId")),processor=processor)
    if k in ("sale","cancel"):
        step = obj(b.get("funnelStep"))
        if step.get("id")!=STEP or step.get("type")!="offer-form" or obj(step.get("funnel")).get("id")!=FUNNEL:
            return {"status":"ignored","reason":"foreign_sale_scope"}
        _positive_id(step["id"]); _positive_id(step["funnel"]["id"])
        terms = plan(b.get("pricePlan"))
        if terms is None:
            return {"status":"ignored","reason":"foreign_catalog"}
        order,item = obj(b.get("order")),obj(b.get("orderItem"))
        created, occurred = _time(order.get("createdAt")),_time(item.get("createdAt"))
        if created < cutover or occurred < cutover:
            return {"status":"review","reason":"pre_cutover_order"}
        require(created <= occurred <= now+timedelta(minutes=5))
        if k=="sale" and occurred < now-timedelta(days=7):
            return {"status":"review","reason":"stale_sale"}
        return Notice(**common,order_id=_positive_id(order.get("id")),item_id=_positive_id(item.get("id")),
               price_id=terms[0],plan=terms[1],amount=terms[2],occurred_at=occurred,order_created_at=created)
    items = b.get("items")
    require(type(items) is list and len(items)==1)
    item = obj(items[0]); terms = plan(item.get("pricePlan"))
    if terms is None:
        return {"status":"ignored","reason":"foreign_catalog"}
    p = obj(b.get("payment")); amount = obj(p.get("amount"))
    net,tax,total = number(amount.get("net")),number(amount.get("tax")),number(amount.get("total"))
    if net!=terms[2] or total!=net+tax or str(amount.get("currency","")).lower()!="eur":
        return {"status":"review","reason":"nonstandard_payment_terms"}
    occurred = _time(p.get("paidAt"))
    if occurred < cutover or occurred < now-timedelta(days=7) or occurred > now+timedelta(minutes=5):
        return {"status":"review","reason":"payment_outside_window"}
    return Notice(**common,order_id=_positive_id(item.get("orderId")),item_id=_positive_id(item.get("orderItemId")),
                  price_id=terms[0],plan=terms[1],amount=terms[2],occurred_at=occurred,
                  subscription_id=_positive_id(b.get("subscriptionId")),payment_id=_positive_id(p.get("id")),tax=tax,total=total)


def anniversary(anchor, index):
    """LGD monthly allowance anchor in UTC, not an inferred provider period."""
    day = anchor.astimezone(timezone.utc).date()
    m = day.year*12+day.month-1+index
    y,mo = divmod(m,12); mo+=1
    return day.replace(year=y,month=mo,day=min(day.day,monthrange(y,mo)[1]))


def next_cycle(anchor, last_paid, paid, current):
    """Conservative full paid month: no early, catch-up, retro or repeated reset."""
    if type(current) is not int or current<0 or current>1200 or paid <= last_paid:
        return None
    date=paid.astimezone(timezone.utc).date()
    if (date-last_paid.astimezone(timezone.utc).date()).days < 27:
        return None
    if not anniversary(anchor,current+1)<=date<anniversary(anchor,current+2):
        return None
    return current+1
