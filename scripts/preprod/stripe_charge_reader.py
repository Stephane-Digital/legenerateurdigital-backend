"""B7.1 BIS.5: bounded Stripe GET sequence, diagnostic only.

No credentials, network transport, SIO authority or entitlement writes here.
The caller supplies an isolated sandbox GET transport. Results are not grants.
"""
from dataclasses import dataclass
from scripts.preprod.stripe_reconciliation_candidate import ident, integer, need, obj, one, money


@dataclass(frozen=True)
class Trace:
    account: str
    charge: str
    intent: str
    invoice_payment: str
    invoice: str
    subscription: str
    item: str
    price: str
    start: int
    end: int
    total: int
    sid_check: str


def _record(get, path, kind, expected):
    data = obj(get(path, {}))
    need(data.get("object") == kind and data.get("id") == expected
         and data.get("livemode") is False, "object_or_mode")
    return data


def trace_charge(get, *, account, charge_id, sio_subscription_id=None):
    """Use only allowlisted GET paths derived from validated response IDs.

    get(path, query) must return authenticated JSON for the same TEST account.
    Reject pagination rather than using a partial result. Caller is responsible
    for bounded timeouts, TLS, credentials and provider account provenance.
    Even a matching SID is only a comparison, not certified SIO ownership.
    """
    need(ident(account,"acct_") and ident(charge_id,"ch_"),"reference_missing")
    need(sio_subscription_id is None or integer(sio_subscription_id,1),"sio_identity")
    a=obj(get("/v1/account",{}))
    need(a.get("object")=="account" and a.get("id")==account,"account_mismatch")
    c=_record(get,"/v1/charges/"+charge_id,"charge",charge_id)
    pi=c.get("payment_intent")
    need(ident(pi,"pi_"),"payment_link")
    p=_record(get,"/v1/payment_intents/"+pi,"payment_intent",pi)
    need(p.get("latest_charge")==charge_id,"payment_link")
    total=c.get("amount")
    need(integer(total,1) and c.get("currency")=="eur" and p.get("currency")=="eur"
         and c.get("status")=="succeeded" and c.get("paid") is True
         and c.get("captured") is True and c.get("refunded") is False
         and c.get("disputed") is False and c.get("dispute") is None
         and money(c,"amount_refunded",0) and money(c,"amount_captured",total)
         and p.get("status")=="succeeded" and money(p,"amount",total)
         and money(p,"amount_received",total),"payment_state")
    # Verified via Stripe TEST in BIS.5: reverse lookup by PaymentIntent.
    reverse=one(get("/v1/invoice_payments",{"payment":{"type":"payment_intent",
                                                       "payment_intent":pi},"limit":10}))
    inv=reverse.get("invoice")
    ipid=reverse.get("id")
    need(ident(inv,"in_") and ident(ipid,"inpay_"),"invoice_link")
    # Re-read by invoice without filtering out other payments; do not hide splits.
    ip=one(get("/v1/invoice_payments",{"invoice":inv,"limit":10}))
    for payment in (reverse,ip):
        link=obj(payment.get("payment"))
        need(payment.get("object")=="invoice_payment" and payment.get("livemode") is False
             and payment.get("id")==ipid and payment.get("invoice")==inv
             and payment.get("status")=="paid" and payment.get("currency")=="eur"
             and money(payment,"amount_paid",total) and link.get("type")=="payment_intent"
             and link.get("payment_intent")==pi,"invoice_link")
    i=_record(get,"/v1/invoices/"+inv,"invoice",inv)
    need(i.get("status")=="paid" and i.get("currency")=="eur"
         and money(i,"amount_paid",total) and money(i,"amount_due",total)
         and money(i,"total",total) and money(i,"amount_remaining",0)
         and all(money(i,k,0) for k in ("starting_balance","ending_balance",
                      "pre_payment_credit_notes_amount","post_payment_credit_notes_amount"))
         and i.get("billing_reason") in ("subscription_create","subscription_cycle"),"invoice_state")
    parent=obj(i.get("parent"))
    detail=obj(parent.get("subscription_details"))
    sid=detail.get("subscription")
    need(parent.get("type")=="subscription_details" and ident(sid,"sub_"),"subscription_link")
    sub=_record(get,"/v1/subscriptions/"+sid,"subscription",sid)
    customer=sub.get("customer")
    need(ident(customer,"cus_") and all(r.get("customer")==customer for r in (c,p,i)),"customer_link")
    item=one(sub.get("items"))
    price=obj(item.get("price"))
    need(ident(item.get("id"),"si_") and ident(price.get("id"),"price_"),"item_link")
    line=one(i.get("lines"))
    lp=obj(line.get("parent"))
    ld=obj(lp.get("subscription_item_details"))
    pricing=obj(line.get("pricing"))
    need(ident(line.get("id"),"il_") and lp.get("type")=="subscription_item_details"
         and ld.get("proration") is False and ld.get("subscription")==sid
         and ld.get("subscription_item")==item["id"] and pricing.get("type")=="price_details"
         and obj(pricing.get("price_details")).get("price")==price["id"],"item_link")
    period=obj(line.get("period"))
    start,end=period.get("start"),period.get("end")
    need(integer(start,1,253402300799) and integer(end,1,253402300799)
         and 27*86400<=end-start<=32*86400,"period_invalid")
    # Diagnostic comparison only, independent SIO source still required.
    actual=obj(sub.get("metadata")).get("systemeio_sid")
    snapshot=obj(detail.get("metadata")).get("systemeio_sid")
    if sio_subscription_id is None:
        check="not_checked"
    elif actual is None or snapshot is None:
        check="missing"
    elif actual==snapshot==str(sio_subscription_id):
        check="candidate_match"
    else:
        check="conflict"
    return Trace(account,charge_id,pi,ipid,inv,sid,item["id"],price["id"],start,end,total,check)
