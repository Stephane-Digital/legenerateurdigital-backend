import unittest
from unittest.mock import patch
import preprod_b73c3d as diag
import preprod_bootstrap as boot
import preprod_r2_runtime as r2
from uuid import uuid4

class OperatorModeTests(unittest.TestCase):
    def test_off_and_refused_modes(self):
        env={"APP_ENV":"preproduction","RENDER_SERVICE_NAME":boot.SERVICE,
             "RENDER_GIT_BRANCH":boot.BRANCH,"RENDER_EXTERNAL_HOSTNAME":r2.HOST,
             diag.FLAG:diag.MODE}
        self.assertFalse(diag.enabled({},None))
        self.assertTrue(diag.enabled(env,object()))
        for key,value in (("APP_ENV","production"),("RENDER_GIT_BRANCH","main"),
                          ("RENDER_SERVICE_NAME","production"),("LGD_PREPROD_B6","vercel-rollback-v1"),
                          ("LGD_PREPROD_BUSINESS_SCHEMA_INIT","apply-v1"),(diag.FLAG,"wrong")):
            with self.subTest(key=key),self.assertRaises(boot.PreprodRejected):
                diag.enabled(env|{key:value},object())
        with self.assertRaises(boot.PreprodRejected): diag.enabled(env,None)

    def test_distinct_scoped_fixture_names(self):
        run=uuid4()
        self.assertNotEqual(diag.email_for(run,"A"),diag.email_for(run,"B"))
        self.assertRegex(diag.email_for(run,"A"),r"^lgd-r2-[a-f0-9]{32}@example\.invalid$")
        self.assertNotEqual(diag.email_for(run,"A"),diag.email_for(uuid4(),"A"))
