# TER.4.2 A.9.1 — Preproduction gate

Production heads at audit: backend dca585a928aa4c92ba96a50dfccb28db6b667f97; frontend 19afba704f57eb0e35db9541f5cf5bd8118656ef. Test frontend 97119462d0c6c7b092eaa6926fa574608b0e25f9. No production changes.

CI: branch-only standard runner, ephemeral PostgreSQL 18, no repository secrets, fake config only. Unit suite and six SQL/route integration scenarios; fixture schema deliberately minimal, not a clone of production. Direct route invocation and mocked Siteverify are not end-to-end HTTP/provider tests. No real OpenAI, Resend, Twilio, Systeme.io or production database. Manual fallback: on Windows use a disposable local PostgreSQL 18/Docker environment and run same workflow commands with its fake credentials. Script refuses non-local/nonempty DB. CI results must be read before claiming passes.

Release blockers:
- routes/systemeio_webhook.py checks HMAC only if BOTH signature and secret are present. routes/systeme_webhooks.py /events lacks signature verification. Audit actual Systeme.io signed webhook support and automation delivery before changing contract; do not send fabricated events to production. Need event deduplication, trusted event type/plan, cancellation before activation and replay-safe quotas.
- Render ingress/IP trust not validated. Keep IP off. Preview backend target not verified; no production credentials in Preview. Need isolated backend, fresh DB, test-only widget and explicit no-prod CORS/settings, test admin, no real provider keys except dedicated test Turnstile. Validate external URLs are staging-only.
- Real database schema compatibility, application startup and HTTP endpoints, quota boundary and data preservation across modules remain gates. Test expiration, paid upgrade/cancel, existing accounts, desktop/mobile, concurrent requests, admin authorization and revocation, provider failure.
- Existing historical trials not backfilled. Perimeter rate limits, secure expired-link recovery, approved retention/purge and privacy notice still required before enforce. SMS stays off and internal only. Browser cookie not implemented; do not claim device identification.
- No merge, Render creation, or production migration authorized by A.9.1. No paid resources. 
