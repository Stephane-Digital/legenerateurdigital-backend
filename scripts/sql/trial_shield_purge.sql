-- Manual maintenance only after retention policy approval; test on isolated DB.
-- Deletes only Trial Shield data. Attempts cascade to decisions/overrides.
-- 30 days is a proposed policy, not an already approved production setting.
BEGIN;
DELETE FROM public.trial_shield_turnstile_receipts
WHERE created_at < CURRENT_TIMESTAMP - INTERVAL '24 hours';
DELETE FROM public.trial_shield_attempts
WHERE created_at < CURRENT_TIMESTAMP - INTERVAL '30 days';
-- A.6 ledger; apply A.6 migration before running this maintenance script.
DELETE FROM public.trial_shield_checks
WHERE created_at < CURRENT_TIMESTAMP - INTERVAL '30 days';
COMMIT;
