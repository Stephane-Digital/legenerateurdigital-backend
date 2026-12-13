"""CI-only handoff. No command-line secrets, files, raw provider logs or child env secrets."""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

BRANCH = "refs/heads/test/ter-4-2-a-trial-expiration"
REPO = "Stephane-Digital/legenerateurdigital-backend"
SECRET_NAMES = ("LGD_B73C2_ENDPOINT", "LGD_B73C2_ACCESS", "LGD_B73C2_SECRET")


class HandoffRefused(ValueError):
    """Fixed diagnostic codes only; never include credential content or lengths."""


def prepare(env):
    # Pop secrets even on refusal. Only the diagnostic's stdin receives them.
    values = [env.pop(name, "") for name in SECRET_NAMES]
    for name, expected, code in (
        ("GITHUB_ACTIONS", "true", "CI_CONTEXT_INVALID"),
        ("GITHUB_EVENT_NAME", "push", "EVENT_INVALID"),
        ("GITHUB_REF", BRANCH, "BRANCH_INVALID"),
        ("GITHUB_REPOSITORY", REPO, "REPOSITORY_INVALID"),
        ("LGD_B73C2_ARMED", "LGD R2 TEST ONLY", "ARMED_INVALID"),
        ("LGD_B73C2_LIVE", "explicit-test-only", "LIVE_MODE_INVALID"),
        ("LGD_PREPROD_ISOLATED", "1", "ISOLATION_INVALID"),
    ):
        if env.get(name) != expected:
            raise HandoffRefused(code)
    endpoint, access, secret = values
    for value, code in ((endpoint, "ENDPOINT_MISSING"),
                        (access, "ACCESS_MISSING"), (secret, "SECRET_MISSING")):
        if not value:
            raise HandoffRefused(code)
    import re
    if not re.fullmatch(r"[A-Za-z0-9]{32}", access):
        raise HandoffRefused("ACCESS_FORMAT_INVALID")
    if not re.fullmatch(r"[A-Za-z0-9]{64}", secret):
        raise HandoffRefused("SECRET_FORMAT_INVALID")
    from scripts.preprod.r2_test_probe import config, TEST_BUCKET, CONFIRMATION
    try:
        c = config(endpoint, TEST_BUCKET, access, secret, CONFIRMATION)
    except ValueError:
        raise HandoffRefused("ENDPOINT_FORMAT_INVALID") from None
    return json.dumps({"endpoint": c.endpoint, "access": c.access,
                       "secret": c.secret, "confirmation": CONFIRMATION}).encode()

def main():
    try:
        payload = prepare(os.environ)
        print("LGD_B73C2 HANDOFF VALIDATED", flush=True)
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/preprod/run_r2_business_live.py")],
            cwd=ROOT, input=payload, env=dict(os.environ), check=False
        )
        return result.returncode
    except HandoffRefused as exc:
        print("LGD_B73C2 HANDOFF REFUSED", str(exc), flush=True)
        return 1
    except Exception:
        print("LGD_B73C2 HANDOFF REFUSED INTERNAL_ERROR", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
