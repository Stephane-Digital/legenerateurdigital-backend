"""A.5: local, exact-domain classification; never makes an enrollment decision."""
from __future__ import annotations

from functools import lru_cache
import logging
from pathlib import Path
import re

log = logging.getLogger(__name__)
DATA = Path(__file__).resolve().parent / "data"
SOURCE_REVISION = "b1f44bca6fa9770956651a68d6f55b8f05d1c45a"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")

DISPOSABLE = "disposable_email_domain"
ALLOWLISTED = "email_domain_allowlisted"
NOT_LISTED = "email_domain_not_listed"
UNAVAILABLE = "email_domain_check_unavailable"
INVALID = "email_domain_invalid"


def normalize_domain(value: str) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    try:
        # IDNA also canonicalizes the Unicode full stop variants.
        domain = value.strip().encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        return None
    if domain.endswith("."):
        domain = domain[:-1]
    labels = domain.split(".")
    if len(domain) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels):
        return None
    if not any(c.isalpha() for c in labels[-1]):
        return None
    return domain


def email_domain(email: str) -> str | None:
    if not isinstance(email, str) or len(email) > 1024:
        return None
    local, sep, domain = email.strip().rpartition("@")
    if not sep or not local or "@" in local or any(c.isspace() for c in local + domain):
        return None
    # This is domain classification, not mailbox validation or identity normalization.
    return normalize_domain(domain)


def _read_domains(path: Path) -> frozenset[str]:
    entries = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        domain = normalize_domain(value)
        if domain is None:
            # Do not silently interpret invalid rules as wildcards.
            continue
        entries.add(domain)
    if not entries:
        raise ValueError("Empty domain dataset")
    return frozenset(entries)


@lru_cache(maxsize=1)
def _load_lists() -> tuple[frozenset[str], frozenset[str]]:
    allow = _read_domains(DATA / "trial_email_allowlist.txt")
    disposable = _read_domains(DATA / "disposable_email_domains.txt")
    if not {"gmail.com", "outlook.com", "privaterelay.appleid.com"} <= allow:
        raise ValueError("Missing essential allowlist entries")
    if len(disposable) < 1000 or not {"yopmail.com", "mailinator.com"} <= disposable:
        raise ValueError("Incomplete disposable domain dataset")
    return allow, disposable


def classify_email_domain(email: str) -> str:
    domain = email_domain(email)
    if domain is None:
        return INVALID
    try:
        allow, disposable = _load_lists()
    except (OSError, UnicodeError, ValueError) as exc:
        # No raw address, domain, list path or exception message in logs.
        log.warning("Trial email domain check unavailable: %s", type(exc).__name__)
        return UNAVAILABLE
    if domain in allow:
        return ALLOWLISTED
    if domain in disposable:
        return DISPOSABLE
    return NOT_LISTED
