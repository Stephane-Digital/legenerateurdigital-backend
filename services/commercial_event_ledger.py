"""Receipt and commercial binding, in the caller's PostgreSQL transaction."""
from sqlalchemy import text
from fastapi import HTTPException

def lock_subject(db, email):
    # Also acquired before consuming activation tokens. Consistent lock order.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
               {"key": "lgd:commercial:subject:" + str(email).strip().lower()})

def claim(db, command):
    row = db.execute(text("""
        INSERT INTO lgd_commercial_receipts(event_key,fingerprint,subject_key,business_key,kind,occurred_at)
        VALUES (:event,:fingerprint,:subject,:business,:kind,:occurred)
        ON CONFLICT(event_key) DO NOTHING RETURNING event_key
    """), {"event":command.event_key,"fingerprint":command.fingerprint,
            "subject":command.subject_key,"business":command.business_key,
            "kind":command.kind,"occurred":command.occurred_at}).scalar_one_or_none()
    if row is not None:
        return True
    previous = db.execute(text("SELECT fingerprint FROM lgd_commercial_receipts WHERE event_key=:event"),
                          {"event":command.event_key}).scalar_one()
    if previous != command.fingerprint:
        raise HTTPException(409, detail="Identité commerciale contradictoire.")
    return False

def binding(db, command):
    return db.execute(text("""
        SELECT business_key, plan, state, occurred_at
        FROM lgd_commercial_bindings WHERE subject_key=:subject FOR UPDATE
    """), {"subject": command.subject_key}).mappings().one_or_none()

def prior_cancel(db, command):
    return db.execute(text("""
        SELECT EXISTS(SELECT 1 FROM lgd_commercial_receipts
          WHERE business_key=:business AND kind='cancel')
    """), {"business":command.business_key}).scalar_one()

def record_binding(db, command, state):
    db.execute(text("""
        INSERT INTO lgd_commercial_bindings(subject_key,business_key,plan,state,occurred_at)
        VALUES (:subject,:business,:plan,:state,:occurred)
        ON CONFLICT(subject_key) DO UPDATE SET business_key=EXCLUDED.business_key,
          plan=EXCLUDED.plan,state=EXCLUDED.state,occurred_at=EXCLUDED.occurred_at
    """), {"subject":command.subject_key,"business":command.business_key,
            "plan":command.plan,"state":state,"occurred":command.occurred_at})

def finish(db, command, disposition):
    db.execute(text("UPDATE lgd_commercial_receipts SET disposition=:status WHERE event_key=:event"),
               {"status":disposition,"event":command.event_key})
