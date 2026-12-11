-- Apply after A.3 and A.4, isolated database only. No account data modified.
BEGIN;
CREATE TABLE public.trial_shield_checks (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    activation_key TEXT NOT NULL CHECK (activation_key ~ '^[0-9a-f]{64}$'),
    mailbox_key TEXT NOT NULL CHECK (mailbox_key ~ '^[0-9a-f]{64}$'),
    ip_key TEXT CHECK (ip_key ~ '^[0-9a-f]{64}$'),
    email_signal TEXT NOT NULL CHECK (email_signal IN
        ('disposable_email_domain','email_domain_allowlisted','email_domain_not_listed',
         'email_domain_check_unavailable','email_domain_invalid')),
    mode TEXT NOT NULL CHECK (mode IN ('observe','enforce')),
    policy_version TEXT NOT NULL,
    risk_score SMALLINT NOT NULL CHECK (risk_score BETWEEN 0 AND 100),
    recommended_decision TEXT NOT NULL CHECK (recommended_decision IN ('allow','review','deny','rate_limited')),
    applied_decision TEXT NOT NULL CHECK (applied_decision IN ('allow','review','deny')),
    reason_codes JSONB NOT NULL CHECK (jsonb_typeof(reason_codes) = 'array'),
    prior_mailbox_grants BIGINT NOT NULL CHECK (prior_mailbox_grants >= 0),
    mailbox_attempts_10m BIGINT NOT NULL CHECK (mailbox_attempts_10m >= 0),
    ip_attempts_10m BIGINT CHECK (ip_attempts_10m >= 0),
    ip_attempts_24h BIGINT CHECK (ip_attempts_24h >= 0),
    ip_grants_24h BIGINT CHECK (ip_grants_24h >= 0),
    ip_grants_7d BIGINT CHECK (ip_grants_7d >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK ((mode = 'observe' AND applied_decision = 'allow') OR
           (mode = 'enforce' AND applied_decision = recommended_decision))
);
CREATE INDEX trial_shield_checks_mailbox_time_idx ON public.trial_shield_checks(mailbox_key, created_at DESC);
CREATE INDEX trial_shield_checks_ip_time_idx ON public.trial_shield_checks(ip_key, created_at DESC) WHERE ip_key IS NOT NULL;
CREATE INDEX trial_shield_checks_activation_time_idx ON public.trial_shield_checks(activation_key, id DESC);
CREATE INDEX trial_shield_checks_created_idx ON public.trial_shield_checks(created_at);
-- Prevent a duplicate committed grant for a single activation.
CREATE UNIQUE INDEX trial_shield_checks_grant_once_idx ON public.trial_shield_checks(activation_key) WHERE applied_decision = 'allow';
REVOKE ALL ON public.trial_shield_checks FROM PUBLIC;
COMMIT;
