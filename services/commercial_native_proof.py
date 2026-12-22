"""Provider-native commercial proof reconciliation; no write, no command signer.

This component is deliberately not mounted in the LGD app. Authenticated SIO
sale/payment notices and a Stripe event + live API reads must all agree. Even
then, a direct provider payment-id binding is still unproven: REVIEW only.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import json
import re
import ssl
from urllib.parse import urlencode

from services.commercial_event_guard import authenticate, MAX_BODY

VERSION = "2026-11-18.endive"
PLAN = {3309682: 2900, 3309684: 6700, 3309687: 9700}
SALE_STEP = 22927242
SALE_FUNNEL = 6294704
MAX_RESPONSE = 2 * 1024 * 1024


class Review(Exception):
    """Fixed reason codes; no provider payload, PII or secrets."""


def require(condition, reason):
    if not condition:
        raise Review(reason)


def obj(value):
    require(type(value) is dict, "shape")
    return value


def number(value, expected=None):
    require(type(value) is int and 0 <= value < 2**63 and
            (expected is None or value == expected), "integer_mismatch")
    return value


def pos(value):
    require(number(value) > 0, "identity")
    return value


def ident(value, prefix):
    require(isinstance(value, str) and re.fullmatch(re.escape(prefix)+r"[A-Za-z0-9_]{1,128}", value), "identity")
    return value


def one(value):
    value = obj(value)
    require(value.get("object") == "list" and value.get("has_more") is False
            and type(value.get("data")) is list and len(value["data"]) == 1, "ambiguous_collection")
    return obj(value["data"][0])


def single(value):
    require(type(value) is list and len(value) == 1, "ambiguous_order")
    return obj(value[0])


def iso(value):
    require(isinstance(value, str) and len(value) <= 64, "time")
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(when.tzinfo is not None, "time")
        return int(when.timestamp())
    except (ValueError, OverflowError, OSError):
        raise Review("time") from None


def email(value):
    require(isinstance(value, str) and len(value) <= 254 and value.count("@") == 1
            and not any(c.isspace() or ord(c) < 32 for c in value), "customer_identity")
    return value.lower()


def plan(value):
    value = obj(value)
    pid = pos(value.get("id"))
    require(pid in PLAN, "foreign_catalog")
    number(value.get("amount"), PLAN[pid])
    r = obj(value.get("recurringOptions"))
    require(str(value.get("currency", "")).lower() == "eur" and value.get("type") == "subscription"
            and r.get("interval") == "month" and r.get("limitOfPayments", "missing") is None,
            "catalog_terms")
    number(r.get("intervalCount"), 1)
    number(r.get("trialPeriod"), 0)
    return pid


@dataclass(frozen=True)
class SioPair:
    scope: int
    order: int
    item: int
    sid: int
    payment: int
    price: int
    net: int
    tax: int
    total: int
    paid_at: int
    buyer: str
    processor: str


def verify_sio_pair(sale_raw, sale_headers, payment_raw, payment_headers, *, environ):
    """Verify distinct native signatures before examining identity or scope."""
    legacy = environ.get("SYSTEMEIO_WEBHOOK_SECRET", "")
    sale = authenticate(sale_raw, sale_headers, legacy, environ)
    pay = authenticate(payment_raw, payment_headers, legacy, environ)
    require(sale.native and sale.event == "SALE_NEW" and pay.native and
            pay.event == "SUBSCRIPTION_PAYMENT_SUCCESSFUL", "native_pair_required")
    s, p = sale.body, pay.body
    step = obj(s.get("funnelStep"))
    require(step.get("type") == "offer-form", "foreign_scope")
    number(step.get("id"), SALE_STEP)
    number(obj(step.get("funnel")).get("id"), SALE_FUNNEL)
    a, b = obj(s.get("customer")), obj(p.get("customer"))
    number(a.get("id"), pos(b.get("id")))
    number(a.get("contactId"), pos(b.get("contactId")))
    buyer = email(a.get("email"))
    require(buyer == email(b.get("email")), "customer_mismatch")
    processor = a.get("paymentProcessor")
    require(processor in ("stripe", "paypal") and processor == b.get("paymentProcessor"), "processor_mismatch")
    order, item = obj(s.get("order")), obj(s.get("orderItem"))
    order_id, item_id = pos(order.get("id")), pos(item.get("id"))
    row = single(p.get("items"))
    number(row.get("orderId"), order_id)
    number(row.get("orderItemId"), item_id)
    price = plan(s.get("pricePlan"))
    require(price == plan(row.get("pricePlan")), "plan_mismatch")
    payment = obj(p.get("payment"))
    amount = obj(payment.get("amount"))
    net, tax, total = number(amount.get("net"), PLAN[price]), number(amount.get("tax")), pos(amount.get("total"))
    require(total == net + tax and str(amount.get("currency", "")).lower() == "eur", "payment_terms")
    paid = iso(payment.get("paidAt"))
    # Processing timestamps may differ; do not infer payment identity from them.
    require(iso(order.get("createdAt")) <= paid and iso(item.get("createdAt")) <= paid, "event_order")
    return SioPair(SALE_STEP, order_id, item_id, pos(p.get("subscriptionId")),
                   pos(payment.get("id")), price, net, tax, total, paid, buyer, processor)


def json_object(raw):
    def pairs(items):
        out = {}
        for k, v in items:
            require(k not in out, "duplicate_json_key")
            out[k] = v
        return out
    def invalid(_):
        raise Review("nonfinite_json")
    try:
        return obj(json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid))
    except (UnicodeError, ValueError, RecursionError, OverflowError):
        raise Review("invalid_json") from None


def stripe_event(raw, signature, secret, *, now, live):
    """Stripe snapshot verification: v1 HMAC over the exact raw signed bytes."""
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_BODY, "body_size")
    require(isinstance(secret, str) and secret.startswith("whsec_") and len(secret) >= 32, "secret_config")
    require(isinstance(signature, str) and len(signature) <= 4096, "signature")
    parts = [piece.partition("=") for piece in signature.split(",")]
    times = [v for k, eq, v in parts if k == "t" and eq]
    sigs = [v for k, eq, v in parts if k == "v1" and eq]
    require(len(times) == 1 and re.fullmatch(r"[0-9]{1,12}", times[0]) and
            0 < len(sigs) <= 8 and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in sigs), "signature")
    require(abs(int(times[0]) - now) <= 300, "signature_stale")
    expected = hmac.new(secret.encode(), times[0].encode()+b"."+raw, hashlib.sha256).hexdigest()
    require(any(hmac.compare_digest(expected, sig) for sig in sigs), "signature")
    ev = json_object(raw)
    require(ev.get("object") == "event" and ev.get("livemode") is live and
            ev.get("type") in ("invoice.paid", "invoice.payment_succeeded"), "stripe_event_scope")
    ident(ev.get("id"), "evt_")
    invoice = obj(obj(ev.get("data")).get("object"))
    require(invoice.get("object") == "invoice", "stripe_event_shape")
    ident(invoice.get("id"), "in_")
    return ev


class StripeRead:
    """Restricted GET transport, fixed TLS destination, no provider mutation."""
    def __init__(self, *, key, live):
        prefix = "rk_live_" if live else "rk_test_"
        require(isinstance(key, str) and re.fullmatch(re.escape(prefix)+r"[A-Za-z0-9_]{16,256}", key), "restricted_key_required")
        self.__key = key
        self.calls = 0

    def get(self, resource, identity=None):
        allowed = {"events":"evt_", "invoices":"in_", "subscriptions":"sub_", "payment_intents":"pi_", "charges":"ch_"}
        if resource == "account" and identity is None:
            path = "/v1/account"
        elif resource == "invoice_payments":
            path = "/v1/invoice_payments?"+urlencode({"invoice":ident(identity,"in_"),"limit":10})
        else:
            require(resource in allowed, "get_not_allowed")
            path = "/v1/"+resource+"/"+ident(identity,allowed[resource])
        self.calls += 1
        require(self.calls <= 8, "request_budget")
        connection = None
        try:
            connection = http.client.HTTPSConnection("api.stripe.com", 443, timeout=6, context=ssl.create_default_context())
            connection.request("GET", path, headers={"Authorization":"Bearer "+self.__key,
                                "Stripe-Version":VERSION,"Accept":"application/json"})
            reply = connection.getresponse()
            require(reply.status == 200 and "application/json" in reply.getheader("Content-Type", ""), "provider_unavailable")
            data = reply.read(MAX_RESPONSE+1)
            require(len(data) <= MAX_RESPONSE, "provider_response_size")
            return json_object(data)
        except Review:
            raise
        except Exception:
            raise Review("provider_unavailable") from None
        finally:
            if connection is not None:
                connection.close()


def exact(read, resource, identity, kind, live):
    value = obj(read(resource, identity))
    require(value.get("object") == kind and value.get("id") == identity and value.get("livemode") is live, "stripe_identity_mode")
    return value


def reconcile_stripe(pair, raw, signature, *, secret, read, account, live, allowed_prices, now):
    """Return only minimized REVIEW evidence. No signer and no commercial writes.

    allowed_prices maps independently inventoried exact Stripe price IDs to
    SIO plan IDs. Corresponding SID metadata establishes subscription-level
    consistency, *not* an immutable payment-id link or verified entitlement.
    """
    require(pair.processor == "stripe", "paypal_separate_proof_required")
    require(type(live) is bool, "mode")
    ident(account, "acct_")
    event = stripe_event(raw, signature, secret, now=now, live=live)
    a = obj(read("account", None))
    require(a.get("object") == "account" and a.get("id") == account, "wrong_account")
    require(event.get("account") in (None, account) and event.get("context") is None, "wrong_account")
    e = exact(read,"events",event["id"],"event",live)
    eid = obj(obj(event["data"])["object"])["id"]
    require(e.get("type") == event["type"] and obj(obj(e.get("data")).get("object")).get("id") == eid
            and e.get("account") in (None,account) and e.get("context") is None, "event_mismatch")
    invoice = exact(read,"invoices",eid,"invoice",live)
    require(invoice.get("status") == "paid" and invoice.get("billing_reason") in ("subscription_create","subscription_cycle")
            and invoice.get("currency") == "eur" and email(invoice.get("customer_email")) == pair.buyer, "invoice_state")
    for key in ("amount_paid","amount_due","total"):
        number(invoice.get(key),pair.total)
    number(invoice.get("total_excluding_tax"),pair.net)
    number(invoice.get("amount_remaining"),0)
    for key in ("starting_balance","ending_balance","pre_payment_credit_notes_amount","post_payment_credit_notes_amount"):
        number(invoice.get(key),0)
    parent = obj(invoice.get("parent"))
    detail = obj(parent.get("subscription_details"))
    require(parent.get("type") == "subscription_details", "subscription_link")
    sid = ident(detail.get("subscription"),"sub_")
    sub = exact(read,"subscriptions",sid,"subscription",live)
    require(obj(sub.get("metadata")).get("systemeio_sid") == str(pair.sid),"sio_subscription_mismatch")
    require(obj(detail.get("metadata")).get("systemeio_sid") == str(pair.sid),"sio_subscription_snapshot_mismatch")
    require(sub.get("status") == "active", "subscription_state")
    customer = ident(sub.get("customer"),"cus_")
    require(invoice.get("customer") == customer,"customer_mismatch")
    item = one(sub.get("items"))
    price = obj(item.get("price"))
    pid = ident(price.get("id"),"price_")
    number(item.get("quantity"),1)
    require(allowed_prices.get(pid) == pair.price and obj(price.get("metadata")).get("sio-price-plan-id") == str(pair.price)
            and price.get("livemode") is live and price.get("object") == "price" and price.get("currency") == "eur"
            and price.get("tax_behavior") == "exclusive", "stripe_catalog_mismatch")
    number(price.get("unit_amount"),pair.net)
    recurring = obj(price.get("recurring"))
    require(recurring.get("interval") == "month" and recurring.get("usage_type") == "licensed","stripe_catalog_terms")
    number(recurring.get("interval_count"),1)
    line = one(invoice.get("lines"))
    lp = obj(line.get("parent"))
    ld = obj(lp.get("subscription_item_details"))
    pricing = obj(line.get("pricing"))
    require(lp.get("type") == "subscription_item_details" and ld.get("proration") is False
            and ld.get("subscription") == sid and ld.get("subscription_item") == ident(item.get("id"),"si_")
            and pricing.get("type") == "price_details" and obj(pricing.get("price_details")).get("price") == pid
            and line.get("currency") == "eur" and line.get("discount_amounts") == [] and line.get("pretax_credit_amounts") == [], "invoice_line")
    number(line.get("amount"),pair.net)
    number(line.get("quantity"),1)
    ip = one(read("invoice_payments",eid))
    require(ip.get("object") == "invoice_payment" and ip.get("livemode") is live and ip.get("invoice") == eid
            and ip.get("status") == "paid" and ip.get("currency") == "eur", "invoice_payment")
    ident(ip.get("id"),"inpay_")
    number(ip.get("amount_paid"),pair.total)
    payment = obj(ip.get("payment"))
    require(payment.get("type") == "payment_intent","out_of_band_payment")
    intent = exact(read,"payment_intents",ident(payment.get("payment_intent"),"pi_"),"payment_intent",live)
    require(intent.get("status") == "succeeded" and intent.get("currency") == "eur" and intent.get("customer") == customer,"payment_intent")
    number(intent.get("amount"),pair.total)
    number(intent.get("amount_received"),pair.total)
    charge = exact(read,"charges",ident(intent.get("latest_charge"),"ch_"),"charge",live)
    require(charge.get("status") == "succeeded" and charge.get("paid") is True and charge.get("captured") is True
            and charge.get("refunded") is False and charge.get("disputed") is False and charge.get("dispute", "missing") is None
            and charge.get("payment_intent") == intent["id"] and charge.get("customer") == customer and charge.get("currency") == "eur", "charge_state")
    number(charge.get("amount"),pair.total)
    number(charge.get("amount_captured"),pair.total)
    number(charge.get("amount_refunded"),0)
    period = obj(line.get("period"))
    start,end,paid = pos(period.get("start")),pos(period.get("end")),pos(obj(invoice.get("status_transitions")).get("paid_at"))
    require(27*86400 <= end-start <= 32*86400 and start <= paid < end and abs(paid-pair.paid_at) <= 300, "period_or_time_mismatch")
    # No documented immutable SIO payment.id -> Stripe invoice/payment id.
    # Matching subscription metadata, terms and dates cannot authorize access.
    return {"status":"review", "reason":"provider_payment_link_unproven", "subscription":"consistent",
            "catalog":"consistent", "payment":"stripe_confirmed", "cycle":invoice["billing_reason"],
            "rights":"disabled", "quota_write_allowed":False, "apply_now":False}


def verify_native_proofs(*, sale_raw, sale_headers, payment_raw, payment_headers,
                         stripe_raw, stripe_signature, environ):
    """Internal orchestration for a future durable worker; disabled by default.

    This is not a public route. The environment is trusted deployment config,
    never data parsed from an HTTP request. No settings from LGD DB are used.
    """
    require(environ.get("LGD_NATIVE_PROOF_ENABLED") == "1", "disabled")
    mode = environ.get("LGD_NATIVE_PROOF_MODE")
    require(mode in ("test", "live"), "mode")
    live = mode == "live"
    account = ident(environ.get("LGD_NATIVE_PROOF_STRIPE_ACCOUNT"),"acct_")
    raw_map = environ.get("LGD_NATIVE_PROOF_STRIPE_PRICE_MAP", "")
    require(isinstance(raw_map,str) and 0 < len(raw_map) <= 8192,"catalog_config")
    allowed = json_object(raw_map.encode())
    require(0 < len(allowed) <= 30, "catalog_config")
    for key,value in allowed.items():
        ident(key,"price_")
        require(type(value) is int and value in PLAN,"catalog_config")
    require(set(allowed.values()) == set(PLAN), "catalog_config")
    pair = verify_sio_pair(sale_raw,sale_headers,payment_raw,payment_headers,environ=environ)
    require(pair.processor == "stripe", "paypal_separate_proof_required")
    secret = environ.get("LGD_NATIVE_PROOF_STRIPE_WEBHOOK_SECRET", "")
    require(secret not in {environ.get("SYSTEMEIO_WEBHOOK_SECRET"),environ.get("LGD_SIO_NATIVE_SECRET_SALE"),
                           environ.get("LGD_SIO_NATIVE_SECRET_PAYMENT")},"secret_reuse")
    read = StripeRead(key=environ.get("LGD_NATIVE_PROOF_STRIPE_READ_KEY"),live=live)
    return reconcile_stripe(pair,stripe_raw,stripe_signature,secret=secret,read=read.get,
           account=account,live=live,allowed_prices=allowed,now=int(datetime.now(timezone.utc).timestamp()))
