import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch

import preprod_b2 as b2
import preprod_bootstrap as boot
from services.trial_risk_engine import assess


class B2GuardTests(unittest.TestCase):
    def setUp(self):
        self.host = "dpg-b2fixture-a"
        self.runtime = NS(db=NS(host=self.host))
        self.url = NS(host=self.host,port=5432,username=boot.ROLE,database=boot.DB,
                      query={"sslmode":"require"})
        self.engine = NS(url=self.url)
        self.enterContext(patch.dict(os.environ,{
            "LGD_PREPROD_RUNTIME":"business-v1","LGD_TRIAL_SHIELD_MODE":"observe",
            "LGD_TRIAL_SHIELD_HMAC_SECRET":"a"*64,"APP_ENV":"preproduction",
            "RENDER_SERVICE_NAME":boot.SERVICE,"RENDER_GIT_BRANCH":boot.BRANCH,
            "RENDER_GIT_REPO_SLUG":boot.REPO,"LGD_PREPROD_DB_HOST":self.host,
            "LGD_PREPROD_SCHEMA_INIT":"off","LGD_PREPROD_B2":"rollback-v1"
        },clear=True))

    def test_b3_opt_in_excludes_b2_and_wrong_targets(self):
        with self.assertRaises(b2.CaseFailure):
            b2._guard(self.engine,self.runtime,campaign="B3")
        os.environ["LGD_PREPROD_B3"]="rollback-v1"
        for campaign in ("B2","B3"):
            with self.assertRaises(b2.CaseFailure):
                b2._guard(self.engine,self.runtime,campaign=campaign)
        os.environ["LGD_PREPROD_B2"]="off"
        self.assertEqual(b2._guard(self.engine,self.runtime,campaign="B3"), (boot.DB,boot.ROLE))
        for key in ("LGD_PREPROD_B3","APP_ENV","RENDER_SERVICE_NAME","RENDER_GIT_BRANCH",
                    "LGD_TRIAL_SHIELD_IP_MODE","LGD_TRIAL_SHIELD_MODE","LGD_TRIAL_TURNSTILE_MODE"):
            with self.subTest(key=key), patch.dict(os.environ,{key:"wrong"}):
                with self.assertRaises(b2.CaseFailure):
                    b2._guard(self.engine,self.runtime,campaign="B3")

    def test_exact_target(self):
        self.assertEqual(b2._guard(self.engine,self.runtime),(boot.DB,boot.ROLE))
        for field,value in (("database","other"),("username","other"),("port",5433),
                            ("host","dpg-other-a"),("query",{})):
            with self.subTest(field=field), patch.object(self.url,field,value):
                with self.assertRaises(b2.CaseFailure):
                    b2._guard(self.engine,self.runtime)

    def test_wrong_env_refused(self):
        for key in ("APP_ENV","RENDER_SERVICE_NAME","RENDER_GIT_BRANCH","RENDER_GIT_REPO_SLUG",
                    "LGD_PREPROD_B2","LGD_PREPROD_RUNTIME","LGD_PREPROD_SCHEMA_INIT",
                    "LGD_TRIAL_SHIELD_MODE","LGD_TRIAL_SHIELD_HMAC_SECRET","LGD_TRIAL_IP_MODE",
                    "LGD_TRIAL_SMS_MODE","LGD_TRIAL_TURNSTILE_MODE","LGD_SIO_V2_MODE",
                    "LGD_SIO_ACTIVATION_MAIL_MODE"):
            with self.subTest(key=key), patch.dict(os.environ,{key:"wrong"}):
                with self.assertRaises(b2.CaseFailure):
                    b2._guard(self.engine,self.runtime)
        with self.assertRaises(b2.CaseFailure):
            b2._guard(self.engine,None)

    def test_ci_local_only(self):
        with patch.dict(os.environ,{"APP_ENV":"test","LGD_PREPROD_ISOLATED":"1"}):
            self.url.username = "lgd_test"
            self.url.database = "lgd_trial_shield_ci"
            with self.assertRaises(b2.CaseFailure):
                b2._guard(self.engine,None)
            self.url.host = "127.0.0.1"
            self.assertEqual(b2._guard(self.engine,None),("lgd_trial_shield_ci","lgd_test"))

    def test_repeat_mailbox_recommendation(self):
        for prior,expected in [(0,"allow"),(1,"deny")]:
            result=assess(email_signal="email_domain_not_listed",prior_grants=prior,
                          mailbox_10m=prior,ip_10m=None,ip_24h=None,
                          ip_grants_24h=None,ip_grants_7d=None)
            self.assertEqual(result.decision,expected)

    def test_reject_false_balance(self):
        for case in b2.CASES:
            with self.assertRaises(b2.CaseFailure):
                b2.check_result(case,{"available": 2000000})
