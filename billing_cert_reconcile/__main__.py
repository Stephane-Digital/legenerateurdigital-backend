"""Explicit one-shot inspection. No public listener and no persistent results."""
import json
from .reader import load, read_receipt
from .stripe_reader import StripeRead, trace, Review


def run(settings, reader=read_receipt, transport=StripeRead):
    receipt=reader(settings)
    result=trace(transport(settings.stripe_key).get, charge_id=settings.charge,
                 expected_price=settings.price, sio_subscription=receipt["subscription_id"])
    seconds=receipt["paid_at"].timestamp()
    if not result["period_start"]<=seconds<result["period_end"] or abs(seconds-result["invoice_paid_at"])>300:
        raise Review("payment_timestamp_mismatch")
    # Do not output object identifiers, timestamps, account ID, raw response or PII.
    return {k:result[k] for k in ("stripe","metadata","link","decision","rights")}


def main():
    try:
        print(json.dumps(run(load())))
        return 2  # A candidate is NOT a successful certification.
    except Review as exc:
        print(json.dumps({"decision":"review","rights":"disabled","reason":str(exc)}))
        return 2
    except Exception:
        print('{"decision":"review","rights":"disabled","reason":"unavailable"}')
        return 2


if __name__=="__main__":
    raise SystemExit(main())
