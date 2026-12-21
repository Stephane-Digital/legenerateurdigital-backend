"""Legacy path classifier for local tests, not mounted in any HTTP app.

An automation notice is NEVER commercial authority. It is not stored, sent,
applied or forwarded, even if its payload claims verification or contains
an existing LGD email. The ported path names are compatibility targets only.
"""
import json

from .contract import result

PATHS = frozenset({"/webhooks/systemeio", "/webhooks/systemeio/", "/systeme-webhooks/events"})
EVENTS = {
    "CONTACT_OPT_IN": "trial_opt_in", "TRIAL_OPTIN": "trial_opt_in",
    "SALE_NEW": "sale", "NEW_SALE": "sale", "SALE_COMPLETED": "sale",
    "SUBSCRIPTION_PAYMENT_SUCCESSFUL": "payment_notice",
    "SUBSCRIPTION_PAYMENT_FAILED": "payment_failure", "PAYMENT_FAILED": "payment_failure",
    "SALE_CANCELED": "cancel_notice", "SALE_CANCELLED": "cancel_notice",
    "SUBSCRIPTION_CANCELED": "cancel_notice", "SUBSCRIPTION_CANCELLED": "cancel_notice",
}
MAX_BYTES = 262144


def inspect_notice(path, raw):
    if type(path) is not str or path not in PATHS:
        return result("ignored", "unknown_legacy_path")
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_BYTES:
        return result("ignored", "invalid_notice")
    try:
        def pairs(items):
            value = {}
            for k, v in items:
                if k in value:
                    raise ValueError("duplicate")
                value[k] = v
            return value
        def nonfinite(_):
            raise ValueError("nonfinite")
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=nonfinite)
    except (ValueError, UnicodeError, RecursionError):
        return result("ignored", "invalid_notice")
    if type(body) is not dict:
        return result("ignored", "invalid_notice")
    data = body.get("data", {})
    if type(data) is not dict:
        return result("ignored", "invalid_notice")
    names = [obj[k] for obj in (body, data) for k in ("event", "type", "event_type", "name") if k in obj]
    if not names or any(type(n) is not str or n.upper() not in EVENTS for n in names):
        return result("review", "unclassified_legacy_notice")
    kinds = {EVENTS[n.upper()] for n in names}
    if len(kinds) != 1:
        return result("review", "conflicting_legacy_notice")
    return result("review", "independent_evidence_required", notice_kind=kinds.pop())


def diagnostic():
    return result("review", "operator_diagnostic_no_authority")
