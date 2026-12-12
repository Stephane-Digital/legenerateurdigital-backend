import os
import unittest
from types import SimpleNamespace
from hashlib import sha256
from unittest.mock import patch
from starlette.requests import Request
from preprod_b2 import CaseFailure, _guard
import preprod_b4 as b4
import preprod_bootstrap as boot


class SharedNetworkTests(unittest.TestCase):
    def risk(self, **kw):
        args = dict(email_signal="email_domain_not_listed",prior_grants=0,mailbox_10m=0,
                    ip_10m=31,ip_24h=31,ip_grants_24h=31,ip_grants_7d=31)
        return b4.shared_policy(**dict(args,**kw))

    def test_household(self):
        for size in (0,1,2,5,9,10,29,30,31):
            self.assertEqual(self.risk(ip_10m=size,ip_24h=size,ip_grants_24h=size,
                                       ip_grants_7d=size).decision,"allow")
        self.assertIn("shared_ip_signal",self.risk().reasons)

    def test_keep_mailbox_rules(self):
        self.assertEqual(self.risk(prior_grants=1).decision,"deny")
        self.assertEqual(self.risk(email_signal="disposable_email_domain").decision,"review")
        self.assertEqual(self.risk(mailbox_10m=3).decision,"rate_limited")
        self.assertEqual(self.risk(mailbox_10m=3).retry_after,600)

    def test_ignore_untrusted_headers(self):
        with patch.dict(os.environ,{"LGD_TRIAL_SHIELD_IP_MODE":"off"}):
            b4._ip_checks()
            self.assertEqual(os.environ["LGD_TRIAL_SHIELD_IP_MODE"],"off")

    def test_diagnostic_metadata_only(self):
        nonce = "a"*32
        digest = sha256((nonce+"|"+b4.SAMPLE).encode()).hexdigest()
        headers = [(b"x-forwarded-for",b"8.8.8.8, 1.1.1.1"),
                   (b"cf-connecting-ip",b"1.1.1.1"),
                   (b"x-lgd-b4-nonce",nonce.encode()),(b"x-lgd-b4-digest",digest.encode())]
        req = Request({"type":"http","headers":headers,"client":("10.0.0.1",1)})
        result = b4.diagnostic(req)
        self.assertEqual(result["forwarded_matches"],[False,True])
        self.assertTrue(result["edge_matches"])
        self.assertEqual(result["trust"],"unverified")
        self.assertNotIn(b4.SAMPLE,str(result))
        self.assertNotIn(digest,str(result))
        req = Request({"type":"http","headers":headers+[headers[0]],"client":("10.0.0.1",1)})
        self.assertEqual(b4.diagnostic(req)["forwarded_count"],0)

    def test_guard_and_campaign_exclusion(self):
        host = "dpg-b4fixture-a"
        runtime = SimpleNamespace(db=SimpleNamespace(host=host))
        engine = SimpleNamespace(url=SimpleNamespace(host=host,port=5432,username=boot.ROLE,
                      database=boot.DB,query={"sslmode":"require"}))
        env = dict(APP_ENV="preproduction",RENDER_SERVICE_NAME=boot.SERVICE,
                   RENDER_GIT_BRANCH=boot.BRANCH,RENDER_GIT_REPO_SLUG=boot.REPO,
                   LGD_PREPROD_DB_HOST=host,LGD_PREPROD_SCHEMA_INIT="off",
                   LGD_PREPROD_RUNTIME="business-v1",LGD_TRIAL_SHIELD_MODE="observe",
                   LGD_TRIAL_SHIELD_HMAC_SECRET="a"*64,LGD_PREPROD_B4="rollback-v1")
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(_guard(engine,runtime,campaign="B4"),(boot.DB,boot.ROLE))
            for key in ("LGD_PREPROD_B2","LGD_PREPROD_B3","LGD_TRIAL_SHIELD_IP_MODE",
                        "LGD_TRIAL_TURNSTILE_MODE","APP_ENV","RENDER_GIT_BRANCH"):
                with patch.dict(os.environ,{key:"unexpected"}),self.assertRaises(CaseFailure):
                    _guard(engine,runtime,campaign="B4")
