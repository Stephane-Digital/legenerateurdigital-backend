"""B7.1 BIS.4: offline evidence validator. No I/O, no entitlement authority.

Only synthetic SIO fixtures are supported. Stripe objects may be shaped like
Sandbox GET results. An authenticated SIO source, immutable link and runtime
account binding are not implemented. A candidate is never an authorization.
"""
from dataclasses import dataclass
import re

CATALOG = {3309682: 2900, 3309684: 6700, 3309687: 9700}
MAX_ID = 2**63 - 1


class Review(ValueError):
    """Fixed diagnostic codes only; never include customer data."""


def need(condition, reason):
    if not condition:
        raise Review(reason)


def integer(value, minimum=0, maximum=MAX_ID):
    return type(value) is int and minimum <= value <= maximum


def ident(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r"[A-Za-z0-9_]{1,100}", value) is not None


def obj(value):
    need(isinstance(value, dict), "invalid_shape")
    return value


def one(collection):
    c = obj(collection)
    data = c.get("data")
    need(c.get("has_more") is False and isinstance(data, list) and len(data) == 1, "ambiguous_collection")
    return obj(data[0])


def money(d, key, expected):
    return integer(d.get(key)) and d[key] == expected


def sum_tax(rows):
    need(isinstance(rows, list) and len(rows) <= 100, "tax_shape")
    total = 0
    for row in rows:
        row = obj(row)
        need(integer(row.get("amount")), "tax_shape")
        # No mixed inclusive/exclusive taxation in this first increment.
        need(row.get("tax_behavior") == "exclusive", "tax_behavior")
        total += row["amount"]
    return total


@dataclass(frozen=True)
class Candidate:
    sio_account: str
    sio_payment: int
    sio_subscription: int
    sio_item: int
    sio_plan: int
    stripe_account: str
    charge: str
    intent: str
    invoice: str
    invoice_payment: str
    subscription: str
    item: str
    price: str
    start: int
    end: int
    net: int
    tax: int
    total: int


