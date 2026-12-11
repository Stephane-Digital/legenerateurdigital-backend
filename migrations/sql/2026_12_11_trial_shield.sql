-- TER.4.2 A.3 — apply manually to an isolated PostgreSQL database first.
-- No changes to users, quotas, activation tokens or Business tables.
BEGIN;

CREATE TABLE public.trial_shield_attempts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    activation_key TEXT NOT NULL UNIQUE CHECK (activation_key ~ '^[0-9a-f]{64}$'),
    email_key TEXT NOT NULL CHECK (email_key ~ '^[0-9a-f]{64}$'),
    ip_key TEXT CHECK (ip_key ~ '^[0-9a-f]{64}$'),
    browser_key TEXT CHECK (browser_key ~ '^[0-9a-f]{64}$'),
    phone_key TEXT CHECK (phone_key ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX trial_shield_attempts_email_time_idx
    ON public.trial_shield_attempts (email_key, created_at DESC);
CREATE INDEX trial_shield_attempts_ip_time_idx
    ON public.trial_shield_attempts (ip_key, created_at DESC) WHERE ip_key IS NOT NULL;
CREATE INDEX trial_shield_attempts_browser_time_idx
    ON public.trial_shield_attempts (browser_key, created_at DESC) WHERE browser_key IS NOT NULL;
CREATE INDEX trial_shield_attempts_phone_time_idx
    ON public.trial_shield_attempts (phone_key, created_at DESC) WHERE phone_key IS NOT NULL;
CREATE INDEX trial_shield_attempts_created_idx ON public.trial_shield_attempts (created_at);

CREATE TABLE public.trial_shield_decisions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    attempt_id BIGINT NOT NULL UNIQUE REFERENCES public.trial_shield_attempts(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK (mode IN ('observe', 'enforce')),
    decision TEXT NOT NULL CHECK (decision IN ('observed', 'allow', 'review', 'deny')),
    prior_email_activations BIGINT NOT NULL DEFAULT 0 CHECK (prior_email_activations >= 0),
    risk_score SMALLINT CHECK (risk_score BETWEEN 0 AND 100),
    reason_codes JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(reason_codes) = 'array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((mode = 'observe' AND decision = 'observed') OR
           (mode = 'enforce' AND decision IN ('allow', 'review', 'deny')))
);

-- Reserved for A.7. No runtime override reader or writer in A.3.
CREATE TABLE public.trial_shield_overrides (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    attempt_id BIGINT NOT NULL REFERENCES public.trial_shield_attempts(id) ON DELETE CASCADE,
    admin_user_id BIGINT NOT NULL CHECK (admin_user_id > 0),
    decision TEXT NOT NULL CHECK (decision IN ('allow', 'deny')),
    reason_code TEXT NOT NULL CHECK (reason_code IN ('legitimate_user', 'confirmed_abuse', 'other_review')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    CHECK (expires_at > created_at),
    CHECK (revoked_at IS NULL OR revoked_at >= created_at)
);
CREATE INDEX trial_shield_overrides_attempt_idx
    ON public.trial_shield_overrides (attempt_id, expires_at DESC);

REVOKE ALL ON public.trial_shield_attempts, public.trial_shield_decisions,
    public.trial_shield_overrides FROM PUBLIC;
COMMIT;
