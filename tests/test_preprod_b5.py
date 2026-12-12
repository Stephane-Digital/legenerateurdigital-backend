import json
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, MagicMock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import preprod_b5 as b5
import preprod_business as business
from services import turnstile_service as ts


class B5Tests(unittest.TestCase):
    def setUp(self):
        self.runtime = NS(keys=("k"*64,"a"*64,"b"*64,"c"*64))
        self.enterContext(patch.dict(os.environ,{
            "APP_ENV":"preproduction","LGD_PREPROD_B5":b5.MODE,"RENDER_EXTERNAL_HOSTNAME":b5.HOST,
            "LGD_PREPROD_B5_SITE_KEY":"x"*23,"LGD_PREPROD_B5_SECRET_KEY":"y"*35,
            "LGD_TRIAL_TURNSTILE_MODE":"off"},clear=True))
        self.widget=b5.Widget("x"*23,"y"*35,"challenge")
        self.reply=dict(success=True,hostname=b5.HOST,action=ts.ACTION,cdata="challenge")

    def test_isolation(self):
        self.assertEqual(b5.configuration(self.runtime)[0],"x"*23)
        for key in ("LGD_PREPROD_B2","LGD_PREPROD_B3","LGD_PREPROD_B4","LGD_PREPROD_B5",
                    "RENDER_EXTERNAL_HOSTNAME","APP_ENV","LGD_PREPROD_B5_SECRET_KEY","LGD_PREPROD_B5_SITE_KEY"):
            with self.subTest(key=key),patch.dict(os.environ,{key:"wrong"}):
                with self.assertRaises(ValueError):
                    b5.configuration(self.runtime)

    def test_no_general_network_access(self):
        for event,args in (("socket.getaddrinfo",(b5.PROVIDER,443)),("socket.sendto",()),
                           ("socket.connect",(object(),("1.1.1.1",443)))):
            with self.assertRaises(PermissionError):
                business.reject_python_egress(event,args)
        with self.assertRaises(PermissionError):
            b5._connect(("example.invalid",443),1)
        with patch.object(b5.socket,"getaddrinfo",return_value=[
                (b5.socket.AF_INET,b5.socket.SOCK_STREAM,6,"",("127.0.0.1",443))]):
            with self.assertRaises(OSError):
                b5._connect((b5.PROVIDER,443),1)

    def test_exact_endpoint_and_session(self):
        db=MagicMock()
        handle=ts._test_widget.set(self.widget)
        try:
            with patch.object(b5.http.client,"HTTPSConnection") as factory:
                conn=factory.return_value
                response=conn.getresponse.return_value
                response.status=200
                response.read.return_value=json.dumps(self.reply).encode()
                ts.verify_and_reserve(db,"proof")
                self.assertEqual(factory.call_args.args,(b5.PROVIDER,443))
                self.assertEqual(conn.request.call_args.args,("POST","/turnstile/v0/siteverify"))
                self.assertNotIn("remoteip",conn.request.call_args.kwargs["body"])
                db.execute.assert_called_once()
                db.execute.return_value.scalar_one_or_none.return_value=None
                with self.assertRaises(HTTPException) as duplicate:
                    ts.verify_and_reserve(db,"proof")
                self.assertEqual(duplicate.exception.status_code,400)
                db.reset_mock()
                for change,code in [({"hostname":"example.invalid"},400),({"action":"other"},400),
                                    ({"cdata":"stale"},400),({"success":False},400),
                                    ({"success":False,"error-codes":["invalid-input-secret"]},503)]:
                    response.read.return_value=json.dumps(self.reply|change).encode()
                    with self.assertRaises(HTTPException) as exc:
                        ts.verify_and_reserve(db,"proof")
                    self.assertEqual(exc.exception.status_code,code)
                for status,body in ((302,b""),(200,b"invalid"),(200,b"x"*16385)):
                    response.status=status
                    response.read.return_value=body
                    with self.assertRaises(HTTPException) as exc:
                        ts.verify_and_reserve(db,"proof")
                    self.assertEqual(exc.exception.status_code,503)
                db.execute.assert_not_called()
        finally:
            ts._test_widget.reset(handle)
        self.assertFalse(ts.required_for_trial())

    def test_session_and_replay(self):
        app=FastAPI()
        with patch("preprod_b2._guard"):
            b5.install(app,None,self.runtime)
        client=TestClient(app,base_url=b5.ORIGIN)
        self.assertEqual(client.get("/b5/widget").status_code,401)
        self.assertEqual(client.post("/b5/start").status_code,401)
        headers={"X-LGD-Preprod-Key":self.runtime.keys[0]}
        entry=client.get("/b5")
        self.assertNotIn("https://challenges.cloudflare.com",entry.headers["content-security-policy"])
        self.assertEqual(client.post("/b5/start",headers=headers).status_code,200)
        page=client.get("/b5/widget")
        self.assertEqual(page.status_code,200)
        self.assertNotIn(self.runtime.keys[0],page.text)
        self.assertNotIn(self.widget.secret,page.text)
        with patch.object(b5,"exercise") as run,patch("builtins.print"):
            for code in (200,401):
                result=client.post("/b5/verify",content="proof",headers={"Content-Type":"text/plain"})
                self.assertEqual(result.status_code,code)
            run.assert_called_once()

    def test_failure_does_not_confirm(self):
        app=FastAPI()
        with patch("preprod_b2._guard"):
            b5.install(app,None,self.runtime)
        client=TestClient(app,base_url=b5.ORIGIN)
        client.post("/b5/start",headers={"X-LGD-Preprod-Key":self.runtime.keys[0]})
        with patch.object(b5,"exercise",side_effect=RuntimeError("private")),patch("builtins.print"):
            r=client.post("/b5/verify",content="proof",headers={"Content-Type":"text/plain"})
            self.assertEqual(r.status_code,503)
            self.assertNotIn("private",r.text)
            self.assertNotIn("verified",r.text)
