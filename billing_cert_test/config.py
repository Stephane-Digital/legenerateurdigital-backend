"""Explicit TEST configuration. No fallback to the LGD business runtime."""
from dataclasses import dataclass, field
import os
import ipaddress
import re
from types import MappingProxyType
from urllib.parse import urlsplit, unquote

SERVICE = "lgd-billing-certification-test"
BRANCH = "test/sb3-b9-2-capture"
REPO = "stephane-digital/legenerateurdigital-backend"
DB = "lgd_billing_certification_test"
ROLE = "lgd_billing_cert_test"
CI_DB = "lgd_billing_certification_ci"
CI_ROLE = "lgd_billing_cert_ci"
PRICE_CENTS = 100
EVENTS = MappingProxyType({
    "sale": "SALE_NEW",
    "payment": "SUBSCRIPTION_PAYMENT_SUCCESSFUL",
    "failure": "SUBSCRIPTION_PAYMENT_FAILED",
    "cancel": "SALE_CANCELED",
})
# Deny known production and historical LGD catalogue/step IDs independently
# of the new test price. Never import or mutate the business catalogue.
DENIED_PLANS = frozenset({
    3309682, 3309684, 3309687, 3259757, 3259756, 3259754, 3259742,
    3259741, 3259739, 3259736, 3114412, 3114411, 3114409, 2854412,
    2853479, 2853413,
})
DENIED_STEPS = frozenset({22927242, 23758836})
DENIED_FUNNELS = frozenset({6294704, 7200666})
BLOCK_PREFIXES = (
    "DATABASE_", "PG", "LGD_SIO_", "LGD_BILLING_", "LGD_PREPROD_",
    "OPENAI_", "RESEND_", "SYSTEMEIO_", "SYSTEME_", "STRIPE_", "PAYPAL_",
    "R2_", "AWS_", "S3_", "SUPABASE_", "TWILIO_", "SMTP_", "MAIL_",
    "SECRET_KEY", "JWT_", "ADMIN_API_KEY", "LGD_ADMIN_", "CLOUDFLARE_",
)
BLOCK_EXACT = frozenset({"BACKEND_URL", "FRONTEND_URL", "CORS_ORIGINS"})
B9_KEYS = frozenset({
    "LGD_B9_RUNTIME", "LGD_B9_MODE", "LGD_B9_DB_HOST", "LGD_B9_DB_URL",
    "LGD_B9_SCOPE", "LGD_B9_RUN_ID", "LGD_B9_FUNNEL_ID",
    "LGD_B9_STEP_ID", "LGD_B9_PLAN_ID", "LGD_B9_CONTACT_ID",
    "LGD_B9_TEST_EMAIL", "LGD_B9_IDENTITY_SECRET",
    *("LGD_B9_SECRET_" + k.upper() for k in EVENTS),
    *("LGD_B9_HOOK_" + k.upper() for k in EVENTS),
})
ID_MAX = 2**63 - 1
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
SECRET_RE = re.compile(r"[A-Za-z0-9_-]{48,256}\Z")


def ci_server_address(value):
    """Docker published ports reach a private bridge IP, not server loopback.
    The client host is still pinned to 127.0.0.1 in load_config; never allow a
    public address or a non-IPv4 server in this disposable CI profile.
    """
    try:
        addr = ipaddress.IPv4Address(value)
        return addr.is_loopback or any(addr in ipaddress.IPv4Network(net) for net in
                                       ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    except (ValueError, TypeError):
        return False


class Rejected(RuntimeError):
    """Fixed diagnostic only; never include environment values."""


def need(ok):
    if not ok:
        raise Rejected("Billing certification TEST configuration rejected.")


def ident(env, key):
    value = env.get(key, "")
    need(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value) is not None)
    value = int(value)
    need(value <= ID_MAX)
    return value


@dataclass(frozen=True)
class Scope:
    run_id: str
    funnel_id: int
    step_id: int
    plan_id: int
    contact_id: int
    email: str = field(repr=False)
    identity_secret: bytes = field(repr=False)
    secrets: object = field(repr=False)
    hooks: object = field(repr=False)


