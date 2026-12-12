"""B.7.1 — bounded verified-evidence cycle, disposable CI only.

The evidence iterable is supplied by a trusted caller, not by an HTTP client.
No provider adapter, scheduler or production runtime is enabled here.
Never infer a billing period or opt-in instant from a capture timestamp.
"""
from collections.abc import Mapping
from datetime import datetime
import os

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import make_url

from services import systemeio_access_service as access
from services import systemeio_billing_service as billing

MAX_JOBS = 50
MAX_MAIL = 10
FIELDS = {
    "trial": {"event_id", "email", "verified_optin_at", "reconciliation_ref"},
    "payment": {"event_id", "email", "period_start", "period_end", "reconciliation_ref"},
    "cancel": {"event_id", "email", "effective_at", "reconciliation_ref"},
}
DATES = {"verified_optin_at", "period_start", "period_end", "effective_at"}


def _guard_environment():
    url = make_url(os.environ.get("DATABASE_URL", ""))
    if (os.getenv("APP_ENV") != "test" or os.getenv("LGD_PREPROD_ISOLATED") != "1"
            or url.host != "127.0.0.1" or url.port != 5432
            or url.database != "lgd_trial_shield_ci" or url.username != "lgd_test"
            or not access.enabled()):
        raise RuntimeError("B7.1 requires the disposable CI database and explicit internal mode")


def _guard_db(db):
    name, role, session_role, version = db.execute(text(
        "SELECT current_database(), current_user, session_user, current_setting('server_version_num')"
    )).one()
    if (name, role, session_role) != ("lgd_trial_shield_ci", "lgd_test", "lgd_test") or not 180000 <= int(version) < 190000:
        raise RuntimeError("B7.1 database identity rejected")


def _validate(job):
    if not isinstance(job, Mapping):
        raise ValueError("Invalid evidence")
    kind = job.get("kind")
    if not isinstance(kind, str) or kind not in FIELDS or set(job) != FIELDS[kind] | {"kind"}:
        raise ValueError("Incomplete or unexpected evidence")
    event = job["event_id"]
    email = job["email"]
    ref = job["reconciliation_ref"]
    if (type(event) is not int or event <= 0 or not isinstance(email, str)
            or len(email) > 254 or not email.lower().endswith(".invalid")
            or email.count("@") != 1 or not isinstance(ref, str) or not ref.strip()):
        raise ValueError("Invalid synthetic evidence")
    data = {k: v for k, v in job.items() if k != "kind"}
    data["email"] = email.strip().lower()
    for field in FIELDS[kind] & DATES:
        value = data[field]
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Explicit timezone-aware evidence required")
    return kind, data


def _apply(db, kind, data):
    if kind == "trial":
        return access.provision_trial(db, **data)
    if kind == "payment":
        return access.provision_paid(db, **data)
    email = data.pop("email")
    users = access._existing(db, email)
    if len(users) != 1:
        billing._review()
    return billing.apply_cancellation(db, user_id=users[0], **data)


def run_verified_cycle(session_factory, jobs, *, dispatch=None, mail_limit=0):
    """Apply each verified job in its own transaction.

    A caller must retain and retry review/unavailable jobs after resolving their
    evidence. The existing receipt/entitlement ledger owns idempotency.
    Dispatch is an explicit test callback; the caller must mock the provider.
    No default sender, no automatic retry after uncertain delivery.
    """
    _guard_environment()
    if (not isinstance(jobs, (list, tuple)) or len(jobs) > MAX_JOBS
            or type(mail_limit) is not int or not 0 <= mail_limit <= MAX_MAIL
            or (mail_limit and not callable(dispatch))):
        raise ValueError("Invalid cycle bounds")
    with session_factory() as db:
        _guard_db(db)
    results = []
    for job in jobs:
        try:
            kind, data = _validate(job)
        except (ValueError, TypeError):
            results.append("review")
            continue
        try:
            with session_factory() as db:
                with db.begin():
                    _guard_db(db)
                    result = _apply(db, kind, data)
            results.append(result)
        except HTTPException as exc:
            results.append("review" if exc.status_code in {400, 403, 404, 409, 422} else "unavailable")
        except Exception:
            # Stop on unknown failures. Do not retry a possibly committed job
            # or send mail until an operator has inspected the durable ledger.
            results.append("unavailable")
            results.extend(["not_processed"] * (len(jobs) - len(results)))
            return {"jobs": results, "mail": []}
    mail = []
    if any(result == "unavailable" for result in results):
        return {"jobs": results, "mail": mail}
    for _ in range(mail_limit):
        try:
            result = dispatch(session_factory)
        except Exception:
            result = "uncertain"
        mail.append(result)
        if result not in {"sent", "obsolete"}:
            break
    return {"jobs": results, "mail": mail}
