"""Small acceptance suite for the isolated signature observer; no provider or DB."""
import ast
import os
from pathlib import Path
import hashlib
import hmac
import json
import unittest
from unittest.mock import patch
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
import preprod_native_capture as cap

P=cap.PREFIX
ENV={"APP_ENV":"preproduction","RENDER_SERVICE_NAME":cap.SERVICE,
     "RENDER_GIT_BRANCH":cap.BRANCH,"RENDER_GIT_REPO_SLUG":"Stephane-Digital/legenerateurdigital-backend",
     P+"MODE":"capture-v1",P+"SECRET_TRIAL":"a"*48,
     P+"TRIAL_URL":"https://legenerateurdigital.systeme.io/test-optin-fixture"}
COMM={P+"SECRET_SALE":"b"*48,P+"SECRET_PAYMENT":"c"*48,P+"SECRET_CANCEL":"d"*48,
      P+"FUNNEL_ID":"123450",P+"STEP_ID":"123451",P+"PRICE_ID":"123452",P+"CONTACT_ID":"123453"}
WHEN="2026-12-22T12:00:00+00:00"

def trial(url=None):
    return {"contact":{"id":123453,"email":"test@example.invalid","registeredAt":WHEN,
                       "sourceURL":url or ENV[P+"TRIAL_URL"]+"?fixture=1"}}
def terms():
    return {"id":123452,"type":"subscription","amount":100,"currency":"EUR",
            "recurringOptions":{"interval":"month","intervalCount":1,"trialPeriod":0,"limitOfPayments":None}}
def customer(processor="stripe"):
    return {"id":123454,"contactId":123453,"email":"test@example.invalid","paymentProcessor":processor}
def sale(processor="stripe"):
    return {"customer":customer(processor),"funnelStep":{"id":123451,"type":"offer-form","funnel":{"id":123450}},
            "pricePlan":terms(),"order":{"id":123455,"createdAt":WHEN},"orderItem":{"id":123456,"createdAt":WHEN}}
def payment(processor="stripe"):
    return {"customer":customer(processor),"items":[{"orderId":123455,"orderItemId":123456,"pricePlan":terms()}],
            "subscriptionId":123457,"payment":{"id":123458,"paidAt":WHEN,"amount":{"net":100,"tax":0,"total":100,"currency":"EUR"}}}

def signed(kind,payload,env=ENV):
    raw=json.dumps(payload,ensure_ascii=False,indent=2).encode()
    normalized=json.dumps(payload,ensure_ascii=True,separators=(",",":")).replace("/","\\/").encode("ascii")
    sig=hmac.new(env[P+"SECRET_"+kind.upper()].encode(),normalized,hashlib.sha256).hexdigest()
    return raw,{"x-webhook-event":cap.EVENTS[kind],"x-webhook-schema-version":"1","x-webhook-message-id":"fixture","x-webhook-signature":sig}

