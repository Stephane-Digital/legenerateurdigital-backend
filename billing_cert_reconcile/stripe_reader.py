"""Bounded read-only Stripe TEST diagnostic; no writes, SDK or provider webhooks."""
import http.client
import json
import re
import ssl
from urllib.parse import urlencode

ACCOUNT = "acct_1TOJ29QzGKzqWybW"  # independently observed LGD TEST account
VERSION = "2026-11-18.endive"
MAX_BODY = 2 * 1024 * 1024


class Review(RuntimeError):
    """Fixed diagnostic codes only; never output identities or credentials."""


def need(ok, code):
    if not ok:
        raise Review(code)


def ident(v, prefix):
    return isinstance(v, str) and re.fullmatch(re.escape(prefix)+r"[A-Za-z0-9_]{1,100}", v) is not None


def obj(v):
    need(type(v) is dict, "shape")
    return v


def integer(v, expected):
    return type(v) is int and v == expected


def one(v):
    v = obj(v)
    need(v.get("object") == "list" and v.get("has_more") is False
         and type(v.get("data")) is list and len(v["data"]) == 1, "ambiguous_collection")
    return obj(v["data"][0])


def exact(data, kind, id_):
    data = obj(data)
    need(data.get("object") == kind and data.get("id") == id_ and data.get("livemode") is False,
         "object_or_mode")
    return data


class StripeRead:
    """Fixed TLS host; explicit HTTP GET allowlist, no redirects/proxy or caller URL."""
    def __init__(self, restricted_key):
        need(isinstance(restricted_key, str) and re.fullmatch(r"rk_test_[A-Za-z0-9_]{16,256}", restricted_key) is not None,
             "test_restricted_key_required")
        self.__key = restricted_key
        self.calls = 0

    def get(self, path, query=None):
        suffixes = {"charges":"ch_", "payment_intents":"pi_", "invoices":"in_", "subscriptions":"sub_"}
        parts = path.split("/")
        query = query if query is not None else {}
        allowed = path == "/v1/account" and query == {}
        if len(parts) == 4 and parts[:2] == ["", "v1"] and parts[2] in suffixes:
            allowed = ident(parts[3], suffixes[parts[2]]) and query == {}
        if path == "/v1/invoice_payments":
            keys = set(query)
            allowed = (keys == {"invoice", "limit"} and ident(query.get("invoice"), "in_")
                       and query.get("limit") == 10) or (
                       keys == {"payment[type]", "payment[payment_intent]", "limit"}
                       and query.get("payment[type]") == "payment_intent"
                       and ident(query.get("payment[payment_intent]"), "pi_") and query.get("limit") == 10)
        need(allowed, "get_not_allowed")
        self.calls += 1
        need(self.calls <= 8, "request_budget")
        conn = None
        try:
            conn = http.client.HTTPSConnection("api.stripe.com", 443, timeout=6,
                                                context=ssl.create_default_context())
            target = path + ("?" + urlencode(query) if query else "")
            conn.request("GET", target, headers={"Authorization":"Bearer "+self.__key,
                         "Stripe-Version":VERSION, "Accept":"application/json"})
            response = conn.getresponse()
            need(response.status == 200 and ("application/json" in response.getheader("Content-Type","")),
                 "provider_unavailable")
            data = response.read(MAX_BODY+1)
            need(len(data) <= MAX_BODY, "provider_response_too_large")
            def unique(pairs):
                result = {}
                for k,v in pairs:
                    need(k not in result, "duplicate_json_key")
                    result[k] = v
                return result
            return obj(json.loads(data, object_pairs_hook=unique))
        except Review:
            raise
        except Exception:
            raise Review("provider_unavailable") from None
        finally:
            if conn is not None:
                conn.close()


