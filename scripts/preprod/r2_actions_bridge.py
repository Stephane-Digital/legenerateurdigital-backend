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


def prepare(env):
    # Pop secrets even on refusal. Only the diagnostic's stdin receives them.
    values = [env.pop(name, "") for name in SECRET_NAMES]
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_EVENT_NAME") != "push"
            or env.get("GITHUB_REF") != BRANCH or env.get("GITHUB_REPOSITORY") != REPO
            or env.get("LGD_B73C2_ARMED") != "LGD R2 TEST ONLY"
            or env.get("LGD_B73C2_LIVE") != "explicit-test-only"
            or env.get("LGD_PREPROD_ISOLATED") != "1"):
        raise ValueError("CI TEST authorization required")
    from scripts.preprod.r2_test_probe import config, TEST_BUCKET, CONFIRMATION
    c = config(*[values[0], TEST_BUCKET, values[1], values[2], CONFIRMATION])
    return json.dumps({"endpoint": c.endpoint, "access": c.access,
                       "secret": c.secret, "confirmation": CONFIRMATION}).encode()


def main():
    try:
        payload = prepare(os.environ)
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/preprod/run_r2_business_live.py")],
            cwd=ROOT, input=payload, env=dict(os.environ), check=False
        )
        return result.returncode
    except Exception as exc:
        print("LGD_B73C2 HANDOFF REFUSED", type(exc).__name__, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
