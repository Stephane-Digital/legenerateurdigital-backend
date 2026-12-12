"""B7.1 BIS — local, read-only discovery; NOT an entitlement adapter.

The subscription-list path is a discovery candidate, not an authenticated
provider contract. No database, file write, webhook, or email operations.
Do not run with a production service environment or in automated CI.
"""
import getpass
import json
import re
import sys
import urllib.error
import urllib.request

URL = "https://api.systeme.io/api/payment/subscriptions?limit=10"
MAX_BYTES = 1_048_576
# Candidate names, not claims that Systeme.io returns these fields.
FIELDS = (
    "id", "status", "createdAt", "startedAt", "startDate", "endDate",
    "periodStart", "periodEnd", "currentPeriodStart", "currentPeriodEnd",
    "current_period_start", "current_period_end", "nextPaymentAt",
    "nextPaymentDate", "nextBillingDate", "cancelAt", "canceledAt",
    "cancelledAt", "endedAt", "cancelAtPeriodEnd", "subscriptionId",
    "customerId", "pricePlanId", "paymentProcessor", "externalId",
    "customer.id", "customer.email", "customer.paymentProcessor",
    "pricePlan.id", "payment.id", "payment.paidAt",
    "period.start", "period.end", "billingPeriod.start", "billingPeriod.end",
    "resources", "items", "payments",
)
# These IDs are the audited catalog snapshot, not runtime configuration.
LGD_PLANS = {3309682: 2900, 3309684: 6700, 3309687: 9700}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _lookup(obj, path):
    for key in path.split("."):
        if not isinstance(obj, dict) or key not in obj:
            return False, None
        obj = obj[key]
    return True, obj


def summarize(body):
    """Output field presence/counts only; never output any record values."""
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        return {"shape": "unexpected", "records_examined": 0}
    items = body["items"]
    if len(items) > 10 or any(not isinstance(item, dict) for item in items):
        return {"shape": "unexpected", "records_examined": 0}
    fields = {}
    for path in FIELDS:
        found = [value for row in items for present, value in [_lookup(row, path)] if present]
        if found:
            fields[path] = {"present": len(found), "non_null": sum(v is not None for v in found)}
    return {"shape": "collection", "records_examined": len(items),
            "has_more": body.get("hasMore") if type(body.get("hasMore")) is bool else None,
            "candidate_fields": fields,
            "note": "Presence only; meaning, LGD ownership and period authority not verified."}


def inspect_payment(body):
    """Diagnostic for an already isolated sample. Never grants access.

    A caller still needs a signed receipt and independently matched invoice
    evidence. This helper deliberately never returns an approval.
    """
    if not isinstance(body, dict):
        return {"status": "review", "reason": "invalid_shape"}
    items = body.get("items")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return {"status": "review", "reason": "ambiguous_items"}
    plan = items[0].get("pricePlan")
    payment = body.get("payment")
    if not isinstance(plan, dict) or not isinstance(payment, dict):
        return {"status": "review", "reason": "invalid_shape"}
    price_id = plan.get("id")
    if type(price_id) is not int or price_id not in LGD_PLANS:
        return {"status": "review", "reason": "outside_audited_catalog"}
    amount = payment.get("amount")
    if not isinstance(amount, dict):
        return {"status": "review", "reason": "missing_amount"}
    net, tax, total = (amount.get(k) for k in ("net", "tax", "total"))
    if (any(type(v) is not int or v < 0 for v in (net, tax, total))
            or total <= 0 or net + tax != total
            or not isinstance(amount.get("currency"), str)
            or amount["currency"].lower() != "eur"):
        return {"status": "review", "reason": "inconsistent_amount"}
    nominal = LGD_PLANS[price_id]
    reason = ("tax_difference" if net == nominal and total != nominal
              else "nominal_matches_net_and_total" if net == total == nominal
              else "price_or_discount_review")
    return {"status": "review", "reason": reason, "period_verified": False}


def probe(key):
    if not isinstance(key, str) or not 1 <= len(key) <= 512 or re.search(r"[^\x21-\x7e]", key):
        return {"status": "invalid_key_format"}
    request = urllib.request.Request(URL, headers={"X-API-Key": key, "Accept": "application/json"}, method="GET")
    try:
        # Fixed HTTPS destination; redirects disabled so credentials cannot be forwarded.
        # Ignore environment-provided HTTP proxies for this local diagnostic.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                return {"http_status": response.status}
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return {"status": "response_too_large"}
        return {"http_status": 200, **summarize(json.loads(raw))}
    except urllib.error.HTTPError as exc:
        # Do not log response bodies or headers (may contain personal data).
        return {"http_status": exc.code}
    except (OSError, ValueError, UnicodeError, RecursionError):
        return {"status": "unavailable_or_invalid_response"}


def main():
    if not sys.stdin.isatty():
        raise SystemExit("Local interactive terminal required.")
    key = getpass.getpass("Systeme.io public API key (hidden; never paste in chat): ")
    print(json.dumps(probe(key), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
