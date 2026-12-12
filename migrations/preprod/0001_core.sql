-- Preproduction only: authentication, entitlements and quotas.
-- Based on current SQLAlchemy models and runtime DDL; not a production dump.
CREATE TABLE public.users (
 id SERIAL PRIMARY KEY, email VARCHAR(255) UNIQUE NOT NULL, full_name VARCHAR(255),
 hashed_password VARCHAR(255), created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP,
 password_reset_token TEXT, password_reset_expires TIMESTAMP,
 is_admin BOOLEAN NOT NULL DEFAULT FALSE, is_active BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE UNIQUE INDEX lgd_test_users_email_lower_idx ON public.users(lower(email));
CREATE TABLE public.ia_quota (
 id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES public.users(id) ON DELETE CASCADE,
 feature VARCHAR NOT NULL, plan VARCHAR, tokens_used INTEGER NOT NULL DEFAULT 0,
 credits INTEGER NOT NULL DEFAULT 0, reset_at TIMESTAMPTZ,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 CONSTRAINT uq_ia_quota_user_feature UNIQUE(user_id,feature)
);
CREATE INDEX lgd_test_ia_quota_feature_idx ON public.ia_quota(feature);
CREATE TABLE public.activation_tokens (
 id SERIAL PRIMARY KEY, email VARCHAR NOT NULL, token VARCHAR UNIQUE NOT NULL,
 access_type VARCHAR, plan VARCHAR, expires_at TIMESTAMP NOT NULL,
 used BOOLEAN NOT NULL DEFAULT FALSE, used_at TIMESTAMP, created_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX lgd_test_activation_email_idx ON public.activation_tokens(email);
CREATE TABLE public.pending_access (
 id SERIAL PRIMARY KEY, email TEXT UNIQUE NOT NULL, full_name TEXT,
 status TEXT NOT NULL DEFAULT 'trial_pending', access_type TEXT NOT NULL DEFAULT 'trial',
 plan TEXT, source_event TEXT, starts_at TIMESTAMP, ends_at TIMESTAMP, webhook_payload TEXT,
 created_at TIMESTAMP DEFAULT NOW(), updated_at TIMESTAMP DEFAULT NOW()
);
CREATE TABLE public.user_entitlements (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, override_plan VARCHAR(32) NOT NULL,
 starts_at TIMESTAMPTZ NOT NULL, ends_at TIMESTAMPTZ NOT NULL, note TEXT,
 created_by VARCHAR(255), created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_user_entitlements_user_id ON public.user_entitlements(user_id);
CREATE INDEX idx_user_entitlements_active ON public.user_entitlements(user_id,starts_at,ends_at);
CREATE TABLE public.user_plan_state (
 id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE,
 base_plan VARCHAR(32) NOT NULL DEFAULT 'essentiel', source VARCHAR(120),
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX idx_user_plan_state_user_id ON public.user_plan_state(user_id);
REVOKE ALL ON public.users,public.ia_quota,public.activation_tokens,public.pending_access,
 public.user_entitlements,public.user_plan_state FROM PUBLIC;
