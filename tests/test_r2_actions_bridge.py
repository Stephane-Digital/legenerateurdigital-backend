import json
import unittest
from scripts.preprod.r2_actions_bridge import prepare, SECRET_NAMES, BRANCH, REPO


def fixture():
    return {
        "GITHUB_ACTIONS":"true", "GITHUB_EVENT_NAME":"push", "GITHUB_REF":BRANCH,
        "GITHUB_REPOSITORY":REPO, "LGD_B73C2_ARMED":"LGD R2 TEST ONLY",
        "LGD_B73C2_LIVE":"explicit-test-only", "LGD_PREPROD_ISOLATED":"1",
        SECRET_NAMES[0]:"https://"+"a"*32+".eu.r2.cloudflarestorage.com",
        SECRET_NAMES[1]:"b"*32, SECRET_NAMES[2]:"c"*64,
    }


class HandoffTests(unittest.TestCase):
    def test_only_stdin_payload_contains_credentials(self):
        env = fixture()
        data = json.loads(prepare(env))
        self.assertEqual(data["access"], "b"*32)
        self.assertEqual(data["secret"], "c"*64)
        self.assertEqual(data["confirmation"], "LGD R2 TEST ONLY")
        self.assertTrue(all(k not in env for k in SECRET_NAMES))

    def test_missing_or_wrong_gate_refused(self):
        for name,value in (("GITHUB_REF","refs/heads/main"),("GITHUB_EVENT_NAME","pull_request"),
                           ("GITHUB_REPOSITORY","fork/repo"),("LGD_B73C2_ARMED",""),
                           ("LGD_B73C2_LIVE",""),("LGD_PREPROD_ISOLATED",""),
                           ("GITHUB_ACTIONS",""),(SECRET_NAMES[1],""),
                           (SECRET_NAMES[0],"https://example.com")):
            env = fixture()
            env[name] = value
            with self.assertRaises(ValueError):
                prepare(env)
            self.assertTrue(all(k not in env for k in SECRET_NAMES))
