# FINAL PROD.1 — Release candidate (NOT approved to deploy)

Base backend PROD: dca585a928aa4c92ba96a50dfccb28db6b667f97.
Base frontend main: 19afba704f57eb0e35db9541f5cf5bd8118656ef (Vercel Live SHA to attest).
Candidate branches: release/final-prod-1 in both repositories. No deployment, no PR, no production push, no external service calls.

## Selection

Backend early approved TEST ancestry 23bc5d5bf5ed155d07691f63e7bbb70271b13875:
- main.py
- migrations/sql/2026_12_11_trial_shield.sql
- migrations/sql/2026_12_11_trial_shield_a4.sql
- migrations/sql/2026_12_11_trial_shield_a6.sql
- migrations/sql/2026_12_11_trial_shield_a7.sql
- migrations/sql/2026_12_11_trial_shield_a8.sql
- routes/admin_trial_shield.py
- routes/ai_carrousel.py
- routes/ai_text_routes.py
- routes/auth.py
- routes/auth_activation.py
- routes/coach_ia.py
- routes/email_campaigns.py
- routes/lead_engine_ai.py
- routes/social_ai_live.py
- routes/systemeio_webhook.py
- services/activation_policy.py
- services/ai_generation_access.py
- services/data/disposable_email_domains.LICENSE.txt
- services/data/disposable_email_domains.txt
- services/data/trial_email_allowlist.txt
- services/pending_access_service.py
- services/trial_decision_service.py
- services/trial_email_service.py
- services/trial_ip_service.py
- services/trial_phone_service.py
- services/trial_risk_engine.py
- services/trial_shield_service.py
- services/turnstile_service.py
- services/twilio_verify_service.py
- tests/test_activation_policy.py
- tests/test_activation_transaction.py
- tests/test_admin_trial_shield.py
- tests/test_trial_decision_service.py
- tests/test_trial_generation_access.py
- tests/test_trial_replay.py
- tests/test_trial_risk_engine.py
- tests/test_trial_shield.py
- tests/test_trial_shield_a4.py
- tests/test_trial_shield_a5.py
- tests/test_trial_sms.py

Backend latest tested ancestry 9c05b74feebaf9e0f4cfda7c2c0c2e229ed4ae30:
- routes/ai_quota.py
- services/ai_quota_service.py
- routes/content_history.py
- services/coach_profile_service.py
- services/business_document_extraction.py
- tests/test_quota_b1_bis.py

Frontend early TEST ancestry 97119462d0c6c7b092eaa6926fa574608b0e25f9:
- app/auth/activate/TrialTurnstile.tsx
- app/auth/activate/page.tsx
- app/dashboard/admin/ia-quotas/page.tsx
- app/dashboard/admin/trial-shield/page.tsx
- app/dashboard/components/LGDQuotaMonitor.tsx
- app/lib/api_carrousel.ts
- next.config.js

Frontend adaptation: dashboard quota display uses reported API limits and balances, never infers an allowance or plan; canceled/expired available capacity zero. Branch-specific vercel.json prevents automatic deployments from this candidate branch.

## Invariants and exclusions

Production source tree retained for all other blobs. Both legacy webhook routers mounted; the existing subscription service, tracking, paid catalog, R2 business_assets route/storage, models, existing schema and Dockerfile remain intact. Historical paid sale/cancel paths remain in code; earlier trial guard blocks repeat trials, activation uses token verification with mandatory password. No TEST bridge, fake-account middleware, preprod V4 endpoints, signed capture fixture, experimental 1 EUR catalog, commercial quarantine, workflow/deploy hooks or new commercial runtime. V4 TEST-only screens not copied. No changes to quota plan constants; do not infer entitlements from hardcoded frontend numbers. Five additive Trial Shield SQL files are present but not executed; review and run on disposable DB first. New risk/Turnstile/SMS modes stay OFF unless expressly enabled. No real credentials contained in this release.

## NO-GO / certification

Prior TEST certifications apply to their own SHA, not this composition. Historical webhook ingress accepts unsigned notifications and still has heuristic commercial inference; preserving this path is not a security attestation. Native Systeme.io signature end-to-end remains unproven; no guarantee of production rights against arbitrary historical events. Do not deploy until the actual historical commercial ingress is verified and hardened with authenticated exact-catalog proof, or a separately approved safe migration plan is certified. Never send live mutation requests to validate. No data migration has been performed. The frontend/backend activation contract changes together: cached old frontend can fail against new backend, so coordinated cutover is mandatory. Confirm existing trial history and pending access, admin overrides, and active paid/cancel pathways against disposable copied schema with synthetic rows.

FINAL PROD.1 LOCAL: exact commits, Docker build backend, npm ci/build frontend, all selected backend tests, PostgreSQL 18 disposable with base schema and trial migrations, cross-account isolation and preserved 21 protected tables, paid sale/cancel and trial activation/replay/expiry (including legitimate historical tokens), unchanged quota limits and measured usage, R2 mock/private TEST and profile/history continuity, no AI/provider/production calls. No fabricated test totals. Require Vercel actual Live SHA and Render actual live SHA before staging/risk review. If any test fails stop.

Rollback: capture actual deployed SHAs and backup prior to rollout. Keep additive migrations in place on code rollback (do not delete Business data). Revert both code deployments to attested prior SHAs via explicitly authorized action; never force push production and never restore stale balances or historical Business state over new data. No deployment authorized by this document.
