"""FINAL PROD.3: opt-in, no-side-effects native SIO delivery observer, TEST only.

Receives provider-signed bodies; never calls DB, storage, billing, AI, email,
or a provider. Nothing from the body or request identifiers is logged/stored.
A 200 with captured=true means signature + configured scope + basic shape
matched; it does not mean payment settled or LGD rights granted.
"""
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request

BRANCH = "test/final-prod-3-native-capture"
SERVICE = "lgd-trial-shield-backend-test"
HOST = SERVICE + ".onrender.com"
BASE = "/webhooks/systemeio/proof-test/"
EVENTS = {"trial": "CONTACT_OPT_IN", "sale": "SALE_NEW",
          "payment": "SUBSCRIPTION_PAYMENT_SUCCESSFUL", "cancel": "SALE_CANCELED"}
MAX_BODY = 262144
PREFIX = "LGD_PREPROD_NATIVE_CAPTURE_"
FORBIDDEN_PLANS = {3309682, 3309684, 3309687}
FORBIDDEN_STEPS = {22927242, 23758836}
ID_MAX = 2**63-1


@dataclass(frozen=True)
class Scope:
    secrets: tuple[tuple[str, bytes], ...] = field(repr=False)
    trial_path: tuple[str, str] | None = None
    funnel: int | None = None
    step: int | None = None
    price: int | None = None
    contact: int | None = None

    @property
    def kinds(self):
        return frozenset(k for k, _ in self.secrets)


def _path(url):
    try:
        p = urlsplit(url)
        if (p.scheme != "https" or p.hostname != "legenerateurdigital.systeme.io"
                or p.username or p.password or p.port is not None or p.fragment):
            return None
        return p.hostname, p.path.rstrip("/") or "/"
    except (ValueError, TypeError):
        return None


def _positive(v):
    return type(v) is int and 0 < v <= ID_MAX


def _configured_id(env, key):
    value = env.get(PREFIX+key, "")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or not _positive(int(value)):
        raise ValueError("Invalid TEST scope")
    return int(value)


def configure(env):
    mode = env.get(PREFIX+"MODE", "off")
    if mode == "off":
        return None
    if mode != "capture-v1" or (env.get("APP_ENV"), env.get("RENDER_SERVICE_NAME"),
                               env.get("RENDER_GIT_BRANCH"),
                               env.get("RENDER_GIT_REPO_SLUG", "").lower()) != (
                                   "preproduction", SERVICE, BRANCH,
                                   "stephane-digital/legenerateurdigital-backend"):
        raise ValueError("Wrong TEST runtime")
    allowed = {"MODE", "TRIAL_URL", "FUNNEL_ID", "STEP_ID", "PRICE_ID", "CONTACT_ID",
               *("SECRET_"+k.upper() for k in EVENTS)}
    if any(v and k.startswith(PREFIX) and k[len(PREFIX):] not in allowed for k,v in env.items()):
        raise ValueError("Unknown capture variable")
    secret_pairs = [(k, env.get(PREFIX+"SECRET_"+k.upper(), "")) for k in EVENTS]
    present = [(k, v) for k,v in secret_pairs if v]
    if not present or any(not re.fullmatch(r"[A-Za-z0-9_-]{48,256}", v) for _,v in present):
        raise ValueError("Independent TEST secrets required")
    values = [v for _,v in present]
    other = {v for k,v in env.items() if not k.startswith(PREFIX) and v}
    if len(set(values)) != len(values) or set(values)&other:
        raise ValueError("Secret reuse refused")
    kinds = {k for k,_ in present}
    tpath=None
    if "trial" in kinds:
        turl=env.get(PREFIX+"TRIAL_URL","")
        tpath=_path(turl)
        if not tpath or tpath[1] in ("/","/lgd","/trial","/desabonnement-lgd","/affiliation-lgd") or urlsplit(turl).query:
            raise ValueError("Distinct TEST opt-in URL required")
    elif env.get(PREFIX+"TRIAL_URL"):
        raise ValueError("Unused TEST opt-in URL")
    commercial={"sale","payment","cancel"}
    f=s=p=c=None
    if kinds & commercial:
        if not commercial <= kinds:
            raise ValueError("Sale/payment/cancel secrets must be configured together")
        f,s,p,c=(_configured_id(env,k) for k in ("FUNNEL_ID","STEP_ID","PRICE_ID","CONTACT_ID"))
        if f==6294704 or s in FORBIDDEN_STEPS or p in FORBIDDEN_PLANS:
            raise ValueError("PROD catalogue refused")
    elif any(env.get(PREFIX+k) for k in ("FUNNEL_ID","STEP_ID","PRICE_ID","CONTACT_ID")):
        raise ValueError("Unused commercial scope")
    return Scope(tuple((k,v.encode("ascii")) for k,v in present),tpath,f,s,p,c)


