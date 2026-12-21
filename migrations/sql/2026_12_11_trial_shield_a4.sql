-- Apply only after 2026_12_11_trial_shield.sql, on isolated PostgreSQL first.
BEGIN;
ALTER TABLE public.trial_shield_decisions
    ADD COLUMN prior_ip_activations_24h BIGINT CHECK (prior_ip_activations_24h >= 0),
    ADD COLUMN prior_ip_activations_7d BIGINT CHECK (prior_ip_activations_7d >= 0),
    ADD CONSTRAINT trial_shield_ip_counts_order CHECK
        ((prior_ip_activations_24h IS NULL AND prior_ip_activations_7d IS NULL) OR
         (prior_ip_activations_24h IS NOT NULL AND prior_ip_activations_7d IS NOT NULL
          AND prior_ip_activations_7d >= prior_ip_activations_24h));
CREATE TABLE public.trial_shield_turnstile_receipts (
    token_key TEXT PRIMARY KEY CHECK (token_key ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX trial_shield_turnstile_receipts_created_idx
    ON public.trial_shield_turnstile_receipts (created_at);
REVOKE ALL ON public.trial_shield_turnstile_receipts FROM PUBLIC;
COMMIT;
