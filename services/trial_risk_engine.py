"""A.6 deterministic trial risk policy. No database or external calls."""
from dataclasses import dataclass
import re

POLICY_VERSION = "a6-v1"


@dataclass(frozen=True)
class Risk:
    score: int
    decision: str
    reasons: tuple[str, ...]
    retry_after: int = 0


def mailbox_identity(email: str) -> str:
    """Correlation only: never replace the actual login/activation email."""
    clean = email.strip().lower()
    local, sep, domain = clean.rpartition("@")
    if sep and domain in {"gmail.com", "googlemail.com"}:
        base = local.split("+", 1)[0].replace(".", "")
        if re.fullmatch(r"[a-z0-9]+", base):
            return base + "@gmail.com"
    return clean


def assess(*, email_signal: str, prior_grants: int, mailbox_10m: int,
           ip_10m: int | None, ip_24h: int | None, ip_grants_24h: int | None,
           ip_grants_7d: int | None) -> Risk:
    reasons = [email_signal]
    score = 0
    if email_signal == "disposable_email_domain":
        score += 60
    elif email_signal == "email_domain_invalid":
        score += 60
    if ip_grants_24h is not None and ip_grants_24h >= 5:
        score += 45
        reasons.append("ip_many_grants_24h")
    elif ((ip_grants_24h is not None and ip_grants_24h >= 2)
          or (ip_grants_7d is not None and ip_grants_7d >= 5)):
        score += 25
        reasons.append("ip_repeat_grants")
    if prior_grants > 0:
        score = 100
        reasons.append("mailbox_prior_trial_30d")
    # Limits apply to verified activation submissions, not all HTTP traffic.
    if ip_24h is not None and ip_24h >= 30:
        reasons.append("ip_limit_24h")
        return Risk(min(score, 100), "rate_limited", tuple(reasons), 86400)
    if mailbox_10m >= 3 or (ip_10m is not None and ip_10m >= 10):
        if mailbox_10m >= 3:
            reasons.append("mailbox_limit_10m")
        if ip_10m is not None and ip_10m >= 10:
            reasons.append("ip_limit_10m")
        return Risk(min(score, 100), "rate_limited", tuple(reasons), 600)
    if prior_grants > 0:
        return Risk(100, "deny", tuple(reasons))
    return Risk(min(score, 100), "review" if score >= 60 else "allow", tuple(reasons))
