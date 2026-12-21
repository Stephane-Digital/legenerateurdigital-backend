"""Transactional in-memory fixture journal. No connection to any external DB.

Cannot be pointed at a file, PostgreSQL, Render, or a business DB. Only
accepted fixture decisions and their proof-ID mappings are journaled.
No effect application, no production quota columns, no HTTP submission.
"""
import json
import sqlite3
import threading

from .contract import (FixtureVerifier, Scope, Rejected, canonical, decide,
                       need, result, semantic_key)

SCHEMA = """
CREATE TABLE shadow_decision (
    seq INTEGER PRIMARY KEY,
    semantic TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    facts TEXT NOT NULL,
    payment TEXT UNIQUE
);
CREATE TABLE shadow_evidence (
    source TEXT NOT NULL CHECK (source IN ('notice','authority')),
    evidence_id TEXT NOT NULL,
    semantic TEXT NOT NULL REFERENCES shadow_decision(semantic),
    digest TEXT NOT NULL,
    PRIMARY KEY (source,evidence_id)
);
"""


class ShadowJournal:
    """One synthetic scope per disposable journal; serialized transactions."""
    def __init__(self, scope, verifier):
        need(type(scope) is Scope and type(verifier) is FixtureVerifier, "fixture_scope")
        self._scope = scope
        self._verifier = verifier
        self._lock = threading.RLock()
        self._db = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(SCHEMA)

    def close(self):
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def snapshot(self):
        """Non-authoritative fixture-only snapshot, no secrets or payloads."""
        with self._lock:
            rows = self._db.execute("SELECT semantic,digest FROM shadow_decision ORDER BY seq").fetchall()
            evidence = self._db.execute("SELECT source,evidence_id,semantic,digest FROM shadow_evidence ORDER BY source,evidence_id").fetchall()
            return tuple(rows), tuple(evidence)

    def submit(self, notice, authority, *, as_of):
        try:
            facts, ids, digest = self._verifier.verify(self._scope, notice, authority, as_of)
        except Rejected as exc:
            return result("rejected", str(exc))
        semantic = semantic_key(facts)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for source, ident in zip(("notice", "authority"), ids):
                    row = self._db.execute(
                        "SELECT semantic,digest FROM shadow_evidence WHERE source=? AND evidence_id=?",
                        (source, ident)).fetchone()
                    if row is not None and row != (semantic, digest):
                        self._db.rollback()
                        return result("conflict", "evidence_id_reuse")
                old = self._db.execute("SELECT digest FROM shadow_decision WHERE semantic=?",
                                       (semantic,)).fetchone()
                if old is not None:
                    if old != (digest,):
                        self._db.rollback()
                        return result("conflict", "semantic_conflict")
                    outcome = result("duplicate", "already_journaled")
                else:
                    payment = facts.get("payment")
                    if payment is not None and self._db.execute(
                            "SELECT 1 FROM shadow_decision WHERE payment=?", (payment,)).fetchone():
                        self._db.rollback()
                        return result("conflict", "payment_reuse")
                    history = [json.loads(row[0]) for row in self._db.execute(
                        "SELECT facts FROM shadow_decision ORDER BY seq")]
                    outcome = decide(facts, history, as_of)
                    if outcome["status"] != "shadow":
                        self._db.rollback()
                        return outcome
                    self._db.execute(
                        "INSERT INTO shadow_decision(semantic,digest,facts,payment) VALUES (?,?,?,?)",
                        (semantic, digest, canonical(facts).decode("ascii"), payment))
                for source, ident in zip(("notice", "authority"), ids):
                    self._db.execute(
                        "INSERT INTO shadow_evidence(source,evidence_id,semantic,digest) VALUES (?,?,?,?) "
                        "ON CONFLICT(source,evidence_id) DO NOTHING", (source, ident, semantic, digest))
                self._db.commit()
                return outcome
            except Exception:
                # No result claiming a decision after a partial transaction.
                self._db.rollback()
                raise
