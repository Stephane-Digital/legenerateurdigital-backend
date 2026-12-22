"""Independent Stripe signature journal, never a commercial authority.
No network calls from the webhook. A private reconciliation worker may retrieve
its event by ID using confined GET credentials; capture is not payment proof.
"""
from datetime import datetime, timezone
import hashlib
from sqlalchemy import text
from services.commercial_native_proof import (stripe_event, json_object, obj, one, ident, require, Review)
from services.native_commercial_contract import CATALOG


def capture(db, raw, signature, env):
    require(env.get("LGD_NATIVE_PROOF_ENABLED") == "1", "disabled")
    mode=env.get("LGD_NATIVE_PROOF_MODE")
    require(mode in ("test","live"),"mode")
    account=ident(env.get("LGD_NATIVE_PROOF_STRIPE_ACCOUNT"),"acct_")
    secret=env.get("LGD_NATIVE_PROOF_STRIPE_WEBHOOK_SECRET","")
    require(secret not in {env.get("SYSTEMEIO_WEBHOOK_SECRET"),env.get("LGD_SIO_NATIVE_SECRET_SALE"),
                           env.get("LGD_SIO_NATIVE_SECRET_PAYMENT"),env.get("LGD_SIO_NATIVE_SECRET_CANCEL"),
                           env.get("LGD_SIO_NATIVE_SECRET_TRIAL")},"secret_reuse")
    raw_map=env.get("LGD_NATIVE_PROOF_STRIPE_PRICE_MAP", "")
    require(isinstance(raw_map,str) and 0<len(raw_map)<=8192,"catalog_config")
    mapping=json_object(raw_map.encode())
    require(0<len(mapping)<=30,"catalog_config")
    for key,val in mapping.items():
        ident(key,"price_");require(type(val) is int and val in CATALOG,"catalog_config")
    require(set(mapping.values())==set(CATALOG),"catalog_config")
    ev=stripe_event(raw,signature,secret,now=int(datetime.now(timezone.utc).timestamp()),live=mode=="live")
    require(ev.get("account") in (None,account) and ev.get("context") is None,"wrong_account")
    invoice=obj(obj(ev["data"])["object"])
    lines=obj(invoice.get("lines"))
    candidates=[]
    for line in lines.get("data",[]) if type(lines.get("data")) is list else []:
        pricing=line.get("pricing") if type(line) is dict else None
        details=pricing.get("price_details") if type(pricing) is dict else None
        if type(details) is dict and isinstance(details.get("price"),str) and details["price"] in mapping:
            candidates.append(line)
    if not candidates and lines.get("has_more") is False:
        return {"status":"ignored","reason":"foreign_catalog"}
    if len(candidates)!=1 or lines.get("has_more") is not False or len(lines.get("data",[]))!=1:
        return {"status":"review","reason":"ambiguous_stripe_invoice","rights":"disabled"}
    line=one(lines)
    pricing=obj(line.get("pricing"))
    require(pricing.get("type")=="price_details","stripe_event_shape")
    price=ident(obj(pricing.get("price_details")).get("price"),"price_")
    if price not in mapping:return {"status":"ignored","reason":"foreign_catalog"}
    # Delivery signature and account metadata do not independently prove a
    # completed payment or its association with a SIO payment.id.
    facts={"event_id":ev["id"],"invoice_id":invoice["id"],"event_type":ev["type"],
           "price_id":price,"sio_plan_id":mapping[price],"livemode":mode=="live",
           "fingerprint":hashlib.sha256(raw).hexdigest()}
    row=db.execute(text("""
       INSERT INTO public.lgd_native_stripe_observations(event_id,invoice_id,event_type,price_id,sio_plan_id,livemode,fingerprint)
       VALUES (:event_id,:invoice_id,:event_type,:price_id,:sio_plan_id,:livemode,:fingerprint)
       ON CONFLICT(event_id) DO NOTHING RETURNING event_id
    """),facts).scalar_one_or_none()
    if row is None:
        previous=db.execute(text("SELECT * FROM public.lgd_native_stripe_observations WHERE event_id=:event_id"),
                            {"event_id":facts["event_id"]}).mappings().one()
        require(all(previous[k]==v for k,v in facts.items()),"event_conflict")
        return {"status":"ignored","reason":"duplicate_stripe_observation"}
    return {"status":"review","reason":"stripe_observed_no_rights","rights":"disabled"}
