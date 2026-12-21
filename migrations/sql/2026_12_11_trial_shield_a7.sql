-- Apply after A.6 on isolated database only.
BEGIN;
CREATE TABLE public.trial_shield_review_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    check_id BIGINT NOT NULL REFERENCES public.trial_shield_checks(id) ON DELETE CASCADE,
    admin_user_id BIGINT NOT NULL CHECK (admin_user_id > 0),
    action TEXT NOT NULL CHECK (action IN ('allow','deny','revoke')),
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at TIMESTAMPTZ,
    CHECK ((action='allow' AND reason='legitimate_user' AND expires_at IS NOT NULL AND expires_at > created_at)
        OR (action='deny' AND reason='confirmed_abuse' AND expires_at IS NULL)
        OR (action='revoke' AND reason='administrative_correction' AND expires_at IS NULL))
);
CREATE INDEX trial_shield_review_events_check_idx ON public.trial_shield_review_events(check_id,id DESC);
ALTER TABLE public.trial_shield_checks ADD COLUMN review_event_id BIGINT
    REFERENCES public.trial_shield_review_events(id) ON DELETE SET NULL;
REVOKE ALL ON public.trial_shield_review_events FROM PUBLIC;
COMMIT;