class Capture(unittest.TestCase):
    def setUp(self):
        self.scope=cap.configure(ENV)
        self.com=cap.configure({**ENV,**COMM})
    def result(self,kind,payload,env=ENV,scope=None):
        raw,headers=signed(kind,payload,env)
        return cap.inspect(scope or self.scope,kind,raw,Headers(headers))
    def test_01_default_off(self):
        self.assertIsNone(cap.configure({}))
    def test_02_wrong_branch_and_prod_refused(self):
        for key,bad in [("APP_ENV","production"),("RENDER_SERVICE_NAME","legenerateurdigital-backend"),("RENDER_GIT_BRANCH","clean-backend-prod")]:
            with self.assertRaises(ValueError):cap.configure({**ENV,key:bad})
    def test_03_short_reused_secrets_refused(self):
        for change in [{P+"SECRET_TRIAL":"short"},{"LGD_PREPROD_ACCESS_KEY":"a"*48},{P+"SECRET_TRIAL":"b"*48,**COMM}]:
            with self.assertRaises(ValueError):cap.configure({**ENV,**change})
    def test_04_production_trial_urls_refused(self):
        for path in ("/trial","/lgd","/","/affiliation-lgd","/desabonnement-lgd"):
            with self.assertRaises(ValueError):cap.configure({**ENV,P+"TRIAL_URL":"https://legenerateurdigital.systeme.io"+path})
    def test_05_production_catalog_and_incomplete_scope_refused(self):
        for change in [{P+"PRICE_ID":"3309682"},{P+"STEP_ID":"22927242"},{P+"FUNNEL_ID":"6294704"},{P+"SECRET_CANCEL":""}]:
            with self.assertRaises(ValueError):cap.configure({**ENV,**COMM,**change})
    def test_06_valid_trial_and_foreign(self):
        self.assertEqual(self.result("trial",trial())["status"],"captured")
        self.assertEqual(self.result("trial",trial("https://legenerateurdigital.systeme.io/trial"))["status"],"ignored")
    def test_07_unsigned_wrong_header_duplicate_and_tamper(self):
        raw,h=signed("trial",trial())
        for headers in [{**h,"x-webhook-signature":"0"*64},{**h,"x-webhook-event":"SALE_NEW"},{**h,"x-webhook-schema-version":"2"}]:
            with self.assertRaises(HTTPException) as e:cap.inspect(self.scope,"trial",raw,Headers(headers))
            self.assertEqual(e.exception.status_code,401)
        with self.assertRaises(HTTPException):cap.inspect(self.scope,"trial",raw,Headers(raw=[(k.encode(),v.encode()) for k,v in h.items()]+[(b"x-webhook-signature",b"0"*64)]))
        with self.assertRaises(HTTPException):cap.inspect(self.scope,"trial",raw.replace(b"123453",b"123454"),Headers(h))
    def test_08_sale_payment_cancel_for_each_processor(self):
        for proc in ("stripe","paypal-rest"):
            for kind,payload in (("sale",sale(proc)),("payment",payment(proc)),("cancel",sale(proc))):
                self.assertEqual(self.result(kind,payload,{**ENV,**COMM},self.com),
                                 {"status":"captured","kind":kind,"signature":"valid","rights":"disabled"})
    def test_09_foreign_catalog_and_contact_ignored(self):
        p=sale();p["pricePlan"]["id"]=3309682
        self.assertEqual(self.result("sale",p,{**ENV,**COMM},self.com)["status"],"ignored")
        p=payment();p["customer"]["contactId"]=999
        self.assertEqual(self.result("payment",p,{**ENV,**COMM},self.com)["status"],"ignored")
    def test_10_ambiguous_or_bad_payment_refused(self):
        for change in ("amount","items","processor"):
            p=payment()
            if change=="amount":p["payment"]["amount"]["total"]=99
            elif change=="items":p["items"].append(p["items"][0])
            else:p["customer"]["paymentProcessor"]="unknown"
            with self.assertRaises(HTTPException) as e:self.result("payment",p,{**ENV,**COMM},self.com)
            self.assertEqual(e.exception.status_code,400)
    def test_11_public_path_exact_method_host_query_origin(self):
        for path in ("/auth/login","/webhooks/systemeio","/webhooks/systemeio/proof-test/trial/","/webhooks/systemeio/proof-test/payment"):
            self.assertFalse(cap.permitted(self.scope,"POST",path,cap.HOST,"",None))
        for method,host,query,origin in (("GET",cap.HOST,"",None),("POST","prod.example","",None),("POST",cap.HOST,"x=1",None),("POST",cap.HOST,"","https://example.invalid")):
            self.assertFalse(cap.permitted(self.scope,method,cap.BASE+"trial",host,query,origin))
        self.assertTrue(cap.permitted(self.scope,"POST",cap.BASE+"trial",cap.HOST,"",None))
    def test_12_http_default_off_and_scope_no_data_logged(self):
        app=FastAPI(redirect_slashes=False);cap.install(app,None)
        self.assertEqual(TestClient(app,base_url="https://"+cap.HOST).post(cap.BASE+"trial").status_code,404)
        cap.install(app,self.scope)
        with TestClient(app,base_url="https://"+cap.HOST) as client, patch("builtins.print") as log:
            raw,h=signed("trial",trial())
            r=client.post(cap.BASE+"trial",content=raw,headers=h)
            self.assertEqual(r.json(),{"status":"captured","kind":"trial","signature":"valid","rights":"disabled"})
            self.assertEqual(r.status_code,200)
            log.assert_called_once_with("LGD TEST NATIVE TRIAL SIGNATURE VALID SCOPE MATCH RIGHTS DISABLED",flush=True)
            log.reset_mock()
            raw,h=signed("trial",trial("https://legenerateurdigital.systeme.io/trial"))
            self.assertEqual(client.post(cap.BASE+"trial",content=raw,headers=h).json()["status"],"ignored")
            log.assert_not_called()
            self.assertEqual(client.post(cap.BASE+"trial?bad=1",content=raw,headers=h).status_code,403)
            self.assertEqual(client.post(cap.BASE+"trial",content=b"x"*(cap.MAX_BODY+1),headers=h).status_code,413)
            self.assertEqual(client.post(cap.BASE+"payment",content=raw,headers=h).status_code,404)
    def test_13_repeat_has_no_side_effects(self):
        first=self.result("trial",trial())
        self.assertEqual(first,self.result("trial",trial()))
        self.assertEqual(first["rights"],"disabled")
    def test_14_duplicate_json_refused(self):
        with self.assertRaises(HTTPException) as e:
            _,h=signed("trial",trial())
            cap.inspect(self.scope,"trial",b'{"contact":{},"contact":{}}',Headers(h))
        self.assertEqual(e.exception.status_code,400)
    def test_15_actual_preprod_middleware_exception_narrow(self):
        # Exercise the exact middleware function from the retained business
        # source, without importing business DB/provider modules on this runner.
        root=ast.parse((Path(__file__).resolve().parents[1]/"preprod_business.py").read_text())
        fn=next(x for x in ast.walk(root) if isinstance(x,ast.AsyncFunctionDef) and x.name=="require_test_access")
        fn.decorator_list=[]
        namespace={"Request":Request,"JSONResponse":JSONResponse,"os":os,"hmac":hmac,
                   "ORIGIN":"https://test-frontend.invalid","BACKEND":"https://"+cap.HOST,
                   "access_key":"k"*48,"native_capture":self.scope}
        exec(compile(ast.Module(body=[fn],type_ignores=[]),"<actual-preprod-middleware>","exec"),namespace)
        app=FastAPI(redirect_slashes=False)
        app.middleware("http")(namespace["require_test_access"])
        @app.post("/auth/login")
        def sentinel():return {"sentinel":True}
        cap.install(app,self.scope)
        with TestClient(app,base_url="https://"+cap.HOST) as client:
            self.assertEqual(client.post("/auth/login").status_code,401)
            self.assertEqual(client.post("/auth/login",headers={"x-lgd-preprod-key":"k"*48}).status_code,200)
            raw,h=signed("trial",trial())
            self.assertEqual(client.post(cap.BASE+"trial",content=raw,headers=h).json()["status"],"captured")
            self.assertEqual(client.post(cap.BASE+"trial",content=raw,headers={**h,"x-webhook-signature":"0"*64}).status_code,401)
            self.assertEqual(client.post(cap.BASE+"trial?bad=1",content=raw,headers=h).status_code,401)
    def test_16_docker_pin_and_main_guard(self):
        root=Path(__file__).resolve().parents[1]
        docker=(root/"Dockerfile.preprod.business").read_text()
        self.assertIn("COPY preprod_native_capture.py preprod_bootstrap.py",docker)
        self.assertIn("uvicorn preprod_business:create_app --factory",docker)
        # Exact branch is disallowed from the legacy main even if flags are absent.
        tree=ast.parse((root/"main.py").read_text());guard=next(n for n in tree.body if isinstance(n,ast.If))
        namespace={"os":os}
        with patch.dict(os.environ,{"RENDER_GIT_BRANCH":cap.BRANCH},clear=True),self.assertRaises(RuntimeError):
            exec(compile(ast.Module(body=[guard],type_ignores=[]),"<main-guard>","exec"),namespace)
if __name__=="__main__":unittest.main()
