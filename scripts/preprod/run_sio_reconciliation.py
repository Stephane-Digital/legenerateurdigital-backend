"""Operator-only reconciliation command; stdin JSON; no secrets or email printed.

Use only on an explicitly configured isolated backend until release approval.
No remote period inference. A trusted operator must verify source records first.
"""
import json
import sys
from pathlib import Path
from datetime import datetime

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from database import SessionLocal
from services import systemeio_access_service as access
from services import systemeio_billing_service as billing
from services.activation_outbox_service import dispatch_one


def dt(value):
    return datetime.fromisoformat(value.replace("Z","+00:00"))


def main():
    job=json.load(sys.stdin)
    action=job["action"]
    if action=="dispatch_one":
        return dispatch_one(SessionLocal)
    with SessionLocal() as db:
        if action=="trial":
            result=access.provision_trial(db,event_id=int(job["event_id"]),email=job["email"],
                verified_optin_at=dt(job["verified_optin_at"]),reconciliation_ref=job["reconciliation_ref"])
        elif action=="payment":
            result=access.provision_paid(db,event_id=int(job["event_id"]),email=job["email"],
                period_start=dt(job["period_start"]),period_end=dt(job["period_end"]),
                reconciliation_ref=job["reconciliation_ref"])
        elif action=="cancel":
            result=billing.apply_cancellation(db,event_id=int(job["event_id"]),user_id=int(job["user_id"]),
                effective_at=dt(job["effective_at"]),reconciliation_ref=job["reconciliation_ref"])
        elif action=="recover":
            result=access.recover_link(db,email=job["email"])
        else:
            raise ValueError("Unknown reconciliation action")
        db.commit()
        return result


if __name__=="__main__":
    try:
        print(json.dumps({"status":main()}))
    except Exception as exc:
        # Never output payloads, database errors, emails, tokens or secrets.
        print(json.dumps({"status":"review_or_error","error_type":type(exc).__name__}))
        sys.exit(1)
