"""Explicit Linux operator entry. Receives TEST credentials through stdin, not args/env.
Use only with a fresh disposable local PostgreSQL 18 instance and isolated process.
"""
import json
import os
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))


def main():
    from scripts.preprod.r2_test_probe import config, new_client, TEST_BUCKET, CONFIRMATION
    if sys.platform != "linux" or os.getenv("LGD_B73C2_LIVE") != "explicit-test-only":
        raise RuntimeError("Explicit isolated Linux integration required")
    if (ROOT / ".env").exists() or Path(".env").exists():
        raise RuntimeError("Refusing local environment file")
    forbidden=("R2_","AWS_","S3_","STRIPE_","PAYPAL_","RESEND_","SYSTEMEIO_","SYSTEME_","TWILIO_","CLOUDFLARE_","SUPABASE_")
    if any(v and k.startswith(forbidden) for k,v in os.environ.items()):
        raise RuntimeError("Unexpected provider configuration")
    if os.getenv("OPENAI_API_KEY") not in ("","local-ci-fake-openai-key",None):
        raise RuntimeError("Unexpected AI credential")
    if os.getenv("LGD_PREPROD_ISOLATED") != "1":
        raise RuntimeError("Isolated database required")
    raw=sys.stdin.buffer.read(4097)
    if len(raw)>4096:
        raise ValueError("Input too long")
    data=json.loads(raw)
    if set(data)!={"endpoint","access","secret","confirmation"} or data["confirmation"]!=CONFIRMATION:
        raise ValueError("Explicit token scope required")
    c=config(data["endpoint"],TEST_BUCKET,data["access"],data["secret"],data["confirmation"])
    from scripts.preprod.run_trial_shield_integration import setup_schema, engine
    from scripts.preprod.r2_business_integration import exercise
    setup_schema()  # rejects already initialized or nonempty database
    exercise(engine,lambda:new_client(c),report=lambda m:print(m,flush=True))
    print("LGD_B73C2 REAL SUCCESS",flush=True)


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("LGD_B73C2 FAILED",type(exc).__name__,flush=True)
        print("Inspect only TEST _diagnostics/b73c2/ if cleanup was interrupted.",flush=True)
        raise SystemExit(1) from None