def trace(get, *, charge_id, expected_price, sio_subscription):
    """Return consistency only; no verified SIO ownership or entitlement outcome."""
    need(ident(charge_id,"ch_") and ident(expected_price,"price_")
         and type(sio_subscription) is int and sio_subscription > 0, "selection")
    account = obj(get("/v1/account", {}))
    need(account.get("object") == "account" and account.get("id") == ACCOUNT, "account_mismatch")
    c = exact(get("/v1/charges/"+charge_id, {}), "charge", charge_id)
    pi = c.get("payment_intent")
    need(ident(pi,"pi_"), "payment_link")
    need(c.get("status") == "succeeded" and c.get("paid") is True and c.get("captured") is True
         and c.get("refunded") is False and c.get("disputed") is False and "dispute" in c and c["dispute"] is None
         and c.get("currency") == "eur" and all(integer(c.get(k),v) for k,v in
             (("amount",100),("amount_captured",100),("amount_refunded",0))), "charge_state")
    p = exact(get("/v1/payment_intents/"+pi, {}), "payment_intent", pi)
    need(p.get("latest_charge") == charge_id and p.get("status") == "succeeded"
         and p.get("currency") == "eur" and integer(p.get("amount"),100)
         and integer(p.get("amount_received"),100), "intent_state")
    reverse = one(get("/v1/invoice_payments", {"payment[type]":"payment_intent",
                 "payment[payment_intent]":pi,"limit":10}))
    inv, ipid = reverse.get("invoice"), reverse.get("id")
    need(ident(inv,"in_") and ident(ipid,"inpay_"), "invoice_link")
    ip = one(get("/v1/invoice_payments", {"invoice":inv,"limit":10}))
    for row in (reverse,ip):
        exact(row,"invoice_payment",ipid)
        link = obj(row.get("payment"))
        need(row.get("invoice") == inv and row.get("status") == "paid"
             and row.get("currency") == "eur" and integer(row.get("amount_paid"),100)
             and link.get("type") == "payment_intent" and link.get("payment_intent") == pi,
             "invoice_payment_state")
    i = exact(get("/v1/invoices/"+inv, {}), "invoice", inv)
    need(i.get("status") == "paid" and i.get("currency") == "eur"
         and i.get("billing_reason") in ("subscription_create","subscription_cycle")
         and all(integer(i.get(k),100) for k in ("amount_paid","amount_due","total","total_excluding_tax","subtotal","subtotal_excluding_tax"))
         and all(integer(i.get(k),0) for k in ("amount_remaining","starting_balance","ending_balance",
                     "pre_payment_credit_notes_amount","post_payment_credit_notes_amount"))
         and i.get("total_taxes") == [], "invoice_state")
    parent = obj(i.get("parent"))
    detail = obj(parent.get("subscription_details"))
    sid = detail.get("subscription")
    need(parent.get("type") == "subscription_details" and ident(sid,"sub_"), "subscription_link")
    sub = exact(get("/v1/subscriptions/"+sid, {}), "subscription", sid)
    customer = sub.get("customer")
    need(ident(customer,"cus_") and all(r.get("customer") == customer for r in (c,p,i))
         and sub.get("status") == "active", "customer_subscription_state")
    item = one(sub.get("items"))
    price = obj(item.get("price"))
    recurring = obj(price.get("recurring"))
    need(ident(item.get("id"),"si_") and integer(item.get("quantity"),1)
         and price.get("id") == expected_price and price.get("currency") == "eur"
         and price.get("object") == "price" and price.get("livemode") is False
         and price.get("tax_behavior") == "exclusive" and integer(price.get("unit_amount"),100)
         and recurring.get("interval") == "month" and integer(recurring.get("interval_count"),1)
         and recurring.get("usage_type") == "licensed", "price_state")
    line = one(i.get("lines"))
    lp = obj(line.get("parent"))
    ld = obj(lp.get("subscription_item_details"))
    pricing = obj(line.get("pricing"))
    need(lp.get("type") == "subscription_item_details" and ld.get("proration") is False
         and ld.get("subscription") == sid and ld.get("subscription_item") == item["id"]
         and pricing.get("type") == "price_details" and obj(pricing.get("price_details")).get("price") == expected_price
         and line.get("currency") == "eur" and integer(line.get("quantity"),1)
         and integer(line.get("amount"),100) and line.get("discount_amounts") == []
         and line.get("pretax_credit_amounts") == [] and line.get("taxes") == [], "line_state")
    period = obj(line.get("period"))
    start,end,paid = period.get("start"),period.get("end"),obj(i.get("status_transitions")).get("paid_at")
    need(all(type(v) is int and 0<v<253402300800 for v in (start,end,paid))
         and 27*86400 <= end-start <= 32*86400 and start<=paid<end, "period_state")
    first = obj(sub.get("metadata")).get("systemeio_sid")
    second = obj(detail.get("metadata")).get("systemeio_sid")
    need(all(v is None or v == str(sio_subscription) for v in (first,second)), "metadata_conflict")
    # No provider-authenticated SIO -> Stripe object ID in B9.2 journal.
    # An operator-selected charge and matching metadata never prove ownership.
    return {"stripe":"candidate_consistent", "metadata":"candidate_match" if first is not None and second is not None else "missing",
            "link":"unverified", "decision":"review", "rights":"disabled", "period_start":start,
            "period_end":end, "invoice_paid_at":paid}