def _pairs(pairs):
    out={}
    for k,v in pairs:
        if k in out:
            raise ValueError("Duplicate key")
        out[k]=v
    return out


def _no_constant(_):
    raise ValueError("Non-finite JSON")


def _header(headers, name):
    # Reject duplicate security-sensitive headers instead of choosing one.
    values=headers.getlist(name)
    if len(values)!=1:
        raise HTTPException(401, "Native signature refused")
    return values[0]


def permitted(scope, method, path, host, query, origin):
    # Only the exact POST paths may bypass the existing browser access key.
    # This is NOT a general unauthenticated route prefix.
    return (scope is not None and method=="POST"
            and path in {BASE+k for k in scope.kinds}
            and host==HOST and not query and not origin)


def _obj(v):
    if type(v) is not dict:
        raise ValueError("Malformed event")
    return v


def _id(v):
    if not _positive(v):
        raise ValueError("Malformed identifier")
    return v


def _time(v):
    if not isinstance(v,str) or len(v)>64:
        raise ValueError("Malformed timestamp")
    parsed=datetime.fromisoformat(v.replace("Z","+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Missing timezone")
    return parsed


def _email(v):
    if not isinstance(v,str) or len(v)>254 or v.count("@")!=1 or any(c.isspace() or ord(c)<32 for c in v):
        raise ValueError("Malformed email")
    if not all(v.split("@")):
        raise ValueError("Malformed email")


def _terms(plan, scope):
    if plan.get("id") != scope.price:
        return False
    r=_obj(plan.get("recurringOptions"))
    if not (_id(plan["id"])==scope.price and type(plan.get("amount")) is int
            and plan["amount"]==100 and str(plan.get("currency","")).lower()=="eur"
            and plan.get("type")=="subscription" and r.get("interval")=="month"
            and type(r.get("intervalCount")) is int and r["intervalCount"]==1
            and type(r.get("trialPeriod")) is int and r["trialPeriod"]==0
            and "limitOfPayments" in r and r["limitOfPayments"] is None):
        raise ValueError("Unexpected TEST terms")
    return True


def matches(scope, kind, body):
    # Foreign signed account-wide events receive ignored; no log, no storage.
    if kind=="trial":
        c=_obj(body.get("contact"))
        if _path(c.get("sourceURL")) != scope.trial_path:
            return False
        _id(c.get("id")); _email(c.get("email")); _time(c.get("registeredAt"))
        return True
    if kind in ("sale","cancel"):
        step=_obj(body.get("funnelStep"))
        if step.get("id")!=scope.step:
            return False
        if _obj(step.get("funnel")).get("id")!=scope.funnel or step.get("type")!="offer-form":
            return False
        if not _terms(_obj(body.get("pricePlan")),scope):
            return False
        c=_obj(body.get("customer"))
        if c.get("contactId")!=scope.contact:
            return False
        _id(c.get("id")); _id(c.get("contactId")); _email(c.get("email"))
        if c.get("paymentProcessor") not in ("stripe","paypal","paypal-rest"):
            raise ValueError("Unexpected processor")
        order,item=_obj(body.get("order")),_obj(body.get("orderItem"))
        _id(order.get("id")); _id(item.get("id"))
        if _time(order.get("createdAt")) > _time(item.get("createdAt")):
            raise ValueError("Malformed order dates")
        return True
    items=body.get("items")
    if type(items) is not list:
        raise ValueError("Malformed items")
    candidates=[x for x in items if type(x) is dict and type(x.get("pricePlan")) is dict
                and x["pricePlan"].get("id")==scope.price]
    if not candidates:
        return False
    c=_obj(body.get("customer"))
    if c.get("contactId")!=scope.contact:
        return False
    if len(items)!=1 or len(candidates)!=1:
        raise ValueError("Ambiguous items")
    item=candidates[0]
    _terms(item["pricePlan"],scope)
    _id(c.get("id")); _id(c.get("contactId")); _email(c.get("email"))
    if c.get("paymentProcessor") not in ("stripe","paypal","paypal-rest"):
        raise ValueError("Unexpected processor")
    _id(item.get("orderId")); _id(item.get("orderItemId")); _id(body.get("subscriptionId"))
    p=_obj(body.get("payment"))
    _id(p.get("id")); _time(p.get("paidAt"))
    a=_obj(p.get("amount"))
    if not (all(type(a.get(k)) is int and 0<=a[k]<=ID_MAX for k in ("net","tax","total"))
            and a["net"]==100 and a["total"]==a["net"]+a["tax"]
            and str(a.get("currency","")).lower()=="eur"):
        raise ValueError("Unexpected TEST amount")
    return True


def inspect(scope, kind, raw, headers):
    if kind not in scope.kinds:
        raise HTTPException(404,"Unknown capture")
    sig=_header(headers,"x-webhook-signature")
    if not re.fullmatch(r"[A-Fa-f0-9]{64}",sig):
        raise HTTPException(401,"Native signature refused")
    if _header(headers,"x-webhook-event")!=EVENTS[kind] or _header(headers,"x-webhook-schema-version")!="1":
        raise HTTPException(401,"Native event refused")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",_header(headers,"x-webhook-message-id")):
        raise HTTPException(401,"Native message refused")
    if not raw or len(raw)>MAX_BODY:
        raise HTTPException(400,"Invalid native body")
    try:
        body=json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,parse_constant=_no_constant)
        _obj(body)
        canonical=json.dumps(body,ensure_ascii=True,separators=(",",":"),allow_nan=False).replace("/","\\/").encode("ascii")
    except (ValueError,UnicodeError,RecursionError,OverflowError,TypeError):
        raise HTTPException(400,"Invalid native body") from None
    expected=hmac.new(dict(scope.secrets)[kind],canonical,hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig.lower(),expected):
        raise HTTPException(401,"Native signature refused")
    try:
        accepted=matches(scope,kind,body)
    except (ValueError,TypeError,OverflowError,RecursionError,KeyError):
        raise HTTPException(400,"Native TEST contract refused") from None
    return {"status":"captured" if accepted else "ignored",
            "kind":kind,"signature":"valid","rights":"disabled"}


def install(app, scope):
    if scope is None:
        return
    router=APIRouter()
    def handler(kind):
        async def receive(request:Request):
            if not permitted(scope,request.method,request.url.path,request.headers.get("host"),
                             request.url.query,request.headers.get("origin")):
                raise HTTPException(403,"TEST capture refused")
            raw=bytearray()
            async for chunk in request.stream():
                if len(raw)+len(chunk)>MAX_BODY:
                    raise HTTPException(413,"Native body too large")
                raw.extend(chunk)
            result=inspect(scope,kind,bytes(raw),request.headers)
            if result["status"]=="captured":
                # Fixed labels only, no identifiers, raw body, provider secrets
                # or payment information; Render log is evidence, not a journal.
                print("LGD TEST NATIVE "+kind.upper()+" SIGNATURE VALID SCOPE MATCH RIGHTS DISABLED",flush=True)
            return result
        return receive
    for kind in sorted(scope.kinds):
        router.add_api_route(BASE+kind,handler(kind),methods=["POST"])
    app.include_router(router)