@dataclass(frozen=True)
class Config:
    host: str
    database: str
    role: str
    password: str = field(repr=False)
    mode: str = "off"
    scope: Scope | None = field(default=None, repr=False)
    ci: bool = False


def load_config(env=None, *, ci=False):
    """CI is callable only by the disposable test harness, never the entrypoint."""
    e = os.environ if env is None else env
    need(e.get("LGD_B9_RUNTIME") == "billing-cert-capture-v1")
    need(not any(v and (k in BLOCK_EXACT or k.startswith(BLOCK_PREFIXES))
                 for k, v in e.items()))
    need(not any(k.startswith("LGD_B9_") and k not in B9_KEYS for k in e))
    if ci:
        need(e.get("APP_ENV") == "test" and not any(
            v and k.startswith("RENDER_") for k, v in e.items()))
        db, role = CI_DB, CI_ROLE
        host = e.get("LGD_B9_DB_HOST")
        need(host == "127.0.0.1")
    else:
        need(e.get("APP_ENV") == "preproduction"
             and e.get("RENDER_SERVICE_NAME") == SERVICE
             and e.get("RENDER_GIT_BRANCH") == BRANCH
             and e.get("RENDER_GIT_REPO_SLUG", "").lower() == REPO)
        db, role = DB, ROLE
        host = e.get("LGD_B9_DB_HOST", "")
        # Only a pinned Render private PostgreSQL hostname, never a public URI.
        need(re.fullmatch(r"dpg-[a-z0-9]{8,64}-a", host) is not None)
    try:
        url = urlsplit(e.get("LGD_B9_DB_URL", ""))
        password = unquote(url.password or "")
        need(url.scheme == "postgresql" and url.hostname == host
             and url.port in (None, 5432) and url.username == role
             and url.path == "/" + db and not url.query and not url.fragment
             and len(password) >= 24 and not any(ord(c) < 33 or ord(c) == 127 for c in password))
    except (ValueError, TypeError):
        raise Rejected("Billing certification TEST database configuration rejected.") from None
    mode = e.get("LGD_B9_MODE", "off")
    need(mode in ("off", "capture"))
    if mode == "off":
        return Config(host, db, role, password, mode, ci=ci)

    # Operational assertion only: this does NOT prove SIO's account linkage.
    need(e.get("LGD_B9_SCOPE") == "isolated-sio-stripe-test")
    run_id = e.get("LGD_B9_RUN_ID", "")
    need(re.fullmatch(r"[a-f0-9]{32}", run_id) is not None)
    funnel, step, plan, contact = (ident(e, "LGD_B9_" + key + "_ID")
                                   for key in ("FUNNEL", "STEP", "PLAN", "CONTACT"))
    need(funnel not in DENIED_FUNNELS and step not in DENIED_STEPS and plan not in DENIED_PLANS)
    email = e.get("LGD_B9_TEST_EMAIL", "")
    # Dedicated identity, never an existing ordinary customer. The exact
    # address and contact ID must be provisioned in the isolated SIO account.
    need(re.fullmatch(r"lgd-b9-" + run_id[:12] +
                      r"@[a-z0-9](?:[a-z0-9.-]{0,180}[a-z0-9])?\.[a-z]{2,24}", email) is not None)
    secret_strings = {k: e.get("LGD_B9_SECRET_" + k.upper(), "") for k in EVENTS}
    identity = e.get("LGD_B9_IDENTITY_SECRET", "")
    values = [*secret_strings.values(), identity]
    need(all(SECRET_RE.fullmatch(v) is not None for v in values) and len(set(values)) == 5)
    hooks = {k: e.get("LGD_B9_HOOK_" + k.upper(), "") for k in EVENTS}
    need(all(TOKEN_RE.fullmatch(v) is not None for v in hooks.values())
         and len(set(hooks.values())) == 4)
    scope = Scope(run_id, funnel, step, plan, contact, email, identity.encode(),
                  MappingProxyType({k: v.encode() for k, v in secret_strings.items()}),
                  MappingProxyType(hooks))
    return Config(host, db, role, password, mode, scope, ci)
