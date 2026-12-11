# LGD Trial Shield — TER.4.2 A.3

## Deployment contract

- Default LGD_TRIAL_SHIELD_MODE=off. Only the exact value observe enables A.3.
- Set LGD_TRIAL_SHIELD_HMAC_SECRET to a dedicated random secret (at least 32 bytes); do not reuse JWT or webhook secrets. Keep it server-side. No default secret.
- Apply migrations/sql/2026_12_11_trial_shield.sql manually to an isolated PostgreSQL database first. It is intentionally not an automatic migration or a startup hook. Run once; a repeated execution fails and rolls back rather than silently accepting a mismatched schema.
- The runtime DB role must have access to the new tables and identity sequences. If the migration role is different, grant only the needed permissions (SELECT/INSERT on attempts and decisions, sequence USAGE); no public access. Existing database permissions are not changed.
- No production migration, activation or new provider credentials are part of this phase.

## Data flow

Only a validated new trial reaches observe_trial_activation, before account creation. Paid subscriptions, invalid links, existing users and login are outside the observation path. The observation uses a nested transaction and remains part of the outer activation transaction. It persists only if activation commits. A duplicate activation observation is a no-op. A missing table/secret or database observation failure does not intentionally block enrollment; fatal connection failures remain subject to normal activation rollback.

Only HMAC pseudonyms of normalized email and internal activation ID are stored, not raw email, IP, browser, phone, password or bearer token. No cookie, IP collection or scoring yet. A transaction-scoped advisory lock serializes observations for the same email key. It is not a rate limiter. No automatic deny/review, no administrative override execution.

## Retention and next phases

The 30-day count window is not a deletion policy. A scheduled or manually supervised purge of Trial Shield records older than the approved retention period must be implemented and tested before production observation; foreign keys cascade only within the new Trial Shield tables. Pseudonyms remain personal data; rotation changes correlation and requires an explicit migration/retention decision. Review privacy notice and access controls before enabling observation.

A.4 adds trusted IP extraction and server-side Turnstile verification; A.5 disposable email checks; A.6 score/decision logic and atomic rate limits across trusted signals; A.7 admin access and override management; A.8 optional SMS. No extra paid service is required by A.3.

## Tests

python -m unittest discover -s tests -p test_trial_shield.py

These tests use mocked persistence. Real PostgreSQL schema, rollback, concurrent activation and retention tests are mandatory before rollout. Frontend and production branches remain unchanged.
