-- A.8 internal-only preparation. Apply to isolated PostgreSQL after A.7.
BEGIN;
CREATE TABLE public.trial_shield_sms_attempts (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    activation_key TEXT NOT NULL CHECK (activation_key ~ '^[0-9a-f]{64}$'),
    phone_key TEXT NOT NULL CHECK (phone_key ~ '^[0-9a-f]{64}$'),
    ip_key TEXT NOT NULL CHECK (ip_key ~ '^[0-9a-f]{64}$'),
    verification_sid TEXT UNIQUE CHECK (verification_sid ~ '^VE[0-9a-fA-F]{32}$'),
    status TEXT NOT NULL DEFAULT 'reserved' CHECK (status IN ('reserved','pending','checking','approved','consumed')),
    check_count SMALLINT NOT NULL DEFAULT 0 CHECK (check_count BETWEEN 0 AND 5),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at TIMESTAMPTZ,
    approved_at TIMESTAMPTZ,
    CHECK ((status='reserved' AND verification_sid IS NULL AND expires_at IS NULL)
        OR (status<>'reserved' AND verification_sid IS NOT NULL AND expires_at IS NOT NULL)),
    CHECK ((status IN ('approved','consumed')) = (approved_at IS NOT NULL))
);
CREATE INDEX trial_shield_sms_created_idx ON public.trial_shield_sms_attempts(created_at DESC);
CREATE INDEX trial_shield_sms_phone_idx ON public.trial_shield_sms_attempts(phone_key,created_at DESC);
CREATE INDEX trial_shield_sms_activation_idx ON public.trial_shield_sms_attempts(activation_key,created_at DESC);
CREATE INDEX trial_shield_sms_ip_idx ON public.trial_shield_sms_attempts(ip_key,created_at DESC);

CREATE TABLE public.trial_shield_phone_grants (
    phone_key TEXT PRIMARY KEY CHECK (phone_key ~ '^[0-9a-f]{64}$'),
    activation_key TEXT NOT NULL UNIQUE CHECK (activation_key ~ '^[0-9a-f]{64}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX trial_shield_phone_grants_created_idx ON public.trial_shield_phone_grants(created_at);
REVOKE ALL ON public.trial_shield_sms_attempts, public.trial_shield_phone_grants FROM PUBLIC;
COMMIT;
