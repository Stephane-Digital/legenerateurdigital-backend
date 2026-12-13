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


    def test_fixed_codes_and_no_secret_values(self):
        for name, value, code in (
            ("GITHUB_ACTIONS", "", "CI_CONTEXT_INVALID"),
            ("GITHUB_EVENT_NAME", "pull_request", "EVENT_INVALID"),
            ("GITHUB_REF", "refs/heads/main", "BRANCH_INVALID"),
            ("GITHUB_REPOSITORY", "fork/repo", "REPOSITORY_INVALID"),
            ("LGD_B73C2_ARMED", "TEST LGD R2 UNIQUEMENT", "ARMED_INVALID"),
            ("LGD_B73C2_ARMED", "", "ARMED_INVALID"),
            ("LGD_B73C2_LIVE", "", "LIVE_MODE_INVALID"),
            ("LGD_PREPROD_ISOLATED", "", "ISOLATION_INVALID"),
            (SECRET_NAMES[0], "", "ENDPOINT_MISSING"),
            (SECRET_NAMES[1], "", "ACCESS_MISSING"),
            (SECRET_NAMES[2], "", "SECRET_MISSING"),
            (SECRET_NAMES[0], "https://example.invalid/private", "ENDPOINT_FORMAT_INVALID"),
            (SECRET_NAMES[0], "https://"+"a"*32+".r2.cloudflarestorage.com", "ENDPOINT_FORMAT_INVALID"),
            (SECRET_NAMES[0], "https://"+"a"*32+".eu.r2.cloudflarestorage.com/lgd-business-assets-test", "ENDPOINT_FORMAT_INVALID"),
            (SECRET_NAMES[1], "not-a-valid-key", "ACCESS_FORMAT_INVALID"),
            (SECRET_NAMES[2], "not-a-valid-secret", "SECRET_FORMAT_INVALID"),
        ):
            with self.subTest(field=name, code=code):
                env = fixture()
                env[name] = value
                with self.assertRaises(ValueError) as err:
                    prepare(env)
                self.assertEqual(str(err.exception), code)
                self.assertTrue(all(k not in env for k in SECRET_NAMES))

    def test_main_prints_only_fixed_code_and_never_launches_child_on_refusal(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from scripts.preprod.r2_actions_bridge import main
        env = fixture()
        env["LGD_B73C2_ARMED"] = "wrong"
        out = io.StringIO()
        with patch.dict("os.environ", env, clear=True), patch("subprocess.run") as child, redirect_stdout(out):
            self.assertEqual(main(), 1)
            child.assert_not_called()
        self.assertEqual(out.getvalue(), "LGD_B73C2 HANDOFF REFUSED ARMED_INVALID\n")
