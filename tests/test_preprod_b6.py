"""B.6 guards with fake credentials, no network and no database."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import preprod_b6 as b6
import preprod_b5 as b5
import preprod_business as business


class B6Boundary(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,dict(
            DATABASE_URL="postgresql://lgd_test@127.0.0.1:5432/lgd_trial_shield_ci",
            SECRET_KEY="t"*64,ADMIN_API_KEY="a"*64,ACCESS_TOKEN_EXPIRE_MINUTES="15",
            FRONTEND_URL=b6.FRONT,BACKEND_URL=b5.ORIGIN,
            APP_ENV="preproduction",RENDER_EXTERNAL_HOSTNAME=b5.HOST,
            LGD_PREPROD_B6=b6.MODE,LGD_PREPROD_B5="off",LGD_PREPROD_B4="off",
            LGD_PREPROD_B3="off",LGD_PREPROD_B2="off",
            LGD_PREPROD_B5_SITE_KEY="P"*23,LGD_PREPROD_B5_SECRET_KEY="S"*35))
        env.start()
        self.addCleanup(env.stop)
        self.runtime=SimpleNamespace(keys=("x"*64,"a"*64,"b"*64,"c"*64))

    def test_isolation(self):
        self.assertEqual(b5.configuration(self.runtime,b6=True)[0],"P"*23)
        for key in ("LGD_PREPROD_B2","LGD_PREPROD_B3","LGD_PREPROD_B4","LGD_PREPROD_B5",
                    "LGD_PREPROD_B6","APP_ENV","RENDER_EXTERNAL_HOSTNAME"):
            with patch.dict(os.environ,{key:"other"}),self.assertRaises(ValueError):
                b5.configuration(self.runtime,b6=True)

    def test_boundaries(self):
        app=business.build_api(self.runtime.keys[0],lambda:None)
        with patch.object(b6,"_guard"):
            b6.install(app,None,self.runtime)
        client=TestClient(app,base_url=b5.ORIGIN)
        page=client.get("/b6")
        self.assertEqual(page.status_code,200)
        self.assertIn("no-store",page.headers["cache-control"])
        self.assertNotIn(self.runtime.keys[0],page.text)
        self.assertNotIn("S"*35,page.text)
        self.assertIn(b6.FRONT+"/auth/activate?b6=1",page.text)
        self.assertEqual(client.get("/auth/me").status_code,401)
        self.assertEqual(client.get("/b6?debug=1").status_code,403)
        self.assertEqual(client.post("/b6/start",headers={"origin":b5.ORIGIN}).status_code,401)
        for origin in (b6.FRONT,"https://other.invalid"):
            self.assertEqual(client.post("/b6/start",headers={"origin":origin,
                "x-lgd-preprod-key":self.runtime.keys[0]}).status_code,403)
        self.assertEqual(client.post("/b6/step",headers={"origin":b5.ORIGIN}).status_code,403)
        self.assertEqual(client.post("/b6/step",headers={"origin":b6.FRONT}).status_code,401)
        self.assertEqual(client.post("/b6/step",headers={"origin":b6.FRONT,
            "authorization":"Bearer "+"a"*64},json={"op":"dashboard"}).status_code,401)
        with patch.dict(os.environ,{"LGD_PREPROD_B6":"off"}):
            self.assertEqual(client.get("/b6").status_code,401)