def validate_candidate(*, sio, expected_stripe_account, fetched_stripe_account,
                       expected_price, charge, intent, invoice, invoice_payments,
                       subscription, now):
    """Validate a synthetic contract; return a candidate for CI staging only.

    Account provenance is supplied by the isolated test harness. No API caller,
    public endpoint, signature verification or authorization is supplied here.
    """
    s = obj(sio)
    need(s.get("source") == "synthetic_fixture" and s.get("account") == "sio_fixture"
         and s.get("livemode") is False, "source_unverified")
    need(ident(expected_stripe_account, "acct_") and
         expected_stripe_account == fetched_stripe_account, "account_mismatch")
    for key in ("payment_id", "subscription_id", "order_item_id", "price_plan_id"):
        need(integer(s.get(key), 1), "sio_identity")
    need(ident(s.get("charge_id"), "ch_") and ident(expected_price, "price_"), "reference_missing")
    net, tax, total = (s.get(k) for k in ("net", "tax", "total"))
    need(all(integer(v) for v in (net, tax, total)) and total > 0
         and net + tax == total and net == CATALOG.get(s["price_plan_id"])
         and s.get("currency") == "eur", "amount_mismatch")
    c, p, i, sub = map(obj, (charge, intent, invoice, subscription))
    ip = one(invoice_payments)
    for record, kind, prefix in ((c,"charge","ch_"),(p,"payment_intent","pi_"),
                                 (i,"invoice","in_"),(ip,"invoice_payment","inpay_"),
                                 (sub,"subscription","sub_")):
        need(record.get("object") == kind and ident(record.get("id"), prefix)
             and record.get("livemode") is False, "object_or_mode")
    need(c["id"] == s["charge_id"] and p.get("latest_charge") == c["id"]
         and c.get("payment_intent") == p["id"] and ip.get("invoice") == i["id"]
         and obj(ip.get("payment")).get("type") == "payment_intent"
         and ip["payment"].get("payment_intent") == p["id"], "payment_link")
    customer = sub.get("customer")
    need(ident(customer, "cus_") and all(r.get("customer") == customer for r in (c,p,i)), "customer_link")
    need(c.get("paid") is True and c.get("captured") is True and c.get("status") == "succeeded"
         and c.get("refunded") is False and c.get("disputed") is False
         and money(c,"amount_refunded",0) and c.get("dispute") is None
         and p.get("status") == "succeeded" and ip.get("status") == "paid"
         and i.get("status") == "paid" and sub.get("status") == "active", "payment_state")
    need(all(r.get("currency") == "eur" for r in (c,p,i,ip))
         and money(c,"amount",total) and money(c,"amount_captured",total)
         and money(p,"amount",total) and money(p,"amount_received",total)
         and money(ip,"amount_paid",total) and money(i,"amount_paid",total)
         and money(i,"amount_due",total) and money(i,"total",total)
         and money(i,"total_excluding_tax",net) and money(i,"subtotal",net)
         and money(i,"subtotal_excluding_tax",net) and money(i,"amount_remaining",0)
         and all(money(i,k,0) for k in ("pre_payment_credit_notes_amount","post_payment_credit_notes_amount",
                                       "starting_balance","ending_balance"))
         and sum_tax(i.get("total_taxes")) == tax, "financial_mismatch")
    need(i.get("billing_reason") in ("subscription_create","subscription_cycle"), "billing_reason")
    # systemeio_sid semantics remain a hypothesis; even an exact match is not
    # authority to grant rights. Both metadata copies must agree in this fixture.
    parent = obj(i.get("parent"))
    details = obj(parent.get("subscription_details"))
    sid = str(s["subscription_id"])
    need(parent.get("type") == "subscription_details" and details.get("subscription") == sub["id"]
         and obj(sub.get("metadata")).get("systemeio_sid") == sid
         and obj(details.get("metadata")).get("systemeio_sid") == sid, "subscription_link")
    item = one(sub.get("items"))
    price = obj(item.get("price"))
    recurring = obj(price.get("recurring"))
    need(ident(item.get("id"),"si_") and money(item,"quantity",1)
         and price.get("id") == expected_price and price.get("currency") == "eur"
         and money(price,"unit_amount",net) and price.get("tax_behavior") == "exclusive"
         and recurring.get("interval") == "month" and money(recurring,"interval_count",1)
         and recurring.get("usage_type") == "licensed", "price_link")
    line = one(i.get("lines"))
    lp = obj(line.get("parent"))
    ld = obj(lp.get("subscription_item_details"))
    pricing = obj(line.get("pricing"))
    need(ident(line.get("id"),"il_") and lp.get("type") == "subscription_item_details"
         and ld.get("proration") is False and ld.get("subscription") == sub["id"]
         and ld.get("subscription_item") == item["id"]
         and pricing.get("type") == "price_details"
         and obj(pricing.get("price_details")).get("price") == expected_price
         and line.get("currency") == "eur" and money(line,"quantity",1) and money(line,"amount",net)
         and line.get("discount_amounts") == [] and line.get("pretax_credit_amounts") == []
         and sum_tax(line.get("taxes")) == tax, "line_mismatch")
    period = obj(line.get("period"))
    start,end,paid,invoice_paid = (period.get("start"),period.get("end"),s.get("paid_at"),
                                  obj(i.get("status_transitions")).get("paid_at"))
    need(all(integer(v,1,253402300799) for v in (start,end,paid,invoice_paid,now))
         and 27*86400 <= end-start <= 32*86400 and start <= paid <= now < end
         and start <= invoice_paid <= now, "period_invalid")
    return Candidate(s["account"],s["payment_id"],s["subscription_id"],s["order_item_id"],
                     s["price_plan_id"],expected_stripe_account,c["id"],p["id"],i["id"],ip["id"],
                     sub["id"],item["id"],expected_price,start,end,net,tax,total)
